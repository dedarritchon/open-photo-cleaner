"""Faster pull-and-analyze pipeline."""

from __future__ import annotations

import json
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

from phone_photo_cleaner.adb import AdbError, pull_file, pull_files_tar
from phone_photo_cleaner.duplicates import (
    crop_hash,
    file_sha256,
    framing_signature,
    perceptual_hash_image,
    save_framing_signature,
)
from phone_photo_cleaner.quality import FaceAnalyzer, load_bgr, score_bgr

PREVIEW_MAX_SIDE = 1024
_WORKER_ANALYZER: FaceAnalyzer | None = None


def preview_path_for(preview_dir: Path, local_path: Path) -> Path:
    return preview_dir / f"{local_path.stem}.jpg"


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


def framing_path_for(preview_path: Path) -> Path:
    return preview_path.with_name(preview_path.stem + ".framing.npz")


def local_path_for(cache: Path, index: int, remote: str, size: int) -> Path:
    local = cache / Path(remote).name
    if local.exists() and local.stat().st_size != size:
        return cache / f"{index}_{Path(remote).name}"
    return local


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
        if remote and size is not None and photo.get("quality") and photo.get("phash") and photo.get("sha256"):
            cache[(remote, int(size))] = photo
    return cache


def _init_worker() -> None:
    global _WORKER_ANALYZER
    _WORKER_ANALYZER = FaceAnalyzer()


def analyze_local(job: dict) -> dict:
    local = Path(job["local_path"])
    preview = Path(job["preview_path"])
    if not local.exists() and not preview.exists():
        raise FileNotFoundError(job["remote_path"])
    if local.exists():
        make_preview(local, preview)
        sha256 = file_sha256(local)
    else:
        sha256 = job.get("sha256") or ""
    with Image.open(preview) as image:
        rgb = image.convert("RGB")
        phash = perceptual_hash_image(rgb)
    quality = score_bgr(
        load_bgr(preview),
        path=str(preview),
        blur_threshold=job["blur_threshold"],
        analyzer=_WORKER_ANALYZER,
    )
    chash = crop_hash(preview)
    framing_path = framing_path_for(preview)
    signature = framing_signature(preview)
    if signature is not None:
        save_framing_signature(framing_path, signature)
    if local.exists() and preview.exists() and sha256:
        local.unlink()
    return {
        "remote_path": job["remote_path"],
        "local_path": str(local),
        "preview_path": str(preview),
        "framing_path": str(framing_path),
        "size": job["size"],
        "sha256": sha256,
        "phash": phash,
        "chash": chash,
        "quality": quality.to_dict(),
    }


def analyze_files(
    serial: str,
    files: list[dict],
    cache: Path,
    preview_dir: Path,
    analysis_path: Path,
    blur_threshold: float = 60.0,
    workers: int | None = None,
    pull_workers: int = 3,
    progress_cb=None,
) -> list[dict]:
    cache.mkdir(parents=True, exist_ok=True)
    preview_dir.mkdir(parents=True, exist_ok=True)
    workers = workers or max(1, min(8, (os.cpu_count() or 2) - 1))
    cached_scores = load_score_cache(analysis_path)

    jobs: list[dict] = []
    reused: list[dict] = []
    for index, item in enumerate(files, start=1):
        remote = str(item["path"])
        size = int(item["size"])
        local = local_path_for(cache, index, remote, size)
        preview = preview_path_for(preview_dir, local)
        cached = cached_scores.get((remote, size))
        if cached and (preview.exists() or local.exists()):
            if not preview.exists() and local.exists():
                make_preview(local, preview)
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
                "size": size,
                "blur_threshold": blur_threshold,
                "needs_pull": not local.exists(),
            }
        )

    print(f"Reusing {len(reused)} cached scores, analyzing {len(jobs)} photos with {workers} workers")

    def report(stage: str, done: int, total: int, current: str = "") -> None:
        if progress_cb:
            progress_cb(stage, done, total, current)

    def pull_missing(missing: list[dict]) -> None:
        if not missing:
            return
        destinations = {job["remote_path"]: Path(job["local_path"]) for job in missing}

        def on_pull(done: int, total: int, current: str) -> None:
            report("pulling", done, total, current)

        report("pulling", 0, len(missing))
        try:
            pull_files_tar(
                serial,
                [job["remote_path"] for job in missing],
                destinations,
                progress_cb=on_pull,
            )
            if all(
                Path(job["local_path"]).exists()
                and Path(job["local_path"]).stat().st_size == int(job["size"])
                for job in missing
            ):
                return
        except (AdbError, OSError, KeyError):
            pass
        remaining = [job for job in missing if not Path(job["local_path"]).exists()]
        pulled_now = len(missing) - len(remaining)
        with ThreadPoolExecutor(max_workers=pull_workers) as pull_pool:
            futures = {
                pull_pool.submit(pull_file, serial, job["remote_path"], Path(job["local_path"])): job
                for job in remaining
            }
            for future in as_completed(futures):
                future.result()
                pulled_now += 1
                report("pulling", pulled_now, len(missing), futures[future]["remote_path"])

    analyzed = list(reused)
    pulled = 0
    scored = 0
    total_jobs = len(jobs)
    report("preparing", len(reused), len(files))

    missing = [job for job in jobs if job["needs_pull"]]
    pull_missing(missing)
    pulled = len(missing)
    report("pulling", pulled, max(len(missing), 1), missing[-1]["remote_path"] if missing else "")

    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
    ) as analyze_pool:
        analyze_futures = [analyze_pool.submit(analyze_local, job) for job in jobs]
        for future in as_completed(analyze_futures):
            result = future.result()
            analyzed.append(result)
            scored += 1
            report("scoring", scored, total_jobs, result["remote_path"])
            done = len(reused) + scored
            if done % 25 == 0 or done == len(files):
                print(f"[{done}/{len(files)}] analyzed")

    analyzed.sort(key=lambda item: item["remote_path"])
    return analyzed
