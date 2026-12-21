from pathlib import Path

import cv2
import numpy as np

from phone_photo_cleaner.pets import PET_MODEL, PetDetector
from phone_photo_cleaner.quality import FaceScore, QualityScore, ensure_face_model, keeper_score, render_score_preview, score_image, score_reasons
from phone_photo_cleaner.report import build_plan


def _write_image(path: Path, image: np.ndarray) -> None:
    cv2.imwrite(str(path), image)


def test_blurry_image_scores_lower_than_sharp(tmp_path: Path):
    sharp = np.zeros((240, 240, 3), dtype=np.uint8)
    sharp[40:200, 40:200] = 255
    blurry = cv2.GaussianBlur(sharp, (31, 31), 0)
    sharp_path = tmp_path / "sharp.jpg"
    blurry_path = tmp_path / "blurry.jpg"
    _write_image(sharp_path, sharp)
    _write_image(blurry_path, blurry)

    sharp_score = score_image(sharp_path, blur_threshold=60)
    blurry_score = score_image(blurry_path, blur_threshold=60)
    assert sharp_score.sharpness > blurry_score.sharpness
    assert blurry_score.blurry
    assert keeper_score(sharp_score, 1000) > keeper_score(blurry_score, 1000)


def test_plan_keeps_sharper_copy(tmp_path: Path):
    sharp = np.zeros((240, 240, 3), dtype=np.uint8)
    sharp[40:200, 40:200] = 255
    blurry = cv2.GaussianBlur(sharp, (31, 31), 0)
    sharp_path = tmp_path / "sharp.jpg"
    blurry_path = tmp_path / "blurry.jpg"
    _write_image(sharp_path, sharp)
    _write_image(blurry_path, blurry)

    photos = []
    for remote, local, size in (
        ("/sdcard/DCIM/Camera/sharp.jpg", sharp_path, 2000),
        ("/sdcard/DCIM/Camera/blurry.jpg", blurry_path, 1800),
    ):
        quality = score_image(local, blur_threshold=60)
        photos.append(
            {
                "remote_path": remote,
                "local_path": str(local),
                "size": size,
                "sha256": remote,
                "phash": "aaaaaaaaaaaaaaaa",
                "quality": quality.to_dict(),
            }
        )

    plan = build_plan(photos, max_distance=8)
    assert plan["delete_count"] == 1
    assert plan["groups"][0]["keeper"].endswith("sharp.jpg")
    assert plan["delete_candidates"][0]["remote_path"].endswith("blurry.jpg")
    assert plan["groups"][0]["members"][0]["local_path"]
    assert plan["groups"][0]["members"][0]["score_reasons"]
    assert any(reason.startswith("Score ") for reason in plan["groups"][0]["members"][0]["score_reasons"])


def test_favorite_photo_is_kept_even_when_it_scores_lower(tmp_path: Path):
    sharp_path = tmp_path / "sharp.jpg"
    blurry_path = tmp_path / "blurry.jpg"
    sharp = np.zeros((240, 240, 3), dtype=np.uint8)
    sharp[40:200, 40:200] = 255
    blurry = cv2.GaussianBlur(sharp, (31, 31), 0)
    _write_image(sharp_path, sharp)
    _write_image(blurry_path, blurry)
    photos = []
    for remote, local, size, favorite in (
        ("/sdcard/DCIM/Camera/sharp.jpg", sharp_path, 2000, False),
        ("/sdcard/DCIM/Camera/blurry.jpg", blurry_path, 1800, True),
    ):
        quality = score_image(local, blur_threshold=60)
        photos.append(
            {
                "remote_path": remote,
                "local_path": str(local),
                "size": size,
                "sha256": remote,
                "phash": "aaaaaaaaaaaaaaaa",
                "quality": quality.to_dict(),
                "favorite": favorite,
            }
        )

    plan = build_plan(photos, max_distance=8)
    favorite = next(member for member in plan["groups"][0]["members"] if member["favorite"])
    assert favorite["action"] == "keep"
    assert favorite["reasons"] == ["favorite"]
    assert plan["delete_candidates"] == []


def test_always_delete_blurry_marks_a_unique_blurry_photo(tmp_path: Path):
    blurry_path = tmp_path / "blurry.jpg"
    sharp = np.zeros((240, 240, 3), dtype=np.uint8)
    sharp[40:200, 40:200] = 255
    blurry = cv2.GaussianBlur(sharp, (31, 31), 0)
    _write_image(blurry_path, blurry)
    quality = score_image(blurry_path, blur_threshold=60)
    photo = {
        "remote_path": "/sdcard/DCIM/Camera/blurry.jpg",
        "local_path": str(blurry_path),
        "size": 1800,
        "sha256": "blurry",
        "phash": "bbbbbbbbbbbbbbbb",
        "quality": quality.to_dict(),
    }
    kept = build_plan([photo], settings={"always_delete_blurry": False})
    deleted = build_plan([photo], settings={"always_delete_blurry": True})
    assert kept["groups"][0]["members"][0]["action"] == "review"
    assert deleted["groups"][0]["members"][0]["action"] == "delete"


def test_bundled_face_model_is_available_without_a_download():
    model = ensure_face_model()
    assert model.exists()
    assert model.stat().st_size > 1_000_000
    assert PET_MODEL.exists()
    assert 500_000 < PET_MODEL.stat().st_size < 2_000_000


def test_pet_detector_ignores_a_blank_frame():
    detector = PetDetector()
    blank = np.full((240, 320, 3), 180, dtype=np.uint8)
    assert detector.detect(blank) == []


def test_score_reasons_explain_a_detected_face():
    quality = QualityScore(
        path="face.jpg",
        width=800,
        height=1000,
        sharpness=70.0,
        face_count=1,
        eyes_open_ratio=1.0,
        face_sharpness=90.0,
        blurry=False,
        faces=[FaceScore(ear=0.3, eyes_open=True, sharpness=90.0, kind="animal")],
    )
    reasons = score_reasons(quality, 7_000_000)
    assert any("animal face" in reason for reason in reasons)
    assert any(reason.startswith("Face sharpness") for reason in reasons)
    assert any(reason == "Sharp enough" for reason in reasons)


def test_facing_animal_face_beats_a_sharper_profile():
    profile = QualityScore(
        path="profile.jpg",
        width=800,
        height=1000,
        sharpness=180.0,
        face_count=0,
        eyes_open_ratio=1.0,
        face_sharpness=0.0,
        blurry=False,
        faces=[],
    )
    frontal = QualityScore(
        path="frontal.jpg",
        width=800,
        height=1000,
        sharpness=70.0,
        face_count=1,
        eyes_open_ratio=1.0,
        face_sharpness=90.0,
        blurry=False,
        faces=[],
    )
    assert keeper_score(frontal, 7_000_000) > keeper_score(profile, 7_800_000)


def test_live_score_preview_marks_a_soft_face_in_red():
    image = np.zeros((128, 128, 3), dtype=np.uint8)
    image[32:96, 32:96] = 40
    quality = QualityScore(
        path="face.jpg",
        width=128,
        height=128,
        sharpness=8.0,
        face_count=1,
        eyes_open_ratio=1.0,
        face_sharpness=8.0,
        blurry=True,
        faces=[FaceScore(ear=0.3, eyes_open=True, sharpness=8.0, x=32, y=32, w=64, h=64)],
    )
    rendered = render_score_preview(image, quality, blur_threshold=60)
    face_pixel = rendered[48, 48]
    assert int(face_pixel[2]) > int(image[48, 48][2])
    assert rendered[32, 32][1] > 100
