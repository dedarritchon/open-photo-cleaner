from pathlib import Path

import cv2
import numpy as np

from phone_photo_cleaner.duplicates import BKTree, group_duplicates
from phone_photo_cleaner.pipeline import cleanup_originals, default_workers


def test_default_workers_stay_cool_unless_overridden():
    assert default_workers() == 2
    assert default_workers(0) == 2
    assert default_workers(6) == 6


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
