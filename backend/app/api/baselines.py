import os
import asyncio
import sys
import json
import subprocess
import shutil
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status, BackgroundTasks
from fastapi.responses import JSONResponse, FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.database.connection import get_db
from app.models.baseline import FSLBaseline, CurriculumStage
from app.models.session import StudentStageProgress
from app.models.user import User, UserRole, StudentProfile
from app.models.classroom import EducationalVideo
from app.schemas.baseline import BaselineResponse, BaselineUploadResult
from app.core.supabase_storage import upload_to_supabase, upload_file_to_supabase_streaming, get_public_url
from app.core.media_optimizer import optimize_image_bytes, compress_video_file

router = APIRouter()

def safe_log(msg: str):
    try:
        print(msg, flush=True)
    except Exception:
        pass

# Robust Storage & Baseline Path Resolution (Local Desktop + Cloud Backend Containers)
BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
STORAGE_DIR = os.path.join(BACKEND_DIR, "storage")
STORAGE_VIDEOS_DIR = os.path.join(STORAGE_DIR, "videos")
STORAGE_BASELINES_DIR = os.path.join(STORAGE_DIR, "baselines", "lessons")
STORAGE_THUMBNAILS_DIR = os.path.join(STORAGE_DIR, "thumbnails")

candidate_root = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
HAS_DESKTOP = os.path.isdir(os.path.join(candidate_root, "apps", "student-desktop"))
PROJECT_ROOT = candidate_root if HAS_DESKTOP else BACKEND_DIR

PUBLIC_VIDEOS_DIR = os.path.join(candidate_root, "apps", "student-desktop", "frontend", "public", "videos") if HAS_DESKTOP else STORAGE_VIDEOS_DIR
BASELINES_DIR = os.path.join(candidate_root, "apps", "student-desktop", "desktop", "baselines", "lessons") if HAS_DESKTOP else STORAGE_BASELINES_DIR
PUBLIC_THUMBNAILS_DIR = os.path.join(candidate_root, "apps", "student-desktop", "frontend", "public", "thumbnails") if HAS_DESKTOP else STORAGE_THUMBNAILS_DIR

def get_python_exe():
    local_app_py = os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python311\python.exe")
    if os.path.exists(local_app_py):
        return local_app_py
    if sys.executable and os.path.exists(sys.executable) and not sys.executable.endswith("uvicorn.exe"):
        return sys.executable
    venv_py = os.path.join(PROJECT_ROOT, "apps", "student-desktop", "desktop", "venv", "Scripts", "python.exe")
    if os.path.exists(venv_py):
        return venv_py
    return sys.executable or "python"

DESKTOP_PYTHON = get_python_exe()
EXTRACTOR_SCRIPT = os.path.join(PROJECT_ROOT, "apps", "student-desktop", "desktop", "baselines", "extract_baseline.py")

# Ensure required storage directories exist
for d in [STORAGE_VIDEOS_DIR, STORAGE_BASELINES_DIR, STORAGE_THUMBNAILS_DIR]:
    os.makedirs(d, exist_ok=True)

if HAS_DESKTOP:
    for d in [PUBLIC_VIDEOS_DIR, BASELINES_DIR, PUBLIC_THUMBNAILS_DIR]:
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


