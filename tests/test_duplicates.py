from phone_photo_cleaner.duplicates import group_duplicates, hamming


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
