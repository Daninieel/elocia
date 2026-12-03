import cv2
import numpy as np
import os
import sys


def _get_cascade():
    candidates = [
        os.path.join(os.path.dirname(__file__), 'haarcascade_frontalface_default.xml'),
        os.path.join(getattr(sys, '_MEIPASS', ''), 'services', 'haarcascade_frontalface_default.xml'),
        os.path.join(getattr(sys, '_MEIPASS', ''), 'haarcascade_frontalface_default.xml'),
        os.path.join(os.path.dirname(sys.executable), 'services', 'haarcascade_frontalface_default.xml'),
        os.path.join(
            getattr(cv2, 'data', None) and getattr(cv2.data, 'haarcascades', '') or '',
            'haarcascade_frontalface_default.xml',
        ),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            try:
                casc = cv2.CascadeClassifier(p)
                if not casc.empty():
                    print(f"[CameraCheck] Loaded fallback face cascade from: {p}")
                    return casc
            except Exception as e:
                print(f"[CameraCheck Warning] Error loading cascade from {p}: {e}")
    return None


# Fallback OpenCV face detector (used only if MediaPipe is unavailable)
face_cascade = _get_cascade()


class CameraFramingAnalyzer:
    """
    Stateful upper-body camera framing analyzer aligned with ELOCIA's FSL evaluation pipeline.

    Uses MediaPipe Pose (Lite, model_complexity=0) + MediaPipe Face Detection (model_selection=0)
    to verify that:
      - Only one foreground student is in view.
      - Both shoulders and signing space fit comfortably inside the camera frame.
      - Shoulder width stays safely inside [0.16, 0.44] (well above /ws/evaluate's 0.12 floor
        and aligned with ELOCIA's ~0.25 reference baseline median).
      - EMA smoothing, hysteresis bands, and a 3-frame stability debounce prevent UI flicker.
    """

    def __init__(self, use_mediapipe=True, ema_alpha=0.45, stable_frames=3):
        self.ema_alpha = ema_alpha
        self.stable_frames = stable_frames

        self._pose = None
        self._face_det = None
        self._mp_ready = False

        if use_mediapipe:
            try:
                import mediapipe as mp
                self._pose = mp.solutions.pose.Pose(
                    static_image_mode=False,
                    model_complexity=0,
                    smooth_landmarks=True,
                    min_detection_confidence=0.5,
                    min_tracking_confidence=0.5,
                )
                self._face_det = mp.solutions.face_detection.FaceDetection(
                    model_selection=0,
                    min_detection_confidence=0.5,
                )
                self._mp_ready = True
            except Exception as e:
                print(f"[CameraCheck Warning] MediaPipe init failed, falling back to Haar: {e}")
                self._mp_ready = False

        self.reset()

    def reset(self):
        self.ema = {
            "shoulder_width": None,
            "face_ratio": None,
            "center_x": None,
            "nose_y": None,
            "shoulder_y": None,
        }
        self.committed_status = "not-detected"
        self.committed_message = "No person detected! Please step into the frame."
        self.pending_status = None
        self.pending_count = 0
        self.missed_frames = 0

    def close(self):
        for model in (self._pose, self._face_det):
            if model is not None:
                try:
                    model.close()
                except Exception:
                    pass
        self._pose = None
        self._face_det = None
        self._mp_ready = False

    def _update_ema(self, key, value):
        if value is None:
            return self.ema[key]
        prev = self.ema[key]
        if prev is None:
            self.ema[key] = float(value)
        else:
            self.ema[key] = self.ema_alpha * float(value) + (1.0 - self.ema_alpha) * prev
        return self.ema[key]

    def _apply_debounce(self, raw_status, raw_message):
        if raw_status == self.committed_status:
            self.pending_status = None
            self.pending_count = 0
            self.committed_message = raw_message
            return self.committed_status, self.committed_message

        if raw_status == self.pending_status:
            self.pending_count += 1
        else:
            self.pending_status = raw_status
            self.pending_count = 1

        if self.pending_count >= self.stable_frames:
            self.committed_status = raw_status
            self.committed_message = raw_message
            self.pending_status = None
            self.pending_count = 0

        return self.committed_status, self.committed_message

    @staticmethod
    def _enhance_low_light(frame):
        """Applies CLAHE to luminance channel only when frame is genuinely dim."""
        ycrcb = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb)
        y, cr, cb = cv2.split(ycrcb)
        if float(np.mean(y)) >= 95.0:
            return frame
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        y_enhanced = clahe.apply(y)
        enhanced_ycrcb = cv2.merge((y_enhanced, cr, cb))
        return cv2.cvtColor(enhanced_ycrcb, cv2.COLOR_YCrCb2BGR)

    def evaluate_measurements(self, face_boxes, pose_data):
        """
        Pure framing evaluation from normalized measurements (unit-testable without webcam).

        face_boxes: list of dicts with keys {'xmin', 'ymin', 'width', 'height'} in [0, 1]
        pose_data: dict or None with keys 'nose', 'left_shoulder', 'right_shoulder',
                   each a dict {'x', 'y', 'visibility'}.
        Returns: (status, message, metrics)
        """
        valid_faces = [
            f for f in (face_boxes or [])
            if f.get("width", 0.0) > 0.03 and f.get("height", 0.0) > 0.03
        ]

        # 1. Multi-person interference check
        if len(valid_faces) > 1:
            sorted_faces = sorted(valid_faces, key=lambda f: f["width"] * f["height"], reverse=True)
            primary = sorted_faces[0]
            secondary = sorted_faces[1]
            primary_area = primary["width"] * primary["height"]
            secondary_area = secondary["width"] * secondary["height"]
            if secondary_area > 0.20 * primary_area or secondary["width"] > 0.09:
                status, msg = self._apply_debounce(
                    "too-far",
                    "Multiple people detected! Please ensure only 1 student is in view.",
                )
                return status, msg, {"faces": len(valid_faces)}

        primary_face = (
            max(valid_faces, key=lambda f: f["width"] * f["height"])
            if valid_faces
            else None
        )
        raw_face_w = primary_face["width"] if primary_face else None

        has_pose = pose_data is not None
        ls = pose_data.get("left_shoulder") if has_pose else None
        rs = pose_data.get("right_shoulder") if has_pose else None
        nose = pose_data.get("nose") if has_pose else None

        # 2. No person detected
        if not primary_face and not has_pose:
            self.missed_frames += 1
            if self.missed_frames >= self.stable_frames:
                for k in self.ema:
                    self.ema[k] = None
            status, msg = self._apply_debounce(
                "not-detected",
                "No person detected! Please step into the frame.",
            )
            return status, msg, {}

        self.missed_frames = 0

        # 3. Check shoulder presence & basic frame visibility
        shoulders_visible = bool(
            ls and rs
            and ls.get("visibility", 0.0) >= 0.45
            and rs.get("visibility", 0.0) >= 0.45
        )

        if not shoulders_visible:
            fw_ema = self._update_ema("face_ratio", raw_face_w)
            metrics = {"face_ratio": round(fw_ema, 3) if fw_ema is not None else None}
            if fw_ema is not None and fw_ema < 0.085:
                status, msg = self._apply_debounce(
                    "too-far",
                    "You're too far! Please come closer.",
                )
            elif primary_face and (primary_face["ymin"] + primary_face["height"] * 0.5) > 0.58:
                status, msg = self._apply_debounce(
                    "too-close",
                    "Tilt the camera slightly down so both shoulders show!",
                )
            else:
                status, msg = self._apply_debounce(
                    "too-close",
                    "Step back a bit so both shoulders are visible!",
                )
            return status, msg, metrics

        # 4. Both shoulders detected -> compute normalized framing metrics with EMA smoothing
        raw_sw = abs(ls["x"] - rs["x"])
        raw_center_x = (ls["x"] + rs["x"]) / 2.0
        raw_shoulder_y = (ls["y"] + rs["y"]) / 2.0

        if nose and nose.get("visibility", 0.0) >= 0.35:
            raw_nose_y = nose["y"]
        elif primary_face:
            raw_nose_y = primary_face["ymin"] + primary_face["height"] * 0.55
        else:
            raw_nose_y = raw_shoulder_y - 0.24

        sw = self._update_ema("shoulder_width", raw_sw)
        fw = self._update_ema("face_ratio", raw_face_w)
        center_x = self._update_ema("center_x", raw_center_x)
        nose_y = self._update_ema("nose_y", raw_nose_y)
        shoulder_y = self._update_ema("shoulder_y", raw_shoulder_y)

        min_sh_x = min(ls["x"], rs["x"])
        max_sh_x = max(ls["x"], rs["x"])
        max_sh_y = max(ls["y"], rs["y"])

        metrics = {
            "shoulder_width": round(sw, 3),
            "face_ratio": round(fw, 3) if fw is not None else None,
            "center_x": round(center_x, 3),
            "nose_y": round(nose_y, 3),
            "shoulder_y": round(shoulder_y, 3),
        }

        # Hysteresis bands to eliminate jitter around boundaries
        in_too_close = self.committed_status == "too-close"
        in_too_far = self.committed_status == "too-far"
        in_perfect = self.committed_status == "perfect"

        sw_max = 0.40 if in_too_close else 0.44
        fw_max = 0.21 if in_too_close else 0.24
        nose_min_y = 0.17 if in_too_close else 0.14
        shoulder_max_y = 0.84 if in_too_close else 0.88
        edge_margin = 0.07 if in_too_close else 0.05

        sw_min = 0.18 if in_too_far else 0.16
        fw_min = 0.095 if in_too_far else 0.085

        cx_min = 0.27 if in_perfect else 0.30
        cx_max = 0.73 if in_perfect else 0.70
        nose_max_y = 0.59 if in_perfect else 0.56

        # 5. Distance & Framing Rules
        if sw > sw_max or (fw is not None and fw > fw_max):
            raw_status = "too-close"
            raw_message = "You're too close! Please step back a bit."
        elif min_sh_x < edge_margin or max_sh_x > (1.0 - edge_margin):
            raw_status = "too-close"
            raw_message = "Step back slightly so both shoulders fit inside the frame!"
        elif nose_y < nose_min_y:
            raw_status = "too-close"
            raw_message = "Step back a bit — your head is too close to the top!"
        elif shoulder_y > shoulder_max_y or max_sh_y > 0.93:
            raw_status = "too-close"
            raw_message = "Step back or tilt camera down so your upper body fits!"
        elif sw < sw_min or (fw is not None and fw < fw_min):
            raw_status = "too-far"
            raw_message = "You're too far! Please come closer."
        elif center_x < cx_min or center_x > cx_max:
            raw_status = "too-far"
            raw_message = "Move toward the center of the guide!"
        elif nose_y > nose_max_y:
            raw_status = "too-far"
            raw_message = "Sit up a bit or tilt your camera slightly down!"
        else:
            raw_status = "perfect"
            raw_message = "Perfect distance! You're ready to start."

        status, msg = self._apply_debounce(raw_status, raw_message)
        return status, msg, metrics

    def _analyze_haar_fallback(self, frame):
        if face_cascade is None or face_cascade.empty():
            return "perfect", "Camera active.", {}

        h, w, _ = frame.shape
        enhanced = self._enhance_low_light(frame)
        gray = cv2.cvtColor(enhanced, cv2.COLOR_BGR2GRAY)

        try:
            faces = face_cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=4, minSize=(28, 28)
            )
        except Exception as e:
            print(f"[CameraCheck Warning] detectMultiScale error: {e}")
            return "perfect", "Camera active.", {}

        if len(faces) == 0:
            status, msg = self._apply_debounce(
                "not-detected",
                "No person detected! Please step into the frame.",
            )
            return status, msg, {}

        if len(faces) > 1:
            sorted_faces = sorted(faces, key=lambda f: f[2] * f[3], reverse=True)
            primary_area = sorted_faces[0][2] * sorted_faces[0][3]
            secondary_area = sorted_faces[1][2] * sorted_faces[1][3]
            if secondary_area > 0.20 * primary_area or (sorted_faces[1][2] / float(w)) > 0.09:
                status, msg = self._apply_debounce(
                    "too-far",
                    "Multiple people detected! Please ensure only 1 student is in view.",
                )
                return status, msg, {}

        (fx, fy, fw_px, fh_px) = max(faces, key=lambda f: f[2] * f[3])
        face_ratio = self._update_ema("face_ratio", fw_px / float(w))
        center_x = self._update_ema("center_x", (fx + fw_px / 2.0) / float(w))
        face_top = fy / float(h)
        face_center_y = (fy + fh_px / 2.0) / float(h)

        metrics = {
            "face_ratio": round(face_ratio, 3),
            "center_x": round(center_x, 3),
        }

        if face_ratio > 0.24 or face_top < 0.06:
            raw_status, raw_msg = "too-close", "You're too close! Please step back a bit."
        elif face_ratio < 0.085:
            raw_status, raw_msg = "too-far", "You're too far! Please come closer."
        elif center_x < 0.28 or center_x > 0.72:
            raw_status, raw_msg = "too-far", "Move toward the center of the guide!"
        elif face_center_y > 0.58:
            raw_status, raw_msg = "too-far", "Sit up a bit or tilt your camera slightly down!"
        else:
            raw_status, raw_msg = "perfect", "Perfect distance! You're ready to start."

        status, msg = self._apply_debounce(raw_status, raw_msg)
        return status, msg, metrics

    def analyze(self, frame):
        """Evaluates upper-body framing from a BGR OpenCV frame."""
        if frame is None or frame.size == 0:
            return "not-detected", "No camera feed received!", {}

        if not self._mp_ready or self._pose is None or self._face_det is None:
            return self._analyze_haar_fallback(frame)

        enhanced = self._enhance_low_light(frame)
        rgb = cv2.cvtColor(enhanced, cv2.COLOR_BGR2RGB)
        rgb.flags.writeable = False

        face_boxes = []
        pose_data = None

        try:
            fd_res = self._face_det.process(rgb)
            if fd_res and fd_res.detections:
                for det in fd_res.detections:
                    bb = det.location_data.relative_bounding_box
                    face_boxes.append({
                        "xmin": max(0.0, float(bb.xmin)),
                        "ymin": max(0.0, float(bb.ymin)),
                        "width": max(0.0, float(bb.width)),
                        "height": max(0.0, float(bb.height)),
                    })

            pose_res = self._pose.process(rgb)
            if pose_res and pose_res.pose_landmarks:
                lms = pose_res.pose_landmarks.landmark
                pose_data = {
                    "nose": {
                        "x": float(lms[0].x),
                        "y": float(lms[0].y),
                        "visibility": float(lms[0].visibility),
                    },
                    "left_shoulder": {
                        "x": float(lms[11].x),
                        "y": float(lms[11].y),
                        "visibility": float(lms[11].visibility),
                    },
                    "right_shoulder": {
                        "x": float(lms[12].x),
                        "y": float(lms[12].y),
                        "visibility": float(lms[12].visibility),
                    },
                }
        except Exception as e:
            print(f"[CameraCheck Warning] MediaPipe processing error: {e}")
            return self._analyze_haar_fallback(frame)

        return self.evaluate_measurements(face_boxes, pose_data)


# Backward-compatible module-level singleton helper
_default_analyzer = None


def analyze_camera_frame(frame):
    """Backward-compatible helper returning (status, message)."""
    global _default_analyzer
    if _default_analyzer is None:
        _default_analyzer = CameraFramingAnalyzer()
    status, message, _metrics = _default_analyzer.analyze(frame)
    return status, message