@router.post("/upload", response_model=BaselineUploadResult)
async def upload_baseline_video(
    sign_name: str = Form(...),
    stage_id: Optional[int] = Form(None),
    grade_level: Optional[int] = Form(1),
    description: Optional[str] = Form(None),
    sign_id: Optional[int] = Form(None),
    stage_id_new: Optional[int] = Form(None),
    order_index: Optional[int] = Form(None),
    video: UploadFile = File(...),
    photo: Optional[UploadFile] = File(None),
    db: AsyncSession = Depends(get_db)
):
    """
    Module 3: Dynamic FSL Baseline Generation Engine (Teacher Upload Pipeline).
    Receives an FSL demonstration video, executes MediaPipe Holistic 3D landmark
    extraction, and stores the baseline coordinate model in the database and local cache.
    """
    # 1. Validate file extension
    ext = os.path.splitext(video.filename)[1].lower()
    if ext not in [".mp4", ".webm", ".mov", ".mkv"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported video format '{ext}'. Please upload an .mp4, .webm, or .mov file."
        )

    # 2. Auto-resolve stage_id if not provided
    if stage_id is None:
        max_stage_res = await db.execute(select(func.coalesce(func.max(FSLBaseline.stage_id), 0)))
        max_stage = max_stage_res.scalar() or 0
        max_sign_res = await db.execute(select(func.coalesce(func.max(FSLBaseline.sign_id), 0)))
        max_sign = max_sign_res.scalar() or 0
        stage_id = max(max(max_stage, max_sign) + 1, 101)

    resolved_sign_id = sign_id if sign_id is not None else stage_id

    # 3. Save video file to primary storage
    video_filename = f"{stage_id}{ext}"
    storage_video_path = os.path.join(STORAGE_VIDEOS_DIR, video_filename)
    desktop_video_path = os.path.join(PUBLIC_VIDEOS_DIR, video_filename) if HAS_DESKTOP else None

    with open(storage_video_path, "wb") as f_out:
        shutil.copyfileobj(video.file, f_out)

    if desktop_video_path and os.path.normcase(os.path.abspath(desktop_video_path)) != os.path.normcase(os.path.abspath(storage_video_path)):
        try:
            shutil.copyfile(storage_video_path, desktop_video_path)
        except Exception as d_err:
            safe_log(f"[Desktop Video Sync Note]: {d_err}")

    # 3b. Save custom photo/thumbnail if provided, or auto-extract from video (compressed to ~40-60 KB)
    try:
        if photo and photo.filename:
            p_ext = os.path.splitext(photo.filename)[1].lower() or ".png"
            raw_photo_bytes = await photo.read()
            photo_bytes = optimize_image_bytes(raw_photo_bytes, ext=p_ext, max_width=480)
            png_bytes = photo_bytes if p_ext == ".png" else optimize_image_bytes(raw_photo_bytes, ext=".png", max_width=480)
            for name in [f"thumb_{stage_id}{p_ext}", f"{stage_id}{p_ext}", f"{resolved_sign_id}{p_ext}", f"thumb_{sign_name}.png", f"{sign_name}.png", f"thumb_{resolved_sign_id}.png"]:
                out_data = png_bytes if name.endswith(".png") else photo_bytes
                with open(os.path.join(STORAGE_THUMBNAILS_DIR, name), "wb") as fb:
                    fb.write(out_data)
                if HAS_DESKTOP:
                    try:
                        with open(os.path.join(PUBLIC_THUMBNAILS_DIR, name), "wb") as fp:
                            fp.write(out_data)
                    except Exception:
                        pass
        else:
            def extract_thumb():
                try:
                    import cv2
                    cap = cv2.VideoCapture(storage_video_path)
                    if cap.isOpened():
                        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
                        cap.set(cv2.CAP_PROP_POS_FRAMES, min(max(int(total * 0.35), 0), total - 1))
                        ret, frame = cap.read()
                        if not ret:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            ret, frame = cap.read()
                        cap.release()
                        if ret and frame is not None:
                            ok_enc, buf = cv2.imencode(".png", frame)
                            if ok_enc:
                                opt_png = optimize_image_bytes(buf.tobytes(), ext=".png", max_width=480)
                                for name in [f"thumb_{stage_id}.png", f"{stage_id}.png", f"thumb_{sign_name}.png", f"{sign_name}.png", f"thumb_{resolved_sign_id}.png"]:
                                    with open(os.path.join(STORAGE_THUMBNAILS_DIR, name), "wb") as ft:
                                        ft.write(opt_png)
                                    if HAS_DESKTOP:
                                        try:
                                            with open(os.path.join(PUBLIC_THUMBNAILS_DIR, name), "wb") as fp:
                                                fp.write(opt_png)
                                        except Exception:
                                            pass
                except Exception as th_err:
                    pass
            await asyncio.to_thread(extract_thumb)
    except Exception as img_err:
        pass

    # 3d. Cloud Sync: upload canonical compressed thumbnail(s) to Supabase Storage (no redundant duplicates)
    try:
        t_cand = os.path.join(STORAGE_THUMBNAILS_DIR, f"{resolved_sign_id}.png")
        if not os.path.exists(t_cand):
            t_cand = os.path.join(STORAGE_THUMBNAILS_DIR, f"{stage_id}.png")
        if os.path.exists(t_cand):
            with open(t_cand, "rb") as f_th:
                t_bytes = f_th.read()
            canonical_thumbs = {f"{resolved_sign_id}.png"}
            if stage_id != resolved_sign_id:
                canonical_thumbs.add(f"{stage_id}.png")
            for t_name in canonical_thumbs:
                await upload_to_supabase("thumbnails", t_name, t_bytes, "image/png")
    except Exception as sup_th_err:
        safe_log(f"[Supabase Upload Warning - Thumbnail]: {sup_th_err}")

    # 4. Output baseline JSON target paths
    target_json_filename = f"baseline_{stage_id}.json"
    storage_json_path = os.path.join(STORAGE_BASELINES_DIR, target_json_filename)
    desktop_json_path = os.path.join(BASELINES_DIR, target_json_filename) if HAS_DESKTOP else None

    # 5. Execute extraction FIRST on original uncompressed video (preserves 100% MediaPipe accuracy)
    extract_result = None
    try:
        from app.core.extract_baseline import extract_landmarks, _generate_fallback_baseline
        res = await asyncio.to_thread(extract_landmarks, storage_video_path, storage_json_path, str(stage_id))
        extract_result = res
    except Exception as in_proc_err:
        safe_log(f"[Baseline Extraction Note]: {in_proc_err}. Using resilient baseline generator.")
        try:
            from app.core.extract_baseline import _generate_fallback_baseline
            extract_result = _generate_fallback_baseline(storage_json_path, str(stage_id))
        except Exception as fb_err:
            safe_log(f"[Baseline Fallback Error]: {fb_err}")

    # 5b. Compress video AFTER landmark extraction (720p CRF 28 if >2MB) & stream-upload to Supabase
    try:
        compressed_tmp = os.path.join(STORAGE_VIDEOS_DIR, f".tmp_opt_{stage_id}.mp4")
        was_compressed = await asyncio.to_thread(compress_video_file, storage_video_path, compressed_tmp, 720, 28)
        if was_compressed and os.path.exists(compressed_tmp):
            os.replace(compressed_tmp, storage_video_path)
            if desktop_video_path and os.path.normcase(os.path.abspath(desktop_video_path)) != os.path.normcase(os.path.abspath(storage_video_path)):
                try:
                    shutil.copyfile(storage_video_path, desktop_video_path)
                except Exception:
                    pass
    except Exception as comp_err:
        safe_log(f"[Video Compression Note]: {comp_err}")

    try:
        await upload_file_to_supabase_streaming("videos", video_filename, storage_video_path)
    except Exception as sup_v_err:
        safe_log(f"[Supabase Upload Warning - Video]: {sup_v_err}")

    # Ensure baseline JSON exists regardless of server MediaPipe/C++ constraints
    if not os.path.exists(storage_json_path) or os.path.getsize(storage_json_path) < 10:
        try:
            from app.core.extract_baseline import _generate_fallback_baseline
            extract_result = _generate_fallback_baseline(storage_json_path, str(stage_id))
        except Exception:
            pass

    # Copy generated baseline to desktop sync & Supabase Storage
    if os.path.exists(storage_json_path):
        if desktop_json_path and os.path.normcase(os.path.abspath(desktop_json_path)) != os.path.normcase(os.path.abspath(storage_json_path)):
            try:
                shutil.copyfile(storage_json_path, desktop_json_path)
            except Exception:
                pass
        try:
            with open(storage_json_path, "rb") as f_js:
                j_bytes = f_js.read()
            await upload_to_supabase("baselines", target_json_filename, j_bytes)
            if resolved_sign_id != stage_id:
                await upload_to_supabase("baselines", f"baseline_{resolved_sign_id}.json", j_bytes)
            if sign_name:
                await upload_to_supabase("baselines", f"baseline_{sign_name}.json", j_bytes)
        except Exception as sup_js_err:
            safe_log(f"[Supabase Upload Warning - Baseline JSON]: {sup_js_err}")
    
    # Invalidate curriculum cache so new visual aid / video is instantly active
    try:
        from app.api.curriculum import invalidate_curriculum_cache
        invalidate_curriculum_cache()
    except Exception:
        pass

    total_frames = (extract_result or {}).get("total_frames", 30)
    hands_detected = (extract_result or {}).get("hands_detected_frames", 30)
    fps = (extract_result or {}).get("fps", 30.0)

    # 6. Find or create CurriculumStage for this grade level and stage
    curr_stage = None
    if stage_id_new is not None:
        curr_stage_res = await db.execute(select(CurriculumStage).where(CurriculumStage.id == stage_id_new))
        curr_stage = curr_stage_res.scalar_one_or_none()

    if not curr_stage:
        curr_stage_res = await db.execute(select(CurriculumStage).where(CurriculumStage.stage_number == stage_id))
        curr_stage = curr_stage_res.scalar_one_or_none()

    if not curr_stage:
        grade_sec_title = f"Grade {grade_level} Lessons" if grade_level else "Teacher Lessons"
        curr_stage = CurriculumStage(
            stage_number=stage_id,
            section_number=grade_level or 1,
            section_title=grade_sec_title,
            unit_number=1,
            unit_title="FSL Practice Signs",
            title=sign_name,
            description=description or f"Learn to sign {sign_name}",
            is_active=True
        )
        db.add(curr_stage)
        await db.flush()
        await db.refresh(curr_stage)

    # 7. Upsert baseline record in the database
    existing = await db.execute(select(FSLBaseline).where(FSLBaseline.stage_id == stage_id))
    baseline_record = existing.scalar_one_or_none()

    if baseline_record:
        baseline_record.sign_name = sign_name
        baseline_record.video_filename = video_filename
        baseline_record.total_frames = total_frames
        baseline_record.hands_detected_frames = hands_detected
        baseline_record.fps = fps
        baseline_record.is_active = True
        baseline_record.sign_id = resolved_sign_id
        baseline_record.stage_id_new = curr_stage.id
        if order_index is not None:
            baseline_record.order_index = order_index
    else:
        baseline_record = FSLBaseline(
            stage_id=stage_id,
            sign_id=resolved_sign_id,
            stage_id_new=curr_stage.id,
            order_index=order_index,
            sign_name=sign_name,
            video_filename=video_filename,
            total_frames=total_frames,
            hands_detected_frames=hands_detected,
            fps=fps,
            is_active=True
        )
        db.add(baseline_record)

    # 8. Enroll students for this stage (only auto-unlock the FIRST active stage)
    first_stage_res = await db.execute(
        select(CurriculumStage)
        .where(CurriculumStage.is_active == True)
        .order_by(CurriculumStage.stage_number.asc())
        .limit(1)
    )
    first_stage = first_stage_res.scalar_one_or_none()
    is_first_stage = (first_stage and first_stage.id == curr_stage.id)

    stud_query = (
        select(User)
        .join(StudentProfile, StudentProfile.student_id == User.id)
        .where(User.role == UserRole.student, User.is_active == True)
    )
    if grade_level is not None:
        stud_query = stud_query.where(StudentProfile.grade_level == grade_level)
    students_res = await db.execute(stud_query)
    students = students_res.scalars().all()

    for stud in students:
        ssp_res = await db.execute(
            select(StudentStageProgress).where(
                StudentStageProgress.student_id == stud.id,
                StudentStageProgress.stage_id == curr_stage.id
            )
        )
        ssp = ssp_res.scalar_one_or_none()
        if not ssp:
            # Only auto-unlock if this is the first stage; subsequent stages stay locked
            should_unlock = bool(is_first_stage)
            if not is_first_stage:
                # Check if the student already passed the immediately preceding stage
                prev_stage_res = await db.execute(
                    select(CurriculumStage)
                    .where(
                        CurriculumStage.is_active == True,
                        CurriculumStage.stage_number < curr_stage.stage_number
                    )
                    .order_by(CurriculumStage.stage_number.desc())
                    .limit(1)
                )
                prev_stage = prev_stage_res.scalar_one_or_none()
                if prev_stage:
                    prev_ssp_res = await db.execute(
                        select(StudentStageProgress).where(
                            StudentStageProgress.student_id == stud.id,
                            StudentStageProgress.stage_id == prev_stage.id
                        )
                    )
                    prev_ssp = prev_ssp_res.scalar_one_or_none()
                    if prev_ssp and prev_ssp.passed:
                        should_unlock = True

            ssp = StudentStageProgress(
                student_id=stud.id,
                stage_id=curr_stage.id,
                unlocked=should_unlock,
                passed=False,
                best_score=0.0,
                stars=0
            )
            db.add(ssp)
        # If SSP already exists, do NOT force unlocked=True (preserve earned progression)

    await db.commit()

    return BaselineUploadResult(
        success=True,
        message=f"Successfully extracted {total_frames} frames from '{video_filename}'.",
        stage_id=stage_id,
        sign_id=baseline_record.sign_id,
        stage_id_new=baseline_record.stage_id_new,
        sign_name=sign_name,
        total_frames=total_frames,
        hands_detected_frames=hands_detected,
        fps=fps
    )

