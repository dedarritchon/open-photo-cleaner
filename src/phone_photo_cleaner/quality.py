"""Blur, face, and eye-open scoring."""

from __future__ import annotations

import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# MediaPipe Face Mesh eye landmarks: outer, upper, upper, inner, lower, lower.
LEFT_EYE = (33, 160, 158, 133, 153, 144)
RIGHT_EYE = (362, 385, 387, 263, 373, 380)
EAR_CLOSED = 0.19
ANALYSIS_MAX_SIDE = 1024
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_landmarker/"
    "face_landmarker/float16/1/face_landmarker.task"
)
_CACHE_HOME = Path.home() / ".cache"
_PREFERRED_MODEL = _CACHE_HOME / "open-photo-cleaner" / "face_landmarker.task"
_LEGACY_MODEL = _CACHE_HOME / "phone-photo-cleaner" / "face_landmarker.task"
MODEL_PATH = _LEGACY_MODEL if _LEGACY_MODEL.exists() and not _PREFERRED_MODEL.exists() else _PREFERRED_MODEL


class FaceModelError(RuntimeError):
    pass


@dataclass
class FaceScore:
    ear: float
    eyes_open: bool
    sharpness: float


@dataclass
class QualityScore:
    path: str
    width: int
    height: int
    sharpness: float
    face_count: int
    eyes_open_ratio: float
    face_sharpness: float
    blurry: bool
    faces: list[FaceScore]

    def to_dict(self) -> dict:
        return asdict(self)


def load_bgr(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        with Image.open(path) as pil:
            rgb = pil.convert("RGB")
            image = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2BGR)
    return image


def resize_for_analysis(image: np.ndarray, max_side: int = ANALYSIS_MAX_SIDE) -> np.ndarray:
    height, width = image.shape[:2]
    longest = max(height, width)
    if longest <= max_side:
        return image
    scale = max_side / longest
    return cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA)


def laplacian_sharpness(image: np.ndarray) -> float:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _ear(landmarks, indices: tuple[int, ...], width: int, height: int) -> float:
    pts = []
    for idx in indices:
        lm = landmarks[idx]
        pts.append(np.array([lm.x * width, lm.y * height], dtype=np.float64))
    vertical = np.linalg.norm(pts[1] - pts[5]) + np.linalg.norm(pts[2] - pts[4])
    horizontal = np.linalg.norm(pts[0] - pts[3])
    if horizontal == 0:
        return 1.0
    return float(vertical / (2.0 * horizontal))


def ensure_face_model() -> Path:
    if MODEL_PATH.exists():
        return MODEL_PATH
    try:
        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(MODEL_URL, MODEL_PATH)
    except OSError as exc:
        raise FaceModelError(
            "Could not download the face model. Check the network and retry. "
            f"Expected file: {MODEL_PATH}"
        ) from exc
    if not MODEL_PATH.exists():
        raise FaceModelError(f"Face model is missing: {MODEL_PATH}")
    return MODEL_PATH


class FaceAnalyzer:
    """Keep one MediaPipe landmarker alive instead of rebuilding it per photo."""

    def __init__(self) -> None:
        self._landmarker = None
        self._mp = None
        model_path = ensure_face_model()
        try:
            import mediapipe as mp
            from mediapipe.tasks.python import vision
            from mediapipe.tasks.python.core import base_options as base_options_lib
        except ImportError as exc:
            raise FaceModelError("MediaPipe is required for face and eye checks.") from exc
        self._mp = mp
        self._landmarker = self._create_landmarker(vision, base_options_lib, model_path)

    def _create_landmarker(self, vision, base_options_lib, model_path: Path):
        def build(delegate):
            options = vision.FaceLandmarkerOptions(
                base_options=base_options_lib.BaseOptions(
                    model_asset_path=str(model_path),
                    delegate=delegate,
                ),
                num_faces=12,
                min_face_detection_confidence=0.4,
            )
            return vision.FaceLandmarker.create_from_options(options)

        try:
            return build(base_options_lib.BaseOptions.Delegate.GPU)
        except (RuntimeError, ValueError, AttributeError):
            return build(base_options_lib.BaseOptions.Delegate.CPU)

    def close(self) -> None:
        if self._landmarker is not None:
            self._landmarker.close()
            self._landmarker = None

    def score(self, image: np.ndarray) -> list[FaceScore]:
        if self._landmarker is None or self._mp is None:
            return []
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        height, width = image.shape[:2]
        try:
            mp_image = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb)
            result = self._landmarker.detect(mp_image)
        except Exception:
            return []
        if not result.face_landmarks:
            return []
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        scores: list[FaceScore] = []
        for landmarks in result.face_landmarks:
            left = _ear(landmarks, LEFT_EYE, width, height)
            right = _ear(landmarks, RIGHT_EYE, width, height)
            ear = (left + right) / 2.0
            xs = [lm.x * width for lm in landmarks]
            ys = [lm.y * height for lm in landmarks]
            x1, x2 = max(int(min(xs)), 0), min(int(max(xs)), width - 1)
            y1, y2 = max(int(min(ys)), 0), min(int(max(ys)), height - 1)
            crop = gray[y1:y2, x1:x2]
            sharpness = float(cv2.Laplacian(crop, cv2.CV_64F).var()) if crop.size else 0.0
            scores.append(FaceScore(ear=ear, eyes_open=ear >= EAR_CLOSED, sharpness=sharpness))
        return scores


_DEFAULT_ANALYZER: FaceAnalyzer | None = None


def default_analyzer() -> FaceAnalyzer:
    global _DEFAULT_ANALYZER
    if _DEFAULT_ANALYZER is None:
        _DEFAULT_ANALYZER = FaceAnalyzer()
    return _DEFAULT_ANALYZER


def score_bgr(
    image: np.ndarray,
    path: str = "",
    blur_threshold: float = 60.0,
    analyzer: FaceAnalyzer | None = None,
) -> QualityScore:
    image = resize_for_analysis(image)
    height, width = image.shape[:2]
    sharpness = laplacian_sharpness(image)
    faces = (analyzer or default_analyzer()).score(image)
    if faces:
        eyes_open_ratio = sum(1 for face in faces if face.eyes_open) / len(faces)
        face_sharpness = float(np.mean([face.sharpness for face in faces]))
        blurry = face_sharpness < blur_threshold
    else:
        eyes_open_ratio = 1.0
        face_sharpness = 0.0
        blurry = sharpness < blur_threshold
    return QualityScore(
        path=path,
        width=width,
        height=height,
        sharpness=sharpness,
        face_count=len(faces),
        eyes_open_ratio=eyes_open_ratio,
        face_sharpness=face_sharpness,
        blurry=blurry,
        faces=faces,
    )


def score_image(path: Path, blur_threshold: float = 60.0) -> QualityScore:
    return score_bgr(load_bgr(path), path=str(path), blur_threshold=blur_threshold)


def keeper_score(quality: QualityScore, size_bytes: int) -> float:
    sharpness = quality.face_sharpness if quality.face_count else quality.sharpness
    size_term = np.log10(max(size_bytes, 1))
    return (
        sharpness * 0.50
        + quality.eyes_open_ratio * 80.0
        + quality.face_count * 2.0
        + size_term * 3.0
    )
