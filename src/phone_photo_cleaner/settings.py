"""Review and grouping settings stored next to the local analysis data."""

from __future__ import annotations

import json
from pathlib import Path

DEFAULTS = {
    "batch_size": 1000,
    "max_distance": 8,
    "max_group_size": 20,
    "always_delete_blurry": False,
    "blur_threshold": 60.0,
    "burst_window_seconds": 180,
    "score_gap_min": 5.0,
    "score_gap_ratio": 0.05,
    "delete_permanently": False,
}


def _clamp_int(value, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _clamp_float(value, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def normalize_settings(payload: dict | None) -> dict:
    raw = payload or {}
    return {
        "batch_size": _clamp_int(raw.get("batch_size"), 1000, 50, 5000),
        "max_distance": _clamp_int(raw.get("max_distance"), 8, 1, 24),
        "max_group_size": _clamp_int(raw.get("max_group_size"), 20, 2, 80),
        "always_delete_blurry": bool(raw.get("always_delete_blurry", False)),
        "blur_threshold": _clamp_float(raw.get("blur_threshold"), 60.0, 10.0, 200.0),
        "burst_window_seconds": _clamp_int(raw.get("burst_window_seconds"), 180, 2, 900),
        "score_gap_min": _clamp_float(raw.get("score_gap_min"), 5.0, 0.0, 50.0),
        "score_gap_ratio": _clamp_float(raw.get("score_gap_ratio"), 0.05, 0.0, 0.5),
        "delete_permanently": bool(raw.get("delete_permanently", False)),
    }


def load_settings(path: Path) -> dict:
    if not path.exists():
        return dict(DEFAULTS)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return dict(DEFAULTS)
    return normalize_settings(payload)


def save_settings(path: Path, payload: dict) -> dict:
    settings = normalize_settings(payload)
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return settings


def apply_blur_threshold(photos: list[dict], threshold: float) -> None:
    for photo in photos:
        quality = photo.get("quality") or {}
        if quality.get("face_count"):
            quality["blurry"] = float(quality.get("face_sharpness") or 0) < threshold
        else:
            quality["blurry"] = float(quality.get("sharpness") or 0) < threshold
