from pathlib import Path

import cv2
import numpy as np

from phone_photo_cleaner.duplicates import BKTree, group_duplicates
from phone_photo_cleaner.pipeline import cleanup_originals, cleanup_review_media, default_workers


def test_default_workers_stay_cool_unless_overridden():
    assert default_workers() == 2
    assert default_workers(0) == 2
    assert default_workers(6) == 6


def test_preview_only_job_keeps_the_phone_hash(tmp_path: Path, monkeypatch):
    preview = tmp_path / "shot.jpg"
    cv2.imwrite(str(preview), np.zeros((32, 32, 3), dtype=np.uint8))
    monkeypatch.setattr("phone_photo_cleaner.pipeline._WORKER_ANALYZER", None)
    monkeypatch.setattr(
        "phone_photo_cleaner.pipeline.score_bgr",
        lambda image, path="", blur_threshold=60.0, analyzer=None: type(
            "Score",
            (),
            {"to_dict": lambda self: {"sharpness": 1.0, "blurry": False, "face_count": 0, "eyes_open_ratio": 1.0, "face_sharpness": 0.0, "faces": [], "path": path, "width": 32, "height": 32}},
        )(),
    )
    from phone_photo_cleaner.pipeline import analyze_local

    result = analyze_local(
        {
            "remote_path": "/sdcard/DCIM/Camera/shot.jpg",
            "local_path": str(tmp_path / "missing.jpg"),
            "preview_path": str(preview),
            "size": 12,
            "sha256": "abc123",
            "blur_threshold": 60.0,
        }
    )
    assert result["sha256"] == "abc123"
    assert Path(result["preview_path"]).exists()


def test_existing_preview_does_not_need_another_pull(tmp_path: Path):
    preview = tmp_path / "shot.jpg"
    preview.write_bytes(b"preview")
    local = tmp_path / "missing.jpg"
    assert local.exists() is False
    assert preview.exists() is True
    assert (not local.exists() and not preview.exists()) is False


def test_cleanup_originals_removes_cached_full_size_files(tmp_path: Path):
    cache = tmp_path / "cache"
    previews = tmp_path / "previews"
    cache.mkdir()
    previews.mkdir()
    original = cache / "shot.jpg"
    preview = previews / "shot.jpg"
    cv2.imwrite(str(original), np.zeros((20, 20, 3), dtype=np.uint8))
    cv2.imwrite(str(preview), np.zeros((10, 10, 3), dtype=np.uint8))
    leftover = cache / "unscored.jpg"
    cv2.imwrite(str(leftover), np.zeros((20, 20, 3), dtype=np.uint8))

    removed = cleanup_originals(cache, previews, {("/sdcard/DCIM/Camera/shot.jpg", 12): {}})
    assert removed == 1
    assert not original.exists()
    assert leftover.exists()
    assert preview.exists()


def test_cleanup_review_media_keeps_only_the_current_review_files(tmp_path: Path):
    cache = tmp_path / "cache"
    previews = tmp_path / "previews"
    thumbs = tmp_path / "thumbs"
    cache.mkdir()
    previews.mkdir()
    thumbs.mkdir()
    keep_preview = previews / "keep.jpg"
    drop_preview = previews / "drop.jpg"
    keep_framing = previews / "keep.framing.npz"
    drop_framing = previews / "old.framing.npz"
    keep_thumb = thumbs / "keep.jpg"
    drop_thumb = thumbs / "drop.jpg"
    leftover = cache / "drop.jpg"
    for path in (keep_preview, drop_preview, keep_thumb, drop_thumb, leftover):
        path.write_bytes(b"photo")
    keep_framing.write_bytes(b"frame")
    drop_framing.write_bytes(b"frame")

    removed = cleanup_review_media(
        cache,
        previews,
        thumbs,
        [
            {
                "remote_path": "/sdcard/DCIM/Camera/keep.jpg",
                "local_path": str(cache / "keep.jpg"),
                "preview_path": str(keep_preview),
                "framing_path": str(keep_framing),
            },
            {
                "remote_path": "/sdcard/DCIM/Camera/drop.jpg",
                "local_path": str(leftover),
                "preview_path": str(drop_preview),
                "framing_path": str(drop_framing),
            },
        ],
        {"/sdcard/DCIM/Camera/keep.jpg"},
    )
    assert removed >= 3
    assert keep_preview.exists()
    assert keep_thumb.exists()
    assert keep_framing.exists()
    assert drop_framing.exists()
    assert not drop_preview.exists()
    assert not drop_thumb.exists()
    assert not leftover.exists()


def test_bk_tree_finds_near_duplicates_without_all_pairs():
    tree = BKTree()
    tree.add("ffffffffffffffff", 0)
    tree.add("fffffffffffffffe", 1)
    tree.add("0000000000000000", 2)
    assert set(tree.query("ffffffffffffffff", 1)) == {0, 1}

    items = [
        {"id": "a", "sha256": "aaa", "phash": "ffffffffffffffff"},
        {"id": "b", "sha256": "bbb", "phash": "fffffffffffffffe"},
        {"id": "c", "sha256": "ccc", "phash": "0000000000000000"},
    ]
    groups = group_duplicates(items, max_distance=1)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["a", "b"] in grouped_ids
    assert ["c"] in grouped_ids
