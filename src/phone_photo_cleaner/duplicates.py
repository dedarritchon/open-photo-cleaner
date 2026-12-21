"""Exact and near-duplicate grouping."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import cv2
import imagehash
import numpy as np
from PIL import Image

FILENAME_TS = re.compile(r"(20\d{6})_(\d{6})")
BURST_WINDOW_SECONDS = 180
SHORT_BURST_SECONDS = 8
BURST_HIST_MIN = 0.80
BURST_CENTER_MAX = 32
CROP_HASH_MAX_DISTANCE = 1.5
LAYOUT_SIZE = 48
TIGHT_FRAME_CORR = 0.72
LOOSE_FRAME_CORR = 0.58
ZOOM_FRACS = (0.85, 0.70, 0.55)
HIST_MIN_CORR = 0.80
CENTER_PHASH_MAX = 20
MAX_GROUP_SIZE = 20


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def perceptual_hash_image(image: Image.Image) -> str:
    return str(imagehash.phash(image.convert("RGB")))


def crop_hash_image(image: Image.Image) -> str:
    return str(imagehash.crop_resistant_hash(image.convert("RGB")))


def perceptual_hash(path: Path) -> str:
    with Image.open(path) as image:
        return perceptual_hash_image(image)


def crop_hash(path: Path) -> str:
    with Image.open(path) as image:
        return crop_hash_image(image)


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def crop_distance(a: str, b: str) -> float:
    return float(imagehash.hex_to_multihash(a) - imagehash.hex_to_multihash(b))


def capture_time(item: dict) -> datetime | None:
    name = Path(str(item.get("remote_path") or item.get("local_path") or "")).name
    match = FILENAME_TS.search(name)
    if not match:
        return None
    return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")


def ensure_crop_hash(item: dict) -> str | None:
    if item.get("chash"):
        return item["chash"]
    source = item.get("preview_path") or item.get("local_path")
    if not source:
        return None
    path = Path(source)
    if not path.exists():
        return None
    item["chash"] = crop_hash(path)
    return item["chash"]


def _image_source(item: dict) -> Path | None:
    for key in ("preview_path", "local_path"):
        source = item.get(key)
        if source and Path(source).exists():
            return Path(source)
    return None


def _gray_layout(image: np.ndarray, size: int = LAYOUT_SIZE) -> np.ndarray:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (size, size), interpolation=cv2.INTER_AREA).astype(np.float32)
    flat = small.ravel()
    return (flat - flat.mean()) / (flat.std() + 1e-6)


def _center_crop(image: np.ndarray, frac: float) -> np.ndarray:
    height, width = image.shape[:2]
    crop_h, crop_w = max(1, int(height * frac)), max(1, int(width * frac))
    top, left = (height - crop_h) // 2, (width - crop_w) // 2
    return image[top : top + crop_h, left : left + crop_w]


def framing_signature_bgr(image: np.ndarray) -> dict:
    return {
        "full": _gray_layout(image),
        "crops": {frac: _gray_layout(_center_crop(image, frac)) for frac in ZOOM_FRACS},
    }


def framing_signature(path: Path) -> dict | None:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        return None
    return framing_signature_bgr(image)


def framing_sidecar(preview_path: Path) -> Path:
    return preview_path.with_name(preview_path.stem + ".framing.npz")


def save_framing_signature(path: Path, signature: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"full": signature["full"]}
    for frac, vector in signature["crops"].items():
        payload[f"crop_{int(frac * 100)}"] = vector
    np.savez_compressed(path, **payload)


def load_framing_signature(path: Path) -> dict | None:
    if not path.exists():
        return None
    with np.load(path) as payload:
        return {
            "full": payload["full"],
            "crops": {frac: payload[f"crop_{int(frac * 100)}"] for frac in ZOOM_FRACS},
        }


def histogram_from_bgr(image: np.ndarray) -> np.ndarray:
    hist = cv2.calcHist([image], [0, 1, 2], None, [8, 8, 8], [0, 256, 0, 256, 0, 256])
    cv2.normalize(hist, hist)
    return hist


def serialize_histogram(hist: np.ndarray) -> list[float]:
    return hist.reshape(-1).astype(float).tolist()


def deserialize_histogram(values: list[float]) -> np.ndarray:
    return np.array(values, dtype=np.float32).reshape(8, 8, 8)


def color_histogram(path: Path) -> np.ndarray | None:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        return None
    return histogram_from_bgr(image)


def ensure_histogram(item: dict) -> np.ndarray | None:
    cached = item.get("_hist")
    if cached is not None:
        return cached
    stored = item.get("hist")
    if stored is not None:
        hist = deserialize_histogram(stored)
        item["_hist"] = hist
        return hist
    source = _image_source(item)
    if source is None:
        return None
    hist = color_histogram(source)
    if hist is not None:
        item["_hist"] = hist
    return hist


def center_phash_bgr(image: np.ndarray) -> str | None:
    height, width = image.shape[:2]
    crop = image[int(height * 0.22) : int(height * 0.88), int(width * 0.18) : int(width * 0.82)]
    if crop.size == 0:
        return None
    rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
    return perceptual_hash_image(Image.fromarray(rgb))


def center_phash(path: Path) -> str | None:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        return None
    return center_phash_bgr(image)


def ensure_center_phash(item: dict) -> str | None:
    cached = item.get("_center")
    if cached is not None:
        return cached
    stored = item.get("center")
    if stored:
        item["_center"] = stored
        return stored
    source = _image_source(item)
    if source is None:
        return None
    value = center_phash(source)
    if value is not None:
        item["_center"] = value
    return value


class BKTree:
    """Hamming-distance index so near-duplicate lookup is not all-pairs."""

    def __init__(self) -> None:
        self.root: dict | None = None

    def add(self, phash: str, index: int) -> None:
        if self.root is None:
            self.root = {"phash": phash, "indexes": [index], "children": {}}
            return
        node = self.root
        while True:
            distance = hamming(phash, node["phash"])
            if distance == 0:
                node["indexes"].append(index)
                return
            child = node["children"].get(distance)
            if child is None:
                node["children"][distance] = {"phash": phash, "indexes": [index], "children": {}}
                return
            node = child

    def query(self, phash: str, max_distance: int) -> list[int]:
        if self.root is None:
            return []
        found: list[int] = []
        stack = [self.root]
        while stack:
            node = stack.pop()
            distance = hamming(phash, node["phash"])
            if distance <= max_distance:
                found.extend(node["indexes"])
            low = distance - max_distance
            high = distance + max_distance
            for edge, child in node["children"].items():
                if low <= edge <= high:
                    stack.append(child)
        return found


def same_scene(
    left_sig: dict | None,
    right_sig: dict | None,
    left_hist: np.ndarray | None,
    right_hist: np.ndarray | None,
    left_center: str | None = None,
    right_center: str | None = None,
) -> bool:
    """Keep beach shots of different people apart even when the horizon matches."""
    if left_sig is not None and right_sig is not None and not same_framing(left_sig, right_sig):
        return False
    if left_hist is not None and right_hist is not None:
        if float(cv2.compareHist(left_hist, right_hist, cv2.HISTCMP_CORREL)) < HIST_MIN_CORR:
            return False
    if left_center and right_center and hamming(left_center, right_center) > CENTER_PHASH_MAX:
        return False
    return True


def same_burst_items(left: dict, right: dict) -> bool:
    """Keep a short burst together when blur or moving foreground leaves change the frame."""
    left_time = capture_time(left)
    right_time = capture_time(right)
    if left_time is None or right_time is None:
        return False
    if abs((left_time - right_time).total_seconds()) > SHORT_BURST_SECONDS:
        return False
    left_hist = ensure_histogram(left)
    right_hist = ensure_histogram(right)
    if left_hist is None or right_hist is None:
        return False
    if float(cv2.compareHist(left_hist, right_hist, cv2.HISTCMP_CORREL)) < BURST_HIST_MIN:
        return False
    left_center = ensure_center_phash(left)
    right_center = ensure_center_phash(right)
    if not left_center or not right_center:
        return False
    return hamming(left_center, right_center) <= BURST_CENTER_MAX


def same_scene_items(left: dict, right: dict, check_center: bool = True) -> bool:
    return same_scene(
        ensure_framing(left),
        ensure_framing(right),
        ensure_histogram(left),
        ensure_histogram(right),
        ensure_center_phash(left) if check_center else None,
        ensure_center_phash(right) if check_center else None,
    )


def split_group_by_scene(group: list[dict]) -> list[list[dict]]:
    if len(group) <= 1:
        return [group]
    ordered = sorted(group, key=lambda item: (capture_time(item) or datetime.min, item_key(item)))
    clusters: list[list[dict]] = []
    for item in ordered:
        placed = False
        for cluster in clusters:
            if all(
                same_scene_items(
                    item,
                    other,
                    check_center=hamming(item["phash"], other["phash"]) > 8,
                )
                or same_burst_items(item, other)
                for other in cluster
            ):
                cluster.append(item)
                placed = True
                break
        if not placed:
            clusters.append([item])
    return clusters


def split_large_group(group: list[dict], max_size: int = MAX_GROUP_SIZE) -> list[list[dict]]:
    if len(group) <= max_size:
        return [group]
    ordered = sorted(group, key=lambda item: (capture_time(item) or datetime.min, item_key(item)))
    parts = (len(ordered) + max_size - 1) // max_size
    base, extra = divmod(len(ordered), parts)
    chunks: list[list[dict]] = []
    start = 0
    for index in range(parts):
        size = base + (1 if index < extra else 0)
        chunks.append(ordered[start : start + size])
        start += size
    return chunks


def ensure_framing(item: dict) -> dict | None:
    cached = item.get("_framing")
    if cached is not None:
        return cached
    sidecar = item.get("framing_path")
    if sidecar:
        loaded = load_framing_signature(Path(sidecar))
        if loaded is not None:
            item["_framing"] = loaded
            return loaded
    source = _image_source(item)
    if source is None:
        return None
    signature = framing_signature(source)
    if signature is not None:
        item["_framing"] = signature
        preview = item.get("preview_path")
        if preview:
            save_framing_signature(framing_sidecar(Path(preview)), signature)
            item["framing_path"] = str(framing_sidecar(Path(preview)))
    return signature


def layout_correlation(left: np.ndarray, right: np.ndarray) -> float:
    return float((left * right).mean())


def same_framing(left: dict | None, right: dict | None) -> bool:
    """True when two shots share distance and composition.

    Crop-resistant hashes treat a close-up as a match for the wide shot it
    came from. Full-frame layout, plus a zoom check, keeps those apart while
    still allowing a small reframe of the same burst.
    """
    if left is None or right is None:
        return True
    full = layout_correlation(left["full"], right["full"])
    if full >= TIGHT_FRAME_CORR:
        return True
    if full < LOOSE_FRAME_CORR:
        return False
    best = full
    best_frac = 1.0
    for frac, crop in left["crops"].items():
        score = layout_correlation(crop, right["full"])
        if score > best:
            best, best_frac = score, frac
    for frac, crop in right["crops"].items():
        score = layout_correlation(crop, left["full"])
        if score > best:
            best, best_frac = score, frac
    return not (best_frac <= 0.70 and best - full >= 0.04)


def item_key(item: dict) -> str:
    return str(item.get("remote_path") or item.get("id") or item.get("local_path") or id(item))


def split_group_by_framing(group: list[dict], signatures: dict[str, dict | None]) -> list[list[dict]]:
    if len(group) <= 1:
        return [group]
    ordered = sorted(group, key=lambda item: capture_time(item) or datetime.min)
    clusters: list[list[dict]] = []
    for item in ordered:
        placed = False
        signature = signatures.get(item_key(item))
        for cluster in clusters:
            if all(
                same_framing(signature, signatures.get(item_key(other)))
                or same_burst_items(item, other)
                for other in cluster
            ):
                cluster.append(item)
                placed = True
                break
        if not placed:
            clusters.append([item])
    return clusters


def group_duplicates(
    items: list[dict],
    max_distance: int = 8,
    burst_window_seconds: int = BURST_WINDOW_SECONDS,
    crop_max_distance: float = CROP_HASH_MAX_DISTANCE,
    max_group_size: int = MAX_GROUP_SIZE,
    progress_cb=None,
) -> list[list[dict]]:
    """Group exact copies, near-duplicates, and similar burst shots.

    pHash catches copies even when timestamps differ. Burst shots can drift
    past the pHash cutoff after a small crop, blur, or reframe, so photos
    taken close together are also compared with a crop-resistant hash.
    Crop hashes are computed only for those time-near candidates.
    """
    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    def report(done: int, total: int) -> None:
        if progress_cb:
            progress_cb(done, total)

    unique: list[dict] = []
    seen_paths: set[str] = set()
    for item in items:
        path = str(item.get("remote_path") or item.get("local_path") or item.get("id") or "")
        if path and path in seen_paths:
            continue
        if path:
            seen_paths.add(path)
        unique.append(item)
    items = unique
    parent = list(range(len(items)))

    by_sha: dict[str, list[int]] = defaultdict(list)
    for idx, item in enumerate(items):
        by_sha[item["sha256"]].append(idx)
    for indexes in by_sha.values():
        for other in indexes[1:]:
            union(indexes[0], other)

    times = [capture_time(item) for item in items]
    report(0, max(len(items), 1))

    tree = BKTree()
    for i, item in enumerate(items):
        for j in tree.query(item["phash"], max_distance):
            if find(i) == find(j):
                continue
            if same_scene_items(items[i], items[j], check_center=False):
                union(i, j)
        tree.add(item["phash"], i)
        if i % 100 == 0:
            report(i, len(items))

    timed = sorted(
        (idx for idx, stamp in enumerate(times) if stamp is not None),
        key=lambda idx: times[idx],
    )
    burst_candidates: set[int] = set()
    for left_pos, i in enumerate(timed):
        for j in timed[left_pos + 1 :]:
            if (times[j] - times[i]).total_seconds() > burst_window_seconds:
                break
            if find(i) != find(j):
                burst_candidates.add(i)
                burst_candidates.add(j)

    signatures: dict[str, dict | None] = {}

    def signature_for(idx: int) -> dict | None:
        key = item_key(items[idx])
        if key not in signatures:
            signatures[key] = ensure_framing(items[idx])
        return signatures[key]

    candidates = sorted(burst_candidates)
    for done, idx in enumerate(candidates, start=1):
        signature_for(idx)
        if done % 25 == 0 or done == len(candidates):
            report(done, max(len(candidates), 1))

    for left_pos, i in enumerate(timed):
        for j in timed[left_pos + 1 :]:
            if (times[j] - times[i]).total_seconds() > burst_window_seconds:
                break
            if find(i) == find(j):
                continue
            left_sig = signature_for(i)
            right_sig = signature_for(j)
            if left_sig is not None and right_sig is not None:
                close_copy = hamming(items[i]["phash"], items[j]["phash"]) <= 8
                if same_scene_items(items[i], items[j], check_center=not close_copy) or same_burst_items(items[i], items[j]):
                    union(i, j)
                continue
            left = ensure_crop_hash(items[i])
            right = ensure_crop_hash(items[j])
            if left and right and crop_distance(left, right) <= crop_max_distance:
                union(i, j)

    groups: dict[int, list[dict]] = defaultdict(list)
    for idx, item in enumerate(items):
        groups[find(idx)].append(item)

    split_groups: list[list[dict]] = []
    for group in groups.values():
        if len(group) > 1:
            for item in group:
                key = item_key(item)
                if key not in signatures:
                    signatures[key] = ensure_framing(item)
        for framed in split_group_by_framing(group, signatures):
            for scene in split_group_by_scene(framed):
                split_groups.extend(split_large_group(scene, max_size=max_group_size))
    for item in items:
        item.pop("_framing", None)
        item.pop("_hist", None)
        item.pop("_center", None)
    report(1, 1)
    return split_groups
