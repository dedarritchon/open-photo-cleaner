"""Faster pull-and-analyze pipeline."""

from __future__ import annotations

import json
import os
import tarfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import cv2
from PIL import Image

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:
    HEIC_SUPPORTED = False

from phone_photo_cleaner.adb import AdbError, pull_files_tar
from phone_photo_cleaner.device import pull_file, pull_phone_previews, remote_sha256
from phone_photo_cleaner.duplicates import (
    center_phash_bgr,
    file_sha256,
    framing_signature_bgr,
    histogram_from_bgr,
    perceptual_hash_image,
    save_framing_signature,
    serialize_histogram,
)
from phone_photo_cleaner.quality import SCORE_VERSION, FaceAnalyzer, load_bgr, score_bgr

PREVIEW_MAX_SIDE = 1024
THUMB_MAX_SIDE = 480
WINDOW_SIZE = 100
DEFAULT_WORKERS = 2
_WORKER_ANALYZER: FaceAnalyzer | None = None


def preview_path_for(preview_dir: Path, local_path: Path) -> Path:
    return preview_dir / f"{local_path.stem}.jpg"


def thumb_path_for(thumbs_dir: Path, preview_path: Path) -> Path:
    return thumbs_dir / f"{preview_path.stem}.jpg"


def make_preview(local_path: Path, preview_path: Path) -> Path:
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    if preview_path.exists() and (
        not local_path.exists() or preview_path.stat().st_mtime >= local_path.stat().st_mtime
    ):
        return preview_path
    with Image.open(local_path) as image:
        image.draft("RGB", (PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE))
        image = image.convert("RGB")
        image.thumbnail((PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE))
        image.save(preview_path, "JPEG", quality=85)
    return preview_path


def make_thumb(preview_path: Path, thumb_path: Path) -> Path:
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    if thumb_path.exists() and thumb_path.stat().st_mtime >= preview_path.stat().st_mtime:
        return thumb_path
    with Image.open(preview_path) as image:
        image = image.convert("RGB")
        image.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE))
        image.save(thumb_path, "JPEG", quality=82)
    return thumb_path


def framing_path_for(preview_path: Path) -> Path:
    return preview_path.with_name(preview_path.stem + ".framing.npz")


def local_path_for(cache: Path, index: int, remote: str, size: int) -> Path:
    local = cache / Path(remote).name
    if local.exists() and local.stat().st_size != size:
        return cache / f"{index}_{Path(remote).name}"
    return local


def rescore_stale_photos(photos: list[dict], blur_threshold: float = 60.0) -> int:
    updated = 0
    for photo in photos:
        quality = photo.get("quality") or {}
        if int(quality.get("score_version") or 0) == SCORE_VERSION:
            continue
        preview = Path(photo.get("preview_path") or "")
        if not preview.exists():
            continue
        rescored = score_bgr(load_bgr(preview), path=str(preview), blur_threshold=blur_threshold)
        photo["quality"] = rescored.to_dict()
        updated += 1
    return updated


