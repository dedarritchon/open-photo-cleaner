"""Exact and near-duplicate grouping."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import imagehash
from PIL import Image


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def perceptual_hash(path: Path) -> str:
    with Image.open(path) as image:
        return str(imagehash.phash(image.convert("RGB")))


def hamming(a: str, b: str) -> int:
    return imagehash.hex_to_hash(a) - imagehash.hex_to_hash(b)


def group_duplicates(
    items: list[dict],
    max_distance: int = 8,
) -> list[list[dict]]:
    """Group items that share a SHA-256 or a close perceptual hash.

    Each item needs `sha256` and `phash`.
    """
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    by_sha: dict[str, list[int]] = defaultdict(list)
    for idx, item in enumerate(items):
        by_sha[item["sha256"]].append(idx)
    for indexes in by_sha.values():
        for other in indexes[1:]:
            union(indexes[0], other)

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if find(i) == find(j):
                continue
            if hamming(items[i]["phash"], items[j]["phash"]) <= max_distance:
                union(i, j)

    groups: dict[int, list[dict]] = defaultdict(list)
    for idx, item in enumerate(items):
        groups[find(idx)].append(item)
    return list(groups.values())
