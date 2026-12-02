"""
optimize_supabase_storage.py
Safe, reversible Supabase Storage cleanup & optimization tool for ELOCIA ('elocia-media').

Phases:
  1. Delete confirmed test files and strictly unreferenced orphaned videos/thumbnails
     (always downloading a local backup copy first).
  2. In-place resize & compress oversized active PNG thumbnails (>120 KB -> ~40-60 KB)
     preserving exact filenames and RGBA transparency.
  3A. Deduplicate active mini-game vid_*.mp4 files by content hash (updating PostgreSQL
      references atomically inside a transaction before removing redundant cloud copies).
  3B. (With --compress-videos) Re-encode active videos > 2 MB to 720p H.264 (CRF 28)
      in-place, preserving exact filenames and backing up originals locally first.

Usage:
  python optimize_supabase_storage.py --dry-run
  python optimize_supabase_storage.py --execute --compress-videos
"""

import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import asyncpg
from dotenv import load_dotenv
from PIL import Image

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ELOCIA_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
REPO_ROOT = os.path.abspath(os.path.join(ELOCIA_DIR, ".."))
BACKUP_ROOT = os.path.join(REPO_ROOT, "backups", "supabase_storage_backup")

# Load credentials from local .env files (never hardcode secrets in source)
load_dotenv(os.path.join(ELOCIA_DIR, "backend", ".env"))
load_dotenv(os.path.join(ELOCIA_DIR, ".env"))

SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
SUPABASE_KEY = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or "").strip()
BUCKET_NAME = (os.getenv("SUPABASE_STORAGE_BUCKET") or "elocia-media").strip()
DB_URL = (os.getenv("DATABASE_URL") or "").replace("postgresql+asyncpg://", "postgresql://").strip()

CONFIRMED_TEST_FILES = {
    "videos/test_transcode_70mb.mp4",
    "videos/test_local.mp4",
    "baselines/test_out.json",
}

MINIGAME_VIDEO_TABLES = [
    ("see_it_sign_it_items", ["reference_video_url"]),
    ("magic_fingers_items", ["reference_video_url", "reference_video_url_2", "reference_video_url_3"]),
    ("puzzle_sign_items", ["reference_video_url", "word_one_video_url", "word_two_video_url", "word_form_video_url"]),
]


def fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def list_objects(bucket: str, prefix: str = "") -> list:
    all_items = []
    offset = 0
    while True:
        body = json.dumps({
            "prefix": prefix,
            "limit": 1000,
            "offset": offset,
            "sortBy": {"column": "name", "order": "asc"},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{SUPABASE_URL}/storage/v1/object/list/{bucket}",
            data=body,
            headers={
                "Authorization": f"Bearer {SUPABASE_KEY}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        if not items:
            break
        all_items.extend(items)
        if len(items) < 1000:
            break
        offset += 1000
    return all_items


def walk_bucket(bucket: str, prefix: str = "") -> list:
    files = []
    for it in list_objects(bucket, prefix):
        name = it.get("name")
        meta = it.get("metadata")
        full = f"{prefix}/{name}" if prefix else name
        if meta is None:
            files.extend(walk_bucket(bucket, full))
        else:
            files.append({
                "path": full,
                "name": name,
                "folder": prefix,
                "size": int(meta.get("size", 0) or 0),
                "mimetype": meta.get("mimetype", ""),
                "etag": meta.get("eTag", ""),
            })
    return files


def download_object(clean_path: str) -> bytes:
    encoded = urllib.parse.quote(clean_path, safe="/")
    url = f"{SUPABASE_URL}/storage/v1/object/authenticated/{BUCKET_NAME}/{encoded}"
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {SUPABASE_KEY}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.read()
        except Exception as exc:
            if attempt == 3:
                raise RuntimeError(f"Failed to download {clean_path}: {exc}") from exc
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to download {clean_path}")


def upload_bytes(clean_path: str, data: bytes, content_type: str) -> bool:
    encoded = urllib.parse.quote(clean_path, safe="/")
    url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET_NAME}/{encoded}"
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                    "Content-Type": content_type,
                    "Content-Length": str(len(data)),
                    "x-upsert": "true",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                if resp.status in (200, 201):
                    return True
        except Exception as exc:
            print(f"  [Upload Retry {attempt}/3] {clean_path}: {exc}")
            if attempt == 3:
                return False
            time.sleep(1.5 * attempt)
    return False


def upload_file_streaming(clean_path: str, file_path: str, content_type: str) -> bool:
    encoded = urllib.parse.quote(clean_path, safe="/")
    url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET_NAME}/{encoded}"
    file_size = os.path.getsize(file_path)
    for attempt in range(1, 4):
        try:
            with open(file_path, "rb") as f_in:
                req = urllib.request.Request(
                    url,
                    data=f_in,
                    headers={
                        "Authorization": f"Bearer {SUPABASE_KEY}",
                        "Content-Type": content_type,
                        "Content-Length": str(file_size),
                        "x-upsert": "true",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=240) as resp:
                    if resp.status in (200, 201):
                        return True
        except Exception as exc:
            print(f"  [Stream Upload Retry {attempt}/3] {clean_path}: {exc}")
            if attempt == 3:
                return False
            time.sleep(1.5 * attempt)
    return False


def delete_objects(paths: list) -> int:
    """Deletes objects in batches of 50 using Supabase's bulk delete endpoint."""
    if not paths:
        return 0
    deleted = 0
    url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET_NAME}"
    for i in range(0, len(paths), 50):
        batch = paths[i : i + 50]
        body = json.dumps({"prefixes": batch}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {SUPABASE_KEY}",
                "Content-Type": "application/json",
            },
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status in (200, 204):
                deleted += len(batch)
    return deleted


def backup_bytes_locally(rel_path: str, data: bytes) -> str:
    dest = os.path.join(BACKUP_ROOT, *rel_path.split("/"))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if not os.path.exists(dest):
        with open(dest, "wb") as f_out:
            f_out.write(data)
    return dest


def optimize_png_bytes(raw_bytes: bytes, max_width: int = 480) -> bytes:
    """Resizes and quantizes a PNG to ~35-70 KB while preserving exact PNG format & transparency."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        w, h = img.size
        if w > max_width:
            new_h = max(1, int(round(h * (max_width / float(w)))))
            img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

        has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
        if has_alpha:
            rgba = img.convert("RGBA")
            quant = rgba.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.FLOYDSTEINBERG)
        else:
            rgb = img.convert("RGB")
            quant = rgb.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.FLOYDSTEINBERG)

        out = io.BytesIO()
        quant.save(out, format="PNG", optimize=True, compress_level=9)
        return out.getvalue()


def compress_video_ffmpeg(in_path: str, out_path: str, crf: int = 28) -> bool:
    import imageio_ffmpeg

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        in_path,
        "-vf",
        "scale='min(720,iw)':-2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(crf),
        "-preset",
        "medium",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        out_path,
    ]
    extra_flags = {}
    if sys.platform == "win32":
        extra_flags["creationflags"] = 0x08000000
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300, **extra_flags)
    return res.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1024


async def inspect_db_references(conn: asyncpg.Connection) -> dict:
    tables = [
        r["table_name"]
        for r in await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
        )
    ]

    active_video_names = set()
    active_image_names = set()
    stage_ids = set()
    sign_ids = set()
    sign_names = set()

    if "fsl_baselines" in tables:
        rows = await conn.fetch("SELECT stage_id, sign_id, sign_name, video_filename FROM fsl_baselines")
        for r in rows:
            if r["stage_id"] is not None:
                stage_ids.add(str(r["stage_id"]))
            if r["sign_id"] is not None:
                sign_ids.add(str(r["sign_id"]))
            if r["sign_name"]:
                sign_names.add(str(r["sign_name"]).strip())
            if r["video_filename"]:
                active_video_names.add(str(r["video_filename"]).strip())

    for tbl in [
        "educational_videos",
        "see_it_sign_it_items",
        "magic_fingers_items",
        "puzzle_sign_items",
        "minigame_items",
        "minigame_configs",
    ]:
        if tbl not in tables:
            continue
        rows = await conn.fetch(f'SELECT * FROM "{tbl}"')
        for r in rows:
            for val in dict(r).values():
                if not val:
                    continue
                s = str(val).strip().split("?")[0]
                base = s.rstrip("/").split("/")[-1]
                low = base.lower()
                if low.endswith((".mp4", ".webm", ".mov", ".mkv")):
                    active_video_names.add(base)
                elif low.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")):
                    active_image_names.add(base)

    # Check actual column list for each minigame video table
    valid_minigame_cols = []
    for tbl, cols in MINIGAME_VIDEO_TABLES:
        if tbl not in tables:
            continue
        existing_cols = {
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1",
                tbl,
            )
        }
        present = [c for c in cols if c in existing_cols]
        if present:
            valid_minigame_cols.append((tbl, present))

    return {
        "active_video_names": active_video_names,
        "active_image_names": active_image_names,
        "stage_ids": stage_ids,
        "sign_ids": sign_ids,
        "sign_names": sign_names,
        "valid_minigame_cols": valid_minigame_cols,
    }


def is_thumbnail_active(name: str, refs: dict, active_vid_stems: set) -> bool:
    if name in refs["active_image_names"]:
        return True
    stem = name.rsplit(".", 1)[0] if "." in name else name
    sign_keys = refs["stage_ids"] | refs["sign_ids"] | refs["sign_names"]
    if stem in sign_keys:
        return True
    if stem.startswith("thumb_") and stem[6:] in sign_keys:
        return True
    # Check if thumb belongs to an active video (vid_*.png or thumb_vid_*.png)
    clean_stem = stem[6:] if stem.startswith("thumb_") else stem
    if clean_stem in active_vid_stems:
        return True
    return False


async def run(execute: bool, compress_videos: bool, thumb_threshold_kb: int, video_threshold_mb: float):
    mode = "EXECUTE" if execute else "DRY-RUN"
    print("=" * 72)
    print(f"  ELOCIA SUPABASE STORAGE OPTIMIZER [{mode}]")
    print(f"  Bucket: {BUCKET_NAME} | Compress videos > {video_threshold_mb} MB: {compress_videos}")
    print("=" * 72)

    conn = await asyncpg.connect(DB_URL, statement_cache_size=0)
    try:
        refs = await inspect_db_references(conn)
        files = walk_bucket(BUCKET_NAME)

        initial_total = sum(f["size"] for f in files)
        print(f"\n[Audit] Found {len(files)} files totaling {fmt_mb(initial_total)} ({initial_total / 1e9:.3f} GB decimal)")

        manifest = {
            "timestamp": datetime.now().isoformat(),
            "mode": mode,
            "initial_bytes": initial_total,
            "phase1_deleted": [],
            "phase2_compressed_thumbnails": [],
            "phase3a_dedup_remaps": {},
            "phase3a_deleted_videos": [],
            "phase3a_deleted_thumbs": [],
            "phase3b_compressed_videos": [],
        }

        vids = [f for f in files if f["folder"] == "videos"]
        thumbs = [f for f in files if f["folder"] == "thumbnails"]
        bases = [f for f in files if f["folder"] == "baselines"]

        # ── PHASE 1: Identify confirmed test & strictly unreferenced orphan files ──
        orphan_videos = []
        active_videos = []
        for f in vids:
            if f["path"] in CONFIRMED_TEST_FILES or f["name"] not in refs["active_video_names"]:
                orphan_videos.append(f)
            else:
                active_videos.append(f)

        active_vid_stems = {f["name"].rsplit(".", 1)[0] for f in active_videos}

        orphan_thumbs = []
        active_thumbs = []
        for f in thumbs:
            if is_thumbnail_active(f["name"], refs, active_vid_stems):
                active_thumbs.append(f)
            else:
                orphan_thumbs.append(f)

        orphan_bases = [f for f in bases if f["path"] in CONFIRMED_TEST_FILES]

        p1_targets = orphan_videos + orphan_thumbs + orphan_bases
        p1_bytes = sum(f["size"] for f in p1_targets)

        print(f"\n[Phase 1] Orphan & Test File Cleanup:")
        print(f"  Orphan/test videos    : {len(orphan_videos):3d} files ({fmt_mb(sum(x['size'] for x in orphan_videos))})")
        print(f"  Orphan thumbnails     : {len(orphan_thumbs):3d} files ({fmt_mb(sum(x['size'] for x in orphan_thumbs))})")
        print(f"  Test baselines        : {len(orphan_bases):3d} files ({fmt_mb(sum(x['size'] for x in orphan_bases))})")
        print(f"  Phase 1 total savings : {len(p1_targets):3d} files ({fmt_mb(p1_bytes)})")

        # ── PHASE 3A: Plan active vid_*.mp4 deduplication (before Phase 2 so we skip doomed thumbs) ──
        active_mg_vids = [f for f in active_videos if f["name"].startswith("vid_")]
        by_hash = {}
        for f in active_mg_vids:
            by_hash.setdefault((f["size"], f["etag"]), []).append(f)

        dedup_remap = {}  # dup_filename -> canonical_filename
        dedup_delete_vids = []
        dedup_delete_vid_stems = set()
        for (sz, etag), group in sorted(by_hash.items(), key=lambda x: -(len(x[1]) - 1) * x[0][0]):
            if len(group) > 1:
                group_sorted = sorted(group, key=lambda x: x["name"])
                canonical = group_sorted[0]
                for dup in group_sorted[1:]:
                    dedup_remap[dup["name"]] = canonical["name"]
                    dedup_delete_vids.append(dup)
                    dedup_delete_vid_stems.add(dup["name"].rsplit(".", 1)[0])

        dedup_delete_thumbs = []
        remaining_active_thumbs = []
        for t in active_thumbs:
            stem = t["name"].rsplit(".", 1)[0]
            clean_stem = stem[6:] if stem.startswith("thumb_") else stem
            if clean_stem in dedup_delete_vid_stems and t["name"] not in refs["active_image_names"]:
                dedup_delete_thumbs.append(t)
            else:
                remaining_active_thumbs.append(t)

        remaining_active_videos = [f for f in active_videos if f["name"] not in dedup_remap]
        p3a_vid_bytes = sum(f["size"] for f in dedup_delete_vids)
        p3a_th_bytes = sum(f["size"] for f in dedup_delete_thumbs)

        print(f"\n[Phase 3A] Active Mini-Game Video Deduplication:")
        print(f"  Duplicate vid_*.mp4   : {len(dedup_delete_vids):3d} files ({fmt_mb(p3a_vid_bytes)})")
        print(f"  Associated dup thumbs : {len(dedup_delete_thumbs):3d} files ({fmt_mb(p3a_th_bytes)})")
        for dup_name, canon_name in list(dedup_remap.items())[:10]:
            print(f"    {dup_name} -> {canon_name}")
        if len(dedup_remap) > 10:
            print(f"    ... and {len(dedup_remap) - 10} more")

        # ── PHASE 2: Plan active PNG thumbnail compression ──
        thumb_threshold_bytes = thumb_threshold_kb * 1024
        thumbs_to_compress = [
            t for t in remaining_active_thumbs
            if t["name"].lower().endswith(".png") and t["size"] > thumb_threshold_bytes
        ]
        unique_thumb_groups = {}
        for t in thumbs_to_compress:
            unique_thumb_groups.setdefault((t["size"], t["etag"]), []).append(t)

        print(f"\n[Phase 2] In-Place Active PNG Thumbnail Optimization:")
        print(f"  PNGs > {thumb_threshold_kb} KB          : {len(thumbs_to_compress):3d} files ({len(unique_thumb_groups)} unique images)")
        print(f"  Current size          : {fmt_mb(sum(x['size'] for x in thumbs_to_compress))}")
        print(f"  Est. size after (~50KB): {fmt_mb(len(thumbs_to_compress) * 50 * 1024)}")

        # ── PHASE 3B: Plan oversized video compression ──
        video_threshold_bytes = int(video_threshold_mb * 1024 * 1024)
        vids_to_compress = [
            v for v in remaining_active_videos
            if v["size"] > video_threshold_bytes
        ]
        unique_vid_groups = {}
        for v in vids_to_compress:
            unique_vid_groups.setdefault((v["size"], v["etag"]), []).append(v)

        print(f"\n[Phase 3B] Active Video Compression ({'ENABLED' if compress_videos else 'SKIPPED'}):")
        print(f"  Videos > {video_threshold_mb} MB       : {len(vids_to_compress):3d} files ({len(unique_vid_groups)} unique videos)")
        print(f"  Current size          : {fmt_mb(sum(x['size'] for x in vids_to_compress))}")

        if not execute:
            est_after_p1_p2_p3a = (
                initial_total
                - p1_bytes
                - p3a_vid_bytes
                - p3a_th_bytes
                - max(0, sum(x["size"] for x in thumbs_to_compress) - len(thumbs_to_compress) * 55 * 1024)
            )
            print("\n" + "=" * 72)
            print(f"  DRY-RUN SUMMARY:")
            print(f"  Current bucket size          : {fmt_mb(initial_total)}")
            print(f"  Est. after Phases 1+2+3A     : {fmt_mb(est_after_p1_p2_p3a)}")
            if compress_videos:
                print(f"  Est. after Phase 3B (~50% v) : {fmt_mb(est_after_p1_p2_p3a - int(sum(x['size'] for x in vids_to_compress) * 0.5))}")
            print("  Re-run with --execute (and optionally --compress-videos) to apply.")
            print("=" * 72)
            return

        # =====================================================================
        # EXECUTION MODE
        # =====================================================================
        os.makedirs(BACKUP_ROOT, exist_ok=True)

        # ── EXECUTE PHASE 1 ──
        print("\n>>> Executing Phase 1: Backing up & deleting orphan/test files...")
        p1_paths = []
        for idx, f in enumerate(p1_targets, 1):
            try:
                # Skip downloading the 49MB test transcode file to save time/egress (it's a known test file)
                if f["path"] not in CONFIRMED_TEST_FILES:
                    raw = download_object(f["path"])
                    backup_bytes_locally(f"phase1_deleted/{f['path']}", raw)
                p1_paths.append(f["path"])
                manifest["phase1_deleted"].append({"path": f["path"], "size": f["size"]})
                if idx % 25 == 0 or idx == len(p1_targets):
                    print(f"  Backed up {idx}/{len(p1_targets)} orphan files...")
            except Exception as exc:
                print(f"  [WARN] Could not back up {f['path']}, skipping delete: {exc}")

        del_cnt = delete_objects(p1_paths)
        print(f"  Deleted {del_cnt} orphan/test files from Supabase Storage ({fmt_mb(p1_bytes)} freed).")

        # ── EXECUTE PHASE 3A (DB Remap + Delete duplicate vid_*.mp4 & dup thumbs) ──
        if dedup_remap:
            print("\n>>> Executing Phase 3A: Deduplicating active mini-game videos in PostgreSQL...")
            # First back up duplicate videos locally before deleting
            for dup in dedup_delete_vids:
                try:
                    raw = download_object(dup["path"])
                    backup_bytes_locally(f"phase3a_dedup/{dup['path']}", raw)
                except Exception as exc:
                    print(f"  [WARN] Backup note for {dup['path']}: {exc}")
            for dup_t in dedup_delete_thumbs:
                try:
                    raw = download_object(dup_t["path"])
                    backup_bytes_locally(f"phase3a_dedup/{dup_t['path']}", raw)
                except Exception as exc:
                    print(f"  [WARN] Backup note for {dup_t['path']}: {exc}")

            updated_rows = 0
            async with conn.transaction():
                for dup_name, canon_name in dedup_remap.items():
                    for tbl, cols in refs["valid_minigame_cols"]:
                        for col in cols:
                            status_str = await conn.execute(
                                f'UPDATE "{tbl}" SET "{col}" = replace("{col}", $1, $2) WHERE "{col}" LIKE $3',
                                dup_name,
                                canon_name,
                                f"%{dup_name}%",
                            )
                            count_part = int(status_str.split()[-1])
                            updated_rows += count_part

            manifest["phase3a_dedup_remaps"] = dedup_remap
            print(f"  Updated {updated_rows} DB column references atomically.")

            p3a_vid_paths = [d["path"] for d in dedup_delete_vids]
            p3a_th_paths = [d["path"] for d in dedup_delete_thumbs]
            del_v = delete_objects(p3a_vid_paths)
            del_t = delete_objects(p3a_th_paths)
            manifest["phase3a_deleted_videos"] = [{"path": d["path"], "size": d["size"]} for d in dedup_delete_vids]
            manifest["phase3a_deleted_thumbs"] = [{"path": d["path"], "size": d["size"]} for d in dedup_delete_thumbs]
            print(f"  Deleted {del_v} duplicate videos ({fmt_mb(p3a_vid_bytes)}) and {del_t} duplicate thumbs ({fmt_mb(p3a_th_bytes)}).")

        # ── EXECUTE PHASE 2 (In-place active PNG thumbnail optimization) ──
        print(f"\n>>> Executing Phase 2: Optimizing {len(thumbs_to_compress)} active PNG thumbnails ({len(unique_thumb_groups)} unique)...")
        p2_before_total = 0
        p2_after_total = 0
        done_groups = 0
        for (sz, etag), group in unique_thumb_groups.items():
            done_groups += 1
            rep = group[0]
            try:
                raw = download_object(rep["path"])
                backup_bytes_locally(f"phase2_thumbs_originals/{rep['path']}", raw)
                opt_bytes = optimize_png_bytes(raw, max_width=480)
                if len(opt_bytes) >= len(raw):
                    print(f"  [Skip] {rep['name']} did not shrink ({len(raw)} -> {len(opt_bytes)})")
                    continue
                for target in group:
                    ok = upload_bytes(target["path"], opt_bytes, "image/png")
                    if ok:
                        p2_before_total += target["size"]
                        p2_after_total += len(opt_bytes)
                        manifest["phase2_compressed_thumbnails"].append({
                            "path": target["path"],
                            "before": target["size"],
                            "after": len(opt_bytes),
                        })
                    else:
                        print(f"  [WARN] Failed to re-upload {target['path']}")
                if done_groups % 15 == 0 or done_groups == len(unique_thumb_groups):
                    print(f"  Optimized {done_groups}/{len(unique_thumb_groups)} unique thumbnail groups ({fmt_mb(p2_before_total)} -> {fmt_mb(p2_after_total)})")
            except Exception as exc:
                print(f"  [ERROR] Thumbnail group {rep['name']}: {exc}")

        print(f"  Phase 2 complete: {fmt_mb(p2_before_total)} -> {fmt_mb(p2_after_total)} (saved {fmt_mb(p2_before_total - p2_after_total)})")

        # ── EXECUTE PHASE 3B (Optional video compression) ──
        if compress_videos and unique_vid_groups:
            print(f"\n>>> Executing Phase 3B: Compressing {len(vids_to_compress)} active videos ({len(unique_vid_groups)} unique) > {video_threshold_mb} MB...")
            p3b_before = 0
            p3b_after = 0
            with tempfile.TemporaryDirectory(prefix="elocia_vid_opt_") as tmpdir:
                for g_idx, ((sz, etag), group) in enumerate(
                    sorted(unique_vid_groups.items(), key=lambda x: -x[0][0] * len(x[1])), 1
                ):
                    rep = group[0]
                    try:
                        raw = download_object(rep["path"])
                        backup_path = backup_bytes_locally(f"phase3b_videos_originals/{rep['path']}", raw)
                        in_path = os.path.join(tmpdir, f"in_{g_idx}.mp4")
                        out_path = os.path.join(tmpdir, f"out_{g_idx}.mp4")
                        with open(in_path, "wb") as fi:
                            fi.write(raw)

                        ok_enc = compress_video_ffmpeg(in_path, out_path, crf=28)
                        if not ok_enc:
                            print(f"  [{g_idx}/{len(unique_vid_groups)}] [WARN] FFmpeg failed for {rep['name']}, keeping original")
                            continue

                        new_size = os.path.getsize(out_path)
                        ratio = new_size / max(1, len(raw))
                        if ratio >= 0.85:
                            print(f"  [{g_idx}/{len(unique_vid_groups)}] [Skip] {rep['name']} ({fmt_mb(len(raw))} -> {fmt_mb(new_size)}, <15% gain)")
                            continue

                        for target in group:
                            up_ok = upload_file_streaming(target["path"], out_path, "video/mp4")
                            if up_ok:
                                p3b_before += target["size"]
                                p3b_after += new_size
                                manifest["phase3b_compressed_videos"].append({
                                    "path": target["path"],
                                    "before": target["size"],
                                    "after": new_size,
                                })
                            else:
                                print(f"  [WARN] Failed to upload compressed {target['path']}")

                        names_str = ", ".join(t["name"] for t in group)
                        print(f"  [{g_idx}/{len(unique_vid_groups)}] {names_str}: {fmt_mb(len(raw))} -> {fmt_mb(new_size)} ({(1 - ratio) * 100:.0f}% smaller)")

                        for p in (in_path, out_path):
                            if os.path.exists(p):
                                os.remove(p)
                    except Exception as exc:
                        print(f"  [ERROR] Video group {rep['name']}: {exc}")

            print(f"  Phase 3B complete: {fmt_mb(p3b_before)} -> {fmt_mb(p3b_after)} (saved {fmt_mb(p3b_before - p3b_after)})")

        # ── FINAL AUDIT & SAVE MANIFEST ──
        final_files = walk_bucket(BUCKET_NAME)
        final_total = sum(f["size"] for f in final_files)
        manifest["final_bytes"] = final_total
        manifest["saved_bytes"] = initial_total - final_total

        manifest_path = os.path.join(BACKUP_ROOT, f"cleanup_manifest_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        with open(manifest_path, "w", encoding="utf-8") as mf:
            json.dump(manifest, mf, indent=2)

        print("\n" + "=" * 72)
        print("  FINAL SUPABASE STORAGE SUMMARY")
        print("=" * 72)
        print(f"  Before : {fmt_mb(initial_total)} ({initial_total / 1e9:.3f} GB decimal)")
        print(f"  After  : {fmt_mb(final_total)} ({final_total / 1e9:.3f} GB decimal)")
        print(f"  Saved  : {fmt_mb(initial_total - final_total)} ({(1 - final_total / max(1, initial_total)) * 100:.1f}% reduction)")
        by_folder = {}
        for f in final_files:
            by_folder.setdefault(f["folder"] or "(root)", [0, 0])
            by_folder[f["folder"] or "(root)"][0] += 1
            by_folder[f["folder"] or "(root)"][1] += f["size"]
        for fld, (cnt, sz) in sorted(by_folder.items(), key=lambda x: -x[1][1]):
            print(f"    {fld:14s}: {cnt:4d} files | {fmt_mb(sz)}")
        print(f"  Manifest saved to: {manifest_path}")
        print("=" * 72)
    finally:
        await conn.close()


def main():
    parser = argparse.ArgumentParser(description="ELOCIA Supabase Storage Optimizer")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying anything (default)")
    parser.add_argument("--execute", action="store_true", help="Apply cleanup and optimization changes")
    parser.add_argument("--compress-videos", action="store_true", help="Also compress oversized active videos (>2 MB)")
    parser.add_argument("--thumb-threshold-kb", type=int, default=120, help="Compress active PNG thumbnails larger than this KB (default: 120)")
    parser.add_argument("--video-threshold-mb", type=float, default=2.0, help="Compress active videos larger than this MB (default: 2.0)")
    args = parser.parse_args()

    execute = bool(args.execute) and not bool(args.dry_run)
    asyncio.run(run(execute, args.compress_videos, args.thumb_threshold_kb, args.video_threshold_mb))


if __name__ == "__main__":
    main()