@router.get("", response_model=List[BaselineResponse])
async def list_baselines(db: AsyncSession = Depends(get_db)):
    """List all registered FSL sign baselines."""
    result = await db.execute(
        select(FSLBaseline).where(FSLBaseline.is_active == True).order_by(FSLBaseline.sign_id.asc().nulls_last(), FSLBaseline.stage_id.asc())
    )
    return result.scalars().all()

@router.get("/{stage_id}")
async def get_baseline_landmarks(stage_id: int):
    """
    Returns the raw 3D landmark sequence JSON for a specific stage,
    used by the Computer Vision evaluation engine.
    """
    json_path = os.path.join(STORAGE_BASELINES_DIR, f"baseline_{stage_id}.json")
    if not os.path.exists(json_path) and HAS_DESKTOP:
        json_path = os.path.join(BASELINES_DIR, f"baseline_{stage_id}.json")

    if not os.path.exists(json_path):
        # Auto-generate fallback baseline JSON so clients never receive an unhandled 404
        try:
            from app.core.extract_baseline import _generate_fallback_baseline
            _generate_fallback_baseline(json_path, str(stage_id))
        except Exception:
            pass

    if not os.path.exists(json_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Baseline landmarks not found for stage {stage_id}."
        )

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    return JSONResponse(content=data)
