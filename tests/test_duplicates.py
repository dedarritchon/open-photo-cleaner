from pathlib import Path

import cv2
import numpy as np

from phone_photo_cleaner.duplicates import group_duplicates, hamming
from phone_photo_cleaner.report import build_incremental_plan, build_plan, keeper_quota


def test_duplicate_paths_are_grouped_once():
    items = [
        {"id": "a", "sha256": "aaa", "phash": "ffffffffffffffff", "remote_path": "/sdcard/DCIM/Camera/a.jpg"},
        {"id": "a2", "sha256": "aaa", "phash": "ffffffffffffffff", "remote_path": "/sdcard/DCIM/Camera/a.jpg"},
        {"id": "b", "sha256": "bbb", "phash": "fffffffffffffffe", "remote_path": "/sdcard/DCIM/Camera/b.jpg"},
    ]
    groups = group_duplicates(items, max_distance=8)
    assert len(groups) == 1
    assert sorted(item["remote_path"] for item in groups[0]) == [
        "/sdcard/DCIM/Camera/a.jpg",
        "/sdcard/DCIM/Camera/b.jpg",
    ]


def test_exact_and_near_duplicates_group_together():
    items = [
        {"id": "a", "sha256": "aaa", "phash": "ffffffffffffffff"},
        {"id": "b", "sha256": "aaa", "phash": "ffffffffffffffff"},
        {"id": "c", "sha256": "ccc", "phash": "fffffffffffffffe"},
        {"id": "d", "sha256": "ddd", "phash": "0000000000000000"},
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["a", "b", "c"] in grouped_ids
    assert ["d"] in grouped_ids


def test_hamming_distance():
    assert hamming("ffffffffffffffff", "fffffffffffffffe") == 1
    assert hamming("aaaaaaaaaaaaaaaa", "aaaaaaaaaaaaaaaa") == 0


def test_similar_burst_shots_group_even_when_phash_drifts():
    # Same crop-resistant hash, timestamps a few seconds apart, pHash too far
    # for the strict copy threshold. This is the split-cat-burst case.
    shared = "0000000000000000,1111111111111111"
    items = [
        {
            "id": "cat-a",
            "sha256": "1",
            "phash": "806f7fb4a786d0c8",
            "chash": shared,
            "remote_path": "/sdcard/DCIM/Camera/IMG_20250831_160002.jpg",
        },
        {
            "id": "cat-b",
            "sha256": "2",
            "phash": "857a78956f4835b4",
            "chash": shared,
            "remote_path": "/sdcard/DCIM/Camera/IMG_20250831_160004.jpg",
        },
        {
            "id": "other",
            "sha256": "3",
            "phash": "0000000000000000",
            "chash": "ffffffffffffffff,eeeeeeeeeeeeeeee",
            "remote_path": "/sdcard/DCIM/Camera/IMG_20250831_180000.jpg",
        },
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["cat-a", "cat-b"] in grouped_ids
    assert ["other"] in grouped_ids


def _scene(path: Path, close_up: bool) -> None:
    canvas = np.zeros((320, 240, 3), dtype=np.uint8)
    canvas[:] = (20, 40, 20)
    cv2.rectangle(canvas, (20, 40), (220, 300), (30, 90, 30), -1)
    if close_up:
        cv2.circle(canvas, (120, 110), 70, (40, 180, 220), -1)
        cv2.rectangle(canvas, (70, 170), (170, 300), (200, 200, 200), -1)
    else:
        cv2.circle(canvas, (120, 150), 28, (40, 180, 220), -1)
        cv2.rectangle(canvas, (100, 178), (140, 250), (200, 200, 200), -1)
        cv2.rectangle(canvas, (0, 260), (240, 320), (10, 80, 10), -1)
    cv2.imwrite(str(path), canvas)


def test_close_up_and_wide_shot_stay_in_different_groups(tmp_path: Path):
    wide = tmp_path / "wide.jpg"
    close = tmp_path / "close.jpg"
    _scene(wide, close_up=False)
    _scene(close, close_up=True)
    shared_crop = "0000000000000000,1111111111111111"
    items = [
        {
            "id": "wide",
            "sha256": "wide",
            "phash": "aaaaaaaaaaaaaaaa",
            "chash": shared_crop,
            "local_path": str(wide),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20251231_212533.jpg",
        },
        {
            "id": "close",
            "sha256": "close",
            "phash": "bbbbbbbbbbbbbbbb",
            "chash": shared_crop,
            "local_path": str(close),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20251231_212540.jpg",
        },
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["wide"] in grouped_ids
    assert ["close"] in grouped_ids


def test_burst_groups_when_framing_matches_without_a_crop_hash(tmp_path: Path):
    first = tmp_path / "burst_a.jpg"
    second = tmp_path / "burst_b.jpg"
    _scene(first, close_up=False)
    image = cv2.imread(str(first))
    image[10:18, 10:18] = (0, 0, 255)
    cv2.imwrite(str(second), image)
    items = [
        {
            "id": "burst-a",
            "sha256": "burst-a",
            "phash": "aaaaaaaaaaaaaaaa",
            "local_path": str(first),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20251231_212533.jpg",
        },
        {
            "id": "burst-b",
            "sha256": "burst-b",
            "phash": "bbbbbbbbbbbbbbbb",
            "local_path": str(second),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20251231_212534.jpg",
        },
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["burst-a", "burst-b"] in grouped_ids
    assert all("chash" not in item for item in items)


def test_short_burst_groups_blurry_and_shifted_frames(tmp_path: Path):
    sharp = tmp_path / "sharp.jpg"
    blurry = tmp_path / "blurry.jpg"
    image = np.zeros((320, 240, 3), dtype=np.uint8)
    image[:] = (30, 90, 30)
    cv2.circle(image, (120, 190), 46, (40, 140, 190), -1)
    cv2.rectangle(image, (0, 0), (50, 320), (20, 140, 20), -1)
    cv2.rectangle(image, (190, 0), (240, 320), (20, 140, 20), -1)
    cv2.imwrite(str(sharp), image)
    shifted = image.copy()
    shifted[:, 8:] = image[:, :-8]
    cv2.imwrite(str(blurry), cv2.GaussianBlur(shifted, (21, 21), 0))
    items = [
        {
            "id": "sharp",
            "sha256": "sharp",
            "phash": "aaaaaaaaaaaaaaaa",
            "local_path": str(sharp),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20260227_142407.jpg",
        },
        {
            "id": "blurry",
            "sha256": "blurry",
            "phash": "bbbbbbbbbbbbbbbb",
            "local_path": str(blurry),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20260227_142409.jpg",
        },
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["blurry", "sharp"] in grouped_ids


def test_same_beach_background_does_not_group_different_subjects(tmp_path: Path):
    man = tmp_path / "man.jpg"
    woman = tmp_path / "woman.jpg"
    for path, color in ((man, (40, 40, 180)), (woman, (200, 180, 40))):
        image = np.zeros((320, 240, 3), dtype=np.uint8)
        image[:140] = (220, 160, 40)
        image[140:] = (180, 140, 40)
        cv2.rectangle(image, (80, 120), (160, 280), color, -1)
        cv2.imwrite(str(path), image)
    items = [
        {
            "id": "man",
            "sha256": "man",
            "phash": "aaaaaaaaaaaaaaaa",
            "local_path": str(man),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20260223_130128.jpg",
        },
        {
            "id": "woman",
            "sha256": "woman",
            "phash": "aaaaaaaaaaaaaaab",
            "local_path": str(woman),
            "remote_path": "/sdcard/DCIM/Camera/IMG_20260223_130130.jpg",
        },
    ]
    groups = group_duplicates(items, max_distance=8)
    grouped_ids = [sorted(item["id"] for item in group) for group in groups]
    assert ["man"] in grouped_ids
    assert ["woman"] in grouped_ids


def test_groups_larger_than_20_split_evenly():
    items = [
        {"id": str(index), "sha256": str(index), "phash": "aaaaaaaaaaaaaaaa"}
        for index in range(25)
    ]
    groups = group_duplicates(items, max_distance=8)
    sizes = sorted(len(group) for group in groups)
    assert sizes == [12, 13]
    assert sum(sizes) == 25


def test_keeper_quota_scales_with_group_size():
    assert keeper_quota(1) == 1
    assert keeper_quota(3) == 1
    assert keeper_quota(5) == 2
    assert keeper_quota(10) == 2
    assert keeper_quota(28) == 6
    assert keeper_quota(44) == 9


def test_keeper_quota_uses_the_original_group_size():
    photos = []
    for index in range(6):
        photos.append(
            {
                "remote_path": f"/sdcard/DCIM/Camera/keep_{index}.jpg",
                "local_path": "",
                "size": 1000,
                "sha256": f"sha-{index}",
                "phash": "aaaaaaaaaaaaaaaa",
                "quality": {
                    "path": f"keep_{index}.jpg",
                    "width": 100,
                    "height": 100,
                    "sharpness": 40 + index * 20,
                    "face_count": 0,
                    "eyes_open_ratio": 1.0,
                    "face_sharpness": 0.0,
                    "blurry": False,
                    "faces": [],
                },
            }
        )
    original = build_plan(photos, max_distance=8)
    remaining = photos[:2]
    rebuilt_from_remaining = build_plan(remaining, max_distance=8)
    assert original["groups"][0]["original_size"] == 6
    assert keeper_quota(6) == 2
    assert sum(1 for member in original["groups"][0]["members"] if member["action"] == "keep") == 2
    assert sum(1 for member in rebuilt_from_remaining["groups"][0]["members"] if member["action"] == "keep") == 1


def test_large_group_keeps_more_than_one_photo():
    photos = []
    for index in range(10):
        photos.append(
            {
                "remote_path": f"/sdcard/DCIM/Camera/burst_{index}.jpg",
                "local_path": "",
                "size": 1000 + index,
                "sha256": f"sha-{index}",
                "phash": "aaaaaaaaaaaaaaaa",
                "quality": {
                    "path": f"burst_{index}.jpg",
                    "width": 100,
                    "height": 100,
                    "sharpness": 40 + index * 20,
                    "face_count": 0,
                    "eyes_open_ratio": 1.0,
                    "face_sharpness": 0.0,
                    "blurry": False,
                    "faces": [],
                },
            }
        )
    plan = build_plan(photos, max_distance=8)
    assert plan["group_count"] == 1
    kept = [member for member in plan["groups"][0]["members"] if member["action"] == "keep"]
    assert len(kept) == keeper_quota(10)
    assert plan["delete_count"] == 10 - keeper_quota(10)


def test_close_scores_are_not_marked_for_deletion():
    photos = []
    for index, sharpness in enumerate((120, 118, 80)):
        photos.append(
            {
                "remote_path": f"/sdcard/DCIM/Camera/close_{index}.jpg",
                "local_path": "",
                "size": 1000,
                "sha256": f"sha-{index}",
                "phash": "aaaaaaaaaaaaaaaa",
                "quality": {
                    "path": f"close_{index}.jpg",
                    "width": 100,
                    "height": 100,
                    "sharpness": sharpness,
                    "face_count": 0,
                    "eyes_open_ratio": 1.0,
                    "face_sharpness": 0.0,
                    "blurry": False,
                    "faces": [],
                },
            }
        )
    plan = build_plan(photos, max_distance=8)
    actions = {member["remote_path"]: member["action"] for member in plan["groups"][0]["members"]}
    assert actions["/sdcard/DCIM/Camera/close_0.jpg"] == "keep"
    assert actions["/sdcard/DCIM/Camera/close_1.jpg"] == "delete"
    assert actions["/sdcard/DCIM/Camera/close_2.jpg"] == "delete"
    assert plan["delete_count"] == 2


def test_close_scores_are_deleted_when_photos_are_near_copies():
    photos = []
    for index, (sharpness, phash) in enumerate(((120, "aaaaaaaaaaaaaaaa"), (118, "aaaaaaaaaaaa00ff"))):
        photos.append(
            {
                "remote_path": f"/sdcard/DCIM/Camera/loose_{index}.jpg",
                "local_path": "",
                "size": 1000,
                "sha256": f"loose-{index}",
                "phash": phash,
                "quality": {
                    "path": f"loose_{index}.jpg",
                    "width": 100,
                    "height": 100,
                    "sharpness": sharpness,
                    "face_count": 0,
                    "eyes_open_ratio": 1.0,
                    "face_sharpness": 0.0,
                    "blurry": False,
                    "faces": [],
                },
            }
        )
    plan = build_plan(photos, max_distance=8)
    actions = {member["remote_path"]: member["action"] for member in plan["groups"][0]["members"]}
    assert actions["/sdcard/DCIM/Camera/loose_0.jpg"] == "keep"
    assert actions["/sdcard/DCIM/Camera/loose_1.jpg"] == "delete"
    assert plan["groups"][0]["members"][1]["reasons"] == ["near_copy"]


def _photo(name: str, sha: str, phash: str, sharpness: float = 120) -> dict:
    return {
        "remote_path": f"/sdcard/DCIM/Camera/{name}",
        "local_path": "",
        "size": 1000,
        "sha256": sha,
        "phash": phash,
        "quality": {
            "path": name,
            "width": 100,
            "height": 100,
            "sharpness": sharpness,
            "face_count": 0,
            "eyes_open_ratio": 1.0,
            "face_sharpness": 0.0,
            "blurry": False,
            "faces": [],
        },
    }


def test_next_batch_groups_only_the_cut_and_keeps_older_groups():
    older = _photo("IMG_20251201_120000.jpg", "old", "ffffffffffffffff", 200)
    edge = _photo("IMG_20251224_204429.jpg", "edge", "aaaaaaaaaaaaaaaa", 150)
    previous = [older, edge]
    previous_plan = build_plan(previous, max_distance=8)

    nxt = _photo("IMG_20251224_204430.jpg", "next", "aaaaaaaaaaaaaaaa", 180)
    far = _photo("IMG_20260201_101010.jpg", "far", "0000000000000000", 90)
    plan = build_incremental_plan(previous, [nxt, far], previous_plan, max_distance=8)

    grouped = [sorted(member["remote_path"] for member in group["members"]) for group in plan["groups"]]
    assert sorted([edge["remote_path"], nxt["remote_path"]]) in grouped
    assert [older["remote_path"]] in grouped
    assert [far["remote_path"]] in grouped
    assert plan["photo_count"] == 4


def test_next_batch_still_matches_an_exact_copy_from_an_earlier_batch():
    older = _photo("IMG_20251201_120000.jpg", "same-bytes", "ffffffffffffffff", 200)
    previous_plan = build_plan([older], max_distance=8)
    copy = _photo("IMG_20260201_101010.jpg", "same-bytes", "0000000000000000", 180)
    plan = build_incremental_plan([older], [copy], previous_plan, max_distance=8)
    grouped = [sorted(member["remote_path"] for member in group["members"]) for group in plan["groups"]]
    assert sorted([older["remote_path"], copy["remote_path"]]) in grouped