def load_score_cache(analysis_path: Path) -> dict[tuple[str, int], dict]:
    if not analysis_path.exists():
        return {}
    try:
        payload = json.loads(analysis_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    cache: dict[tuple[str, int], dict] = {}
    for photo in payload.get("photos", []):
        remote = photo.get("remote_path")
        size = photo.get("size")
        quality = photo.get("quality") or {}
        if (
            remote
            and size is not None
            and quality
            and photo.get("phash")
            and photo.get("sha256")
            and int(quality.get("score_version") or 0) == SCORE_VERSION
        ):
            cache[(remote, int(size))] = photo
    return cache


def limit_native_threads() -> None:
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["NUMEXPR_NUM_THREADS"] = "1"
    os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
    cv2.setNumThreads(1)


def default_workers(requested: int | None = None) -> int:
    if requested and requested > 0:
        return requested
    return DEFAULT_WORKERS


def media_bytes(*directories: Path) -> int:
    total = 0
    for directory in directories:
        if not directory.exists():
            continue
        for path in directory.rglob("*"):
            if path.is_file():
                total += path.stat().st_size
    return total


def cleanup_review_media(
    cache: Path,
    preview_dir: Path,
    thumbs_dir: Path,
    photos: list[dict],
    keep_paths: set[str],
) -> int:
    """Drop local photo files that the current review screen no longer needs."""
    keep_preview: set[Path] = set()
    keep_thumb: set[Path] = set()
    keep_cache: set[Path] = set()
    keep_framing: set[Path] = set()
    for photo in photos:
        remote = str(photo.get("remote_path") or "")
        preview = Path(photo.get("preview_path") or "")
        local = Path(photo.get("local_path") or "")
        framing = Path(photo.get("framing_path") or "")
        if framing.name:
            keep_framing.add(framing)
        elif preview.name:
            keep_framing.add(framing_path_for(preview))
        if remote not in keep_paths:
            continue
        if preview.name:
            keep_preview.add(preview)
            keep_thumb.add(thumbs_dir / f"{preview.stem}.jpg")
        if local.name:
            keep_cache.add(local)
            keep_thumb.add(thumbs_dir / f"{local.stem}.jpg")
    removed = 0

    def sweep(directory: Path, keep: set[Path]) -> None:
        nonlocal removed
        if not directory.exists():
            return
        keep_resolved = {path.resolve() for path in keep if path.name}
        for path in directory.iterdir():
            if not path.is_file():
                continue
            if path.resolve() in keep_resolved:
                continue
            path.unlink()
            removed += 1

    sweep(preview_dir, keep_preview | keep_framing)
    sweep(thumbs_dir, keep_thumb)
    sweep(cache, keep_cache)
    return removed


def cleanup_originals(cache: Path, preview_dir: Path, scored: dict[tuple[str, int], dict] | None = None) -> int:
    """Delete leftover full-size originals once a preview and score already exist."""
    if not cache.exists():
        return 0
    scored_stems = {Path(remote).stem for remote, _size in scored} if scored else set()
    removed = 0
    for local in cache.iterdir():
        if not local.is_file():
            continue
        preview = preview_dir / f"{local.stem}.jpg"
        scored_match = not scored_stems or local.stem in scored_stems
        if not scored_match:
            continue
        if not preview.exists():
            try:
                make_preview(local, preview)
            except (OSError, Image.DecompressionBombError):
                continue
        if preview.exists():
            local.unlink()
            removed += 1
    return removed


def _init_worker() -> None:
    global _WORKER_ANALYZER
    limit_native_threads()
    try:
        os.nice(10)
    except OSError:
        pass
    _WORKER_ANALYZER = FaceAnalyzer()


def analyze_local(job: dict) -> dict:
    local = Path(job["local_path"])
    preview = Path(job["preview_path"])
    thumb = Path(job["thumb_path"]) if job.get("thumb_path") else None
    if not local.exists() and not preview.exists():
        raise FileNotFoundError(job["remote_path"])
    sha256 = job.get("sha256") or ""
    try:
        if local.exists():
            make_preview(local, preview)
            sha256 = file_sha256(local)
        elif preview.exists():
            with Image.open(preview) as image:
                long_side = max(image.size)
            if long_side > PREVIEW_MAX_SIDE:
                source = preview.with_name(preview.stem + ".source.jpg")
                preview.replace(source)
                try:
                    make_preview(source, preview)
                finally:
                    source.unlink(missing_ok=True)
        if not preview.exists():
            raise FileNotFoundError(job["remote_path"])
        bgr = load_bgr(preview)
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        phash = perceptual_hash_image(Image.fromarray(rgb))
        quality = score_bgr(
            bgr,
            path=str(preview),
            blur_threshold=job["blur_threshold"],
            analyzer=_WORKER_ANALYZER,
        )
        framing_path = framing_path_for(preview)
        signature = framing_signature_bgr(bgr)
        save_framing_signature(framing_path, signature)
        hist = serialize_histogram(histogram_from_bgr(bgr))
        center = center_phash_bgr(bgr)
        if thumb is not None:
            make_thumb(preview, thumb)
        return {
            "remote_path": job["remote_path"],
            "local_path": str(local),
            "preview_path": str(preview),
            "framing_path": str(framing_path),
            "size": job["size"],
            "sha256": sha256,
            "phash": phash,
            "hist": hist,
            "center": center,
            "quality": quality.to_dict(),
        }
    finally:
        if local.exists() and preview.exists():
            local.unlink()


def analyze_files(
    serial: str,
    files: list[dict],
    cache: Path,
    preview_dir: Path,
    analysis_path: Path,
    blur_threshold: float = 60.0,
    workers: int | None = None,
    pull_workers: int = 1,
    progress_cb=None,
    thumbs_dir: Path | None = None,
    checkpoint_cb=None,
    scored_cb=None,
    pulled_cb=None,
) -> list[dict]:
    cache.mkdir(parents=True, exist_ok=True)
    preview_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir = thumbs_dir or preview_dir.parent / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    limit_native_threads()
    workers = default_workers(workers)
    cached_scores = load_score_cache(analysis_path)
    cleanup_originals(cache, preview_dir, cached_scores)

    jobs: list[dict] = []
    reused: list[dict] = []
    for index, item in enumerate(files, start=1):
        remote = str(item["path"])
        size = int(item["size"])
        if Path(remote).suffix.lower() in {".heic", ".heif"} and not HEIC_SUPPORTED:
            print(f"Skipping {remote}: HEIC support is not installed")
            continue
        local = local_path_for(cache, index, remote, size)
        preview = preview_path_for(preview_dir, local)
        thumb = thumb_path_for(thumbs_dir, preview)
        cached = cached_scores.get((remote, size))
        if cached and (preview.exists() or local.exists()):
            if not preview.exists() and local.exists():
                make_preview(local, preview)
            if preview.exists():
                make_thumb(preview, thumb)
            if local.exists() and preview.exists():
                local.unlink()
            reused.append(
                {
                    **cached,
                    "local_path": str(local),
                    "preview_path": str(preview),
                    "framing_path": str(framing_path_for(preview)),
                    "size": size,
                }
            )
            continue
        jobs.append(
            {
                "index": index,
                "remote_path": remote,
                "local_path": str(local),
                "preview_path": str(preview),
                "thumb_path": str(thumb),
                "size": size,
                "blur_threshold": blur_threshold,
                "needs_pull": not local.exists() and not preview.exists(),
            }
        )

    print(f"Reusing {len(reused)} cached scores, analyzing {len(jobs)} photos with {workers} workers")

    def report(stage: str, done: int, total: int, current: str = "") -> None:
        if progress_cb:
            progress_cb(stage, done, total, current)

    missing_all = [job for job in jobs if job["needs_pull"]]
    pulled = 0

    def pull_missing(missing: list[dict]) -> None:
        nonlocal pulled
        if not missing:
            return
        already = pulled
        preview_destinations = {job["remote_path"]: Path(job["preview_path"]) for job in missing}
        preview_to_remote = {str(path): remote for remote, path in preview_destinations.items()}

        def on_pull(done: int, total: int, current: str) -> None:
            remote = preview_to_remote.get(current, current)
            report("pulling", already + done, max(len(missing_all), 1), remote)

        failed = list(preview_destinations)
        try:
            failed = pull_phone_previews(
                serial,
                [job["remote_path"] for job in missing],
                preview_destinations,
                progress_cb=on_pull,
            )
        except (AdbError, OSError, KeyError, tarfile.TarError):
            failed = [job["remote_path"] for job in missing]
        def on_hash(done: int, total: int, current: str) -> None:
            report("pulling", len(missing_all), max(len(missing_all), 1), current)

        try:
            hashes = remote_sha256(serial, [job["remote_path"] for job in missing], progress_cb=on_hash)
        except AdbError:
            hashes = {}
        for job in missing:
            digest = hashes.get(job["remote_path"]) or hashes.get(job["remote_path"].replace("/sdcard/", "/storage/emulated/0/"))
            if digest:
                job["sha256"] = digest
        remaining = [
            job
            for job in missing
            if job["remote_path"] in failed or not Path(job["preview_path"]).exists() or not job.get("sha256")
        ]
        for job in remaining:
            if Path(job["preview_path"]).exists() and job.get("sha256"):
                continue
            pull_file(serial, job["remote_path"], Path(job["local_path"]))
            job["sha256"] = job.get("sha256") or ""
        pulled = already + len(missing)
        report("pulling", pulled, max(len(missing_all), 1), missing[-1]["remote_path"])

    analyzed = list(reused)
    scored = 0
    total_jobs = len(jobs)
    report("preparing", len(files), max(len(files), 1))
    if pulled_cb:
        for job in jobs:
            if Path(job["preview_path"]).exists():
                pulled_cb(job["remote_path"])
    if missing_all:
        report("pulling", 0, len(missing_all))
        pull_missing(missing_all)
    else:
        report("pulling", 1, 1)
    if total_jobs:
        report("scoring", 0, total_jobs)
    else:
        report("scoring", 1, 1)

    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
    ) as analyze_pool:
        for start in range(0, len(jobs), WINDOW_SIZE):
            window = jobs[start : start + WINDOW_SIZE]
            analyze_futures = [analyze_pool.submit(analyze_local, job) for job in window]
            for future in as_completed(analyze_futures):
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"Skipping unreadable photo: {exc}")
                    scored += 1
                    continue
                analyzed.append(result)
                scored += 1
                if scored_cb:
                    scored_cb(result)
                report("scoring", scored, total_jobs, result["remote_path"])
                done = len(reused) + scored
                if done % 25 == 0 or done == len(files):
                    print(f"[{done}/{len(files)}] analyzed")
            if checkpoint_cb:
                checkpoint_cb(list(analyzed))

    analyzed.sort(key=lambda item: item["remote_path"])
    cleanup_originals(cache, preview_dir, cached_scores)
    return analyzed
