"""
media_optimizer.py
Lightweight image/video optimization and content-hash deduplication helpers
designed to keep Supabase Storage well within the 1 GB Free Plan quota while
remaining safe for Render's 512 MB RAM limit.
"""

import hashlib
import io
import os
import subprocess
import sys
from typing import Optional


def content_hash_filename(prefix: str, data: bytes, ext: str) -> str:
    """Generates a deterministic filename from file content for automatic deduplication."""
    digest = hashlib.sha256(data).hexdigest()[:12]
    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    return f"{prefix}_{digest}{clean_ext}"


def optimize_image_bytes(
    data: bytes,
    ext: str = ".png",
    max_width: int = 480,
    jpeg_quality: int = 82,
) -> bytes:
    """
    Resizes and compresses raster images (PNG, JPG, JPEG, WEBP) in memory.
    - PNGs are resized and quantized to 256 colors (preserving alpha transparency),
      shrinking typical 1080p ~2-4 MB PNGs down to ~35-65 KB.
    - SVGs and GIFs are returned untouched.
    - Always returns the original bytes if optimization fails or doesn't shrink the file.
    """
    if not data:
        return data

    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if clean_ext in (".svg", ".gif"):
        return data

    # Primary path: Pillow (best PNG quantization + alpha preservation)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            if w > max_width:
                new_h = max(1, int(round(h * (max_width / float(w)))))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

            out = io.BytesIO()
            if clean_ext == ".png":
                has_alpha = img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                )
                if has_alpha:
                    quant = img.convert("RGBA").quantize(
                        colors=256,
                        method=Image.Quantize.FASTOCTREE,
                        dither=Image.Dither.FLOYDSTEINBERG,
                    )
                else:
                    quant = img.convert("RGB").quantize(
                        colors=256,
                        method=Image.Quantize.MEDIANCUT,
                        dither=Image.Dither.FLOYDSTEINBERG,
                    )
                quant.save(out, format="PNG", optimize=True, compress_level=9)
            elif clean_ext in (".jpg", ".jpeg"):
                img.convert("RGB").save(
                    out, format="JPEG", quality=jpeg_quality, optimize=True, progressive=True
                )
            elif clean_ext == ".webp":
                img.save(out, format="WEBP", quality=jpeg_quality, method=6)
            else:
                return data

            result = out.getvalue()
            return result if 0 < len(result) < len(data) else data
    except Exception:
        pass

    # Fallback path: OpenCV (already bundled with backend)
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(data, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
        if frame is None:
            return data
        h, w = frame.shape[:2]
        if w > max_width:
            new_h = max(1, int(round(h * (max_width / float(w)))))
            frame = cv2.resize(frame, (max_width, new_h), interpolation=cv2.INTER_AREA)

        if clean_ext == ".png":
            ok, buf = cv2.imencode(".png", frame, [cv2.IMWRITE_PNG_COMPRESSION, 9])
        elif clean_ext in (".jpg", ".jpeg"):
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
        elif clean_ext == ".webp":
            ok, buf = cv2.imencode(".webp", frame, [cv2.IMWRITE_WEBP_QUALITY, jpeg_quality])
        else:
            return data

        if ok:
            result = buf.tobytes()
            return result if 0 < len(result) < len(data) else data
    except Exception:
        pass

    return data


def compress_video_file(
    input_path: str,
    output_path: str,
    max_width: int = 720,
    crf: int = 28,
    min_size_bytes: int = 2 * 1024 * 1024,
    preset: str = "ultrafast",
) -> bool:
    """
    Compresses a video file using Render-RAM-safe single-threaded FFmpeg H.264.
    Skips compression if the input is already <= min_size_bytes or if output is not smaller.
    Returns True if output_path was successfully created and is smaller than input_path.
    """
    if not os.path.exists(input_path):
        return False

    orig_size = os.path.getsize(input_path)
    if orig_size <= min_size_bytes:
        return False

    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ffmpeg_exe = "ffmpeg"

    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        input_path,
        "-vf",
        f"scale='min({max_width},iw)':-2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        preset,
        "-threads",
        "1",
        "-max_muxing_queue_size",
        "1024",
        "-crf",
        str(crf),
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        output_path,
    ]

    extra_flags = {}
    if sys.platform == "win32":
        extra_flags["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=180,
            **extra_flags,
        )
        if res.returncode == 0 and os.path.exists(output_path):
            new_size = os.path.getsize(output_path)
            if 1024 < new_size < int(orig_size * 0.90):
                return True
        if os.path.exists(output_path):
            os.remove(output_path)
    except Exception:
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except Exception:
                pass
    return False
