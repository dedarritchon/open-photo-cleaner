"""Blur, face, and eye-open scoring."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from phone_photo_cleaner.pets import PET_MODEL, PetDetector, pet_head_box

# MediaPipe Face Mesh eye landmarks: outer, upper, upper, inner, lower, lower.
LEFT_EYE = (33, 160, 158, 133, 153, 144)
RIGHT_EYE = (362, 385, 387, 263, 373, 380)
EAR_CLOSED = 0.19
ANALYSIS_MAX_SIDE = 1024
SCORE_VERSION = 5
PACKAGE_DIR = Path(__file__).resolve().parent
MODEL_PATH = PACKAGE_DIR / "face_landmarker.task"
CAT_FACE_CASCADE = PACKAGE_DIR / "haarcascade_frontalcatface_extended.xml"
HUMAN_FACE_CASCADE = PACKAGE_DIR / "haarcascade_frontalface_default.xml"
EYE_CASCADE = PACKAGE_DIR / "haarcascade_eye.xml"
HUMAN_FACE_MIN_SIDE = 64
ANIMAL_FACE_MIN_SIDE = 72
ANIMAL_FACE_MIN_AREA = 0.015


class FaceModelError(RuntimeError):
    pass


@dataclass
class FaceScore:
    ear: float
    eyes_open: bool
    sharpness: float
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    kind: str = "human"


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
    score_version: int = SCORE_VERSION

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
    if not MODEL_PATH.exists():
        raise FaceModelError(f"Face model is missing from the install: {MODEL_PATH}")
    if not PET_MODEL.exists():
        raise FaceModelError(f"Pet model is missing from the install: {PET_MODEL}")
    return MODEL_PATH


class FaceAnalyzer:
    """Keep one MediaPipe landmarker alive instead of rebuilding it per photo."""

    def __init__(self) -> None:
        self._landmarker = None
        self._mp = None
        self._cat_faces = _load_cascade(CAT_FACE_CASCADE)
        self._human_faces = _load_cascade(HUMAN_FACE_CASCADE)
        self._eyes = _load_cascade(EYE_CASCADE)
        self._pets = PetDetector() if PET_MODEL.exists() else None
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
            scores.append(
                FaceScore(
                    ear=ear,
                    eyes_open=ear >= EAR_CLOSED,
                    sharpness=sharpness,
                    x=x1,
                    y=y1,
                    w=max(x2 - x1, 0),
                    h=max(y2 - y1, 0),
                    kind="human",
                )
            )
        return scores

    def score_haar(self, image: np.ndarray) -> list[FaceScore]:
        if self._human_faces is None:
            return []
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        faces = self._human_faces.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=(HUMAN_FACE_MIN_SIDE, HUMAN_FACE_MIN_SIDE),
        )
        scores: list[FaceScore] = []
        for x, y, face_w, face_h in faces:
            crop = gray[y : y + face_h, x : x + face_w]
            if crop.size == 0:
                continue
            open_eyes = []
            if self._eyes is not None:
                eye_min = max(10, min(face_w, face_h) // 8)
                eyes = self._eyes.detectMultiScale(
                    crop,
                    scaleFactor=1.1,
                    minNeighbors=3,
                    minSize=(eye_min, eye_min),
                )
                open_eyes = [
                    eye
                    for eye in eyes
                    if (eye[1] + eye[3] / 2.0) <= face_h * 0.72
                ]
            if not open_eyes:
                continue
            sharpness = float(cv2.Laplacian(crop, cv2.CV_64F).var())
            scores.append(
                FaceScore(
                    ear=min(1.0, len(open_eyes) / 2.0),
                    eyes_open=True,
                    sharpness=sharpness,
                    x=int(x),
                    y=int(y),
                    w=int(face_w),
                    h=int(face_h),
                    kind="human",
                )
            )
        return scores

    def score_animals(self, image: np.ndarray) -> list[FaceScore]:
        if self._cat_faces is None or self._eyes is None:
            return []
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        height, width = gray.shape
        faces = self._cat_faces.detectMultiScale(
            gray,
            scaleFactor=1.05,
            minNeighbors=4,
            minSize=(ANIMAL_FACE_MIN_SIDE, ANIMAL_FACE_MIN_SIDE),
        )
        scores: list[FaceScore] = []
        for x, y, face_w, face_h in faces:
            if (face_w * face_h) / max(width * height, 1) < ANIMAL_FACE_MIN_AREA:
                continue
            crop = gray[y : y + face_h, x : x + face_w]
            if crop.size == 0:
                continue
            eye_min = max(12, min(face_w, face_h) // 8)
            eyes = self._eyes.detectMultiScale(
                crop,
                scaleFactor=1.1,
                minNeighbors=3,
                minSize=(eye_min, eye_min),
            )
            open_eyes = [
                eye
                for eye in eyes
                if (eye[1] + eye[3] / 2.0) <= face_h * 0.72
            ]
            if not open_eyes:
                continue
            sharpness = float(cv2.Laplacian(crop, cv2.CV_64F).var())
            scores.append(
                FaceScore(
                    ear=min(1.0, len(open_eyes) / 2.0),
                    eyes_open=True,
                    sharpness=sharpness,
                    x=int(x),
                    y=int(y),
                    w=int(face_w),
                    h=int(face_h),
                    kind="animal",
                )
            )
        return scores

    def score_pets(self, image: np.ndarray) -> list[FaceScore]:
        if self._pets is None:
            return []
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        scores: list[FaceScore] = []
        for x, y, w, h, _score, _kind in self._pets.detect(image):
            hx, hy, hw, hh = pet_head_box(image, (x, y, w, h))
            crop = gray[hy : hy + hh, hx : hx + hw]
            if crop.size == 0:
                continue
            open_eyes = []
            if self._eyes is not None:
                eye_min = max(10, min(hw, hh) // 10)
                eyes = self._eyes.detectMultiScale(
                    crop,
                    scaleFactor=1.1,
                    minNeighbors=3,
                    minSize=(eye_min, eye_min),
                )
                open_eyes = [
                    eye
                    for eye in eyes
                    if (eye[1] + eye[3] / 2.0) <= hh * 0.72
                ]
            sharpness = float(cv2.Laplacian(crop, cv2.CV_64F).var())
            scores.append(
                FaceScore(
                    ear=min(1.0, len(open_eyes) / 2.0) if open_eyes else 1.0,
                    eyes_open=True,
                    sharpness=sharpness,
                    x=int(hx),
                    y=int(hy),
                    w=int(hw),
                    h=int(hh),
                    kind="animal",
                )
            )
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
    detector = analyzer or default_analyzer()
    faces = detector.score(image)
    if not faces:
        faces = detector.score_haar(image)
    if not faces:
        faces = detector.score_animals(image)
    if not faces:
        faces = detector.score_pets(image)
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
        score_version=SCORE_VERSION,
    )


def score_image(path: Path, blur_threshold: float = 60.0) -> QualityScore:
    return score_bgr(load_bgr(path), path=str(path), blur_threshold=blur_threshold)


def _overlaps(tile: tuple[int, int, int, int], face: FaceScore) -> bool:
    tx, ty, tw, th = tile
    return not (tx + tw < face.x or face.x + face.w < tx or ty + th < face.y or face.y + face.h < ty)


def render_score_preview(image: np.ndarray, quality: QualityScore, blur_threshold: float) -> np.ndarray:
    canvas = image.copy()
    overlay = canvas.copy()
    faces = quality.faces
    for tile in soft_tiles(image, blur_threshold):
        if not quality.blurry:
            continue
        if faces and not any(_overlaps(tile, face) for face in faces):
            continue
        x, y, w, h = tile
        cv2.rectangle(overlay, (x, y), (x + w, y + h), (0, 0, 220), -1)
    canvas = cv2.addWeighted(overlay, 0.38, canvas, 0.62, 0)
    for face in faces:
        color = (70, 190, 90) if face.eyes_open else (0, 170, 255)
        cv2.rectangle(canvas, (face.x, face.y), (face.x + face.w, face.y + face.h), color, 2)
    return canvas


def soft_tiles(image: np.ndarray, threshold: float, tile: int = 64) -> list[tuple[int, int, int, int]]:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    tiles: list[tuple[int, int, int, int]] = []
    for y in range(0, height, tile):
        for x in range(0, width, tile):
            crop = gray[y : min(y + tile, height), x : min(x + tile, width)]
            if crop.size == 0:
                continue
            if float(cv2.Laplacian(crop, cv2.CV_64F).var()) < threshold:
                tiles.append((x, y, crop.shape[1], crop.shape[0]))
    return tiles


def keeper_score(quality: QualityScore, size_bytes: int) -> float:
    sharpness = quality.face_sharpness if quality.face_count else quality.sharpness
    size_term = np.log10(max(size_bytes, 1))
    facing = 60.0 if quality.face_count else 0.0
    return (
        sharpness * 0.50
        + quality.eyes_open_ratio * 80.0
        + quality.face_count * 2.0
        + facing
        + size_term * 3.0
    )


def score_reasons(quality: QualityScore | dict, size_bytes: int) -> list[str]:
    """Explain the stored keeper score as short bullet points."""
    if isinstance(quality, QualityScore):
        face_count = quality.face_count
        sharpness = quality.sharpness
        face_sharpness = quality.face_sharpness
        eyes_open_ratio = quality.eyes_open_ratio
        blurry = quality.blurry
        faces = quality.faces
    else:
        face_count = int(quality.get("face_count") or 0)
        sharpness = float(quality.get("sharpness") or 0)
        face_sharpness = float(quality.get("face_sharpness") or 0)
        eyes_open_ratio = float(quality.get("eyes_open_ratio") or 0)
        blurry = bool(quality.get("blurry"))
        faces = quality.get("faces") or []
    used_sharpness = face_sharpness if face_count else sharpness
    size_term = float(np.log10(max(size_bytes, 1)))
    reasons = [f"Score {keeper_score(_quality_score(quality), size_bytes):.2f}"]
    if face_count:
        kinds = []
        for face in faces:
            kind = face.kind if isinstance(face, FaceScore) else str(face.get("kind") or "face")
            if kind not in kinds:
                kinds.append(kind)
        label = ", ".join(kinds) if kinds else "face"
        reasons.append(f"{face_count} {label} face{'s' if face_count != 1 else ''} detected")
        reasons.append(f"Face sharpness {used_sharpness:.1f} adds {used_sharpness * 0.50:.1f}")
        reasons.append(f"Eyes open {eyes_open_ratio:.0%} adds {eyes_open_ratio * 80.0:.1f}")
        reasons.append(f"Face count adds {face_count * 2.0:.1f}")
        reasons.append("Face bonus adds 60.0")
    else:
        reasons.append("No face detected")
        reasons.append(f"Photo sharpness {sharpness:.1f} adds {sharpness * 0.50:.1f}")
        reasons.append("Eyes counted as open because no face was found, adds 80.0")
    reasons.append(f"File size adds {size_term * 3.0:.1f}")
    reasons.append("Marked blurry" if blurry else "Sharp enough")
    return reasons


def _quality_score(quality: QualityScore | dict) -> QualityScore:
    if isinstance(quality, QualityScore):
        return quality
    faces = []
    for face in quality.get("faces") or []:
        if isinstance(face, FaceScore):
            faces.append(face)
        else:
            faces.append(
                FaceScore(
                    ear=float(face.get("ear") or 0),
                    eyes_open=bool(face.get("eyes_open")),
                    sharpness=float(face.get("sharpness") or 0),
                    x=int(face.get("x") or 0),
                    y=int(face.get("y") or 0),
                    w=int(face.get("w") or 0),
                    h=int(face.get("h") or 0),
                    kind=str(face.get("kind") or "human"),
                )
            )
    return QualityScore(
        path=str(quality.get("path") or ""),
        width=int(quality.get("width") or 0),
        height=int(quality.get("height") or 0),
        sharpness=float(quality.get("sharpness") or 0),
        face_count=int(quality.get("face_count") or 0),
        eyes_open_ratio=float(quality.get("eyes_open_ratio") or 0),
        face_sharpness=float(quality.get("face_sharpness") or 0),
        blurry=bool(quality.get("blurry")),
        faces=faces,
        score_version=int(quality.get("score_version") or 0),
    )


def _load_cascade(path: Path) -> cv2.CascadeClassifier | None:
    if not path.exists():
        return None
    cascade = cv2.CascadeClassifier(str(path))
    if cascade.empty():
        return None
    return cascade
