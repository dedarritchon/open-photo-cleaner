from pathlib import Path

import cv2
import numpy as np

from phone_photo_cleaner.quality import keeper_score, score_image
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
