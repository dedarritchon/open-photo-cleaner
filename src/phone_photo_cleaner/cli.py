"""Command-line interface for phone photo cleanup."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import shutil
import time

from phone_photo_cleaner.adb import AdbError
from phone_photo_cleaner.device import (
    list_devices,
    list_favorite_paths,
    list_images,
    mark_favorites,
    phone_paths,
    require_device,
    trash_files,
)
from phone_photo_cleaner.quality import SCORE_VERSION, FaceModelError, ensure_face_model
from phone_photo_cleaner.pipeline import analyze_files, rescore_stale_photos
from phone_photo_cleaner.report import build_incremental_plan, build_plan, write_json, write_markdown
from phone_photo_cleaner.review import serve

DEFAULT_PATHS = [
    "/sdcard/DCIM/Camera",
]
SCAN_FOLDERS = [
    {"id": "camera", "label": "Camera", "path": "/sdcard/DCIM/Camera"},
    {"id": "screenshots", "label": "Screenshots", "path": "/sdcard/DCIM/Screenshots"},
    {"id": "pictures-screenshots", "label": "Pictures screenshots", "path": "/sdcard/Pictures/Screenshots"},
    {"id": "whatsapp", "label": "WhatsApp images", "path": "/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images"},
]


def default_data_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    preferred = base / "open-photo-cleaner"
    legacy = base / "phone-photo-cleaner"
    if preferred.exists() or not legacy.exists():
        return preferred
    return legacy


def resolve_data_dir(value: str | None = None) -> Path:
    if value and value not in {"data", ""}:
        path = Path(value)
        path.mkdir(parents=True, exist_ok=True)
        return path
    local = Path("data")
    user_dir = default_data_dir()
    if (local / "analysis.json").exists() and not (user_dir / "analysis.json").exists():
        return local
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir


def _data_dir(value: str) -> Path:
    return resolve_data_dir(value)


def cmd_devices(_: argparse.Namespace) -> int:
    devices = list_devices()
    if not devices:
        print("No devices found.")
        return 1
    for device in devices:
        model = device.get("display_name") or device.get("model", "?")
        print(f"{device['serial']}\t{device['state']}\t{model}")
    return 0


def cmd_inventory(args: argparse.Namespace) -> int:
    serial = require_device(args.serial)
    files = list_images(serial, args.paths)
    payload = {
        "serial": serial,
        "paths": args.paths,
        "count": len(files),
        "bytes": sum(int(item["size"]) for item in files),
        "files": files,
    }
    out = Path(args.out) if args.out else resolve_data_dir() / "inventory.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, payload)
    print(f"Found {payload['count']} images ({payload['bytes'] / (1024 ** 3):.2f} GB)")
    print(f"Wrote {out}")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    ensure_face_model()
    serial = require_device(args.serial)
    out_dir = _data_dir(args.out_dir)
    inventory_path = Path(args.inventory) if args.inventory else out_dir / "inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    files = inventory["files"]
    if args.limit:
        files = files[: args.limit]
    analysis_path = out_dir / "analysis.json"
    analyzed: list[dict] = []
    plan: dict | None = None
    if analysis_path.exists():
        previous = json.loads(analysis_path.read_text(encoding="utf-8"))
        analyzed = list(previous.get("photos") or [])
        rescored = rescore_stale_photos(analyzed, blur_threshold=args.blur_threshold)
        done = set()
        for item in analyzed:
            version = int((item.get("quality") or {}).get("score_version") or 0)
            preview = Path(item.get("preview_path") or "")
            if version == SCORE_VERSION or not preview.exists():
                done.add(item["remote_path"])
        files = [item for item in files if item["path"] not in done]
        if rescored:
            plan = build_plan(analyzed, max_distance=args.max_distance)
            write_json(analysis_path, {"serial": previous.get("serial"), "photos": analyzed})
            write_json(out_dir / "plan.json", plan)
            print(f"Rescored {rescored} photos with the current face checks")
        elif (out_dir / "plan.json").exists() and analyzed:
            plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
        print(f"Resuming with {len(analyzed)} photos already analyzed, {len(files)} left")
    batch_size = 1000
    for start in range(0, len(files), batch_size):
        batch = files[start : start + batch_size]
        fresh = analyze_files(
            serial,
            batch,
            cache=Path(args.cache) if args.cache else out_dir / "cache",
            preview_dir=Path(args.preview_dir) if args.preview_dir else out_dir / "previews",
            analysis_path=analysis_path,
            checkpoint_cb=lambda fresh, serial=serial, analysis_path=analysis_path: write_json(
                analysis_path,
                {
                    "serial": serial,
                    "photos": sorted(
                        {
                            item["remote_path"]: item
                            for item in (
                                json.loads(analysis_path.read_text(encoding="utf-8")).get("photos", [])
                                if analysis_path.exists()
                                else []
                            )
                            + fresh
                        }.values(),
                        key=lambda item: item["remote_path"],
                    ),
                },
            ),
            blur_threshold=args.blur_threshold,
            workers=args.workers or None,
            pull_workers=args.pull_workers,
            thumbs_dir=out_dir / "thumbs",
        )
        mark_favorites(fresh, list_favorite_paths(serial))
        mark_favorites(analyzed, list_favorite_paths(serial))
        if plan is None:
            analyzed = fresh
            plan = build_plan(analyzed, max_distance=args.max_distance)
        else:
            plan = build_incremental_plan(analyzed, fresh, plan, max_distance=args.max_distance)
            merged = {item["remote_path"]: item for item in analyzed}
            for item in fresh:
                merged[item["remote_path"]] = item
            analyzed = sorted(merged.values(), key=lambda item: item["remote_path"])
        write_json(out_dir / "analysis.json", {"serial": serial, "photos": analyzed})
        write_json(out_dir / "plan.json", plan)
        write_markdown(out_dir / "plan.md", plan)
    if plan is None:
        plan = build_plan([], max_distance=args.max_distance)
    print(
        f"Analyzed {plan['photo_count']} photos, "
        f"{plan['delete_count']} delete candidates, "
        f"{plan['reclaimable_bytes'] / (1024 ** 2):.1f} MB reclaimable"
    )
    print(f"Review {out_dir / 'plan.md'} before deleting anything.")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    serial = require_device(args.serial)
    plan_path = Path(args.plan) if args.plan else resolve_data_dir() / "plan.json"
    args.plan = str(plan_path)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    selected_path = Path(args.plan).resolve().parent / "selected.json"
    selected = None
    if selected_path.exists():
        selected = set(json.loads(selected_path.read_text(encoding="utf-8")).get("selected", []))
    candidates = [
        item
        for item in plan["delete_candidates"]
        if selected is None or item["remote_path"] in selected
    ]
    reclaimable = sum(int(item.get("size") or 0) for item in candidates)
    print(f"{len(candidates)} files marked for deletion ({reclaimable / (1024 ** 2):.1f} MB)")
    for item in candidates:
        print(f"  {item['remote_path']}")
    if not args.apply:
        extra = " --permanent" if args.permanent else ""
        print(f"Dry run only. Re-run with --apply --yes{extra} to {'permanently delete them' if args.permanent else 'move them to the phone Gallery trash'}.")
        return 0
    if not args.yes:
        print("Refusing to delete without --yes")
        return 2
    permanent = bool(args.permanent)
    destination = "permanently delete" if permanent else "move to the phone Gallery trash"
    print(f"Going to {destination} {len(candidates)} files ({reclaimable / (1024 ** 2):.1f} MB)")
    deleted_path = Path(args.plan).resolve().parent / "deleted.json"
    already = set()
    sizes: dict[str, int] = {}
    if deleted_path.exists():
        payload = json.loads(deleted_path.read_text(encoding="utf-8"))
        already = set(payload.get("deleted", []))
        sizes = {str(path): int(size) for path, size in (payload.get("sizes") or {}).items()}
    candidate_sizes = {item["remote_path"]: int(item.get("size") or 0) for item in candidates}
    favorites = list_favorite_paths(serial)
    targets = [
        item["remote_path"]
        for item in candidates
        if item["remote_path"] not in already and not (phone_paths(item["remote_path"]) & favorites)
    ]
    deleted = sorted(already)
    errors: list[dict] = []
    for start in range(0, len(targets), 24):
        chunk = targets[start : start + 24]
        try:
            chunk_deleted, chunk_errors = trash_files(serial, chunk, permanent=permanent)
        except AdbError:
            deleted_path.write_text(
                json.dumps(
                    {
                        "deleted": deleted,
                        "saved_bytes": sum(sizes.get(path, 0) for path in deleted),
                        "sizes": sizes,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            raise
        deleted.extend(chunk_deleted)
        errors.extend(chunk_errors)
        for path in chunk_deleted:
            if candidate_sizes.get(path):
                sizes[path] = candidate_sizes[path]
        unique = sorted(set(deleted))
        deleted_path.write_text(
            json.dumps(
                {
                    "deleted": unique,
                    "saved_bytes": sum(sizes.get(path, 0) for path in unique),
                    "sizes": {path: sizes[path] for path in unique if path in sizes},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        for path in chunk_deleted:
            print(f"{'deleted' if permanent else 'trashed'} {path}")
    for item in errors:
        print(f"failed {item['path']}: {item['error']}")
    verb = "Permanently deleted" if permanent else "Moved"
    suffix = "" if permanent else " to the phone Gallery trash"
    print(f"{verb} {len(deleted) - len(already)} files{suffix}")
    return 1 if errors else 0


def _adb_install_hint() -> str:
    return (
        "adb is not installed. Install Android platform tools, then reconnect the phone.\n"
        "macOS: brew install android-platform-tools\n"
        "Windows: install platform-tools and add adb.exe to PATH\n"
        "Linux: install the android-tools or adb package"
    )


def choose_device(serial: str | None, wait_seconds: int = 60) -> str:
    deadline = time.time() + wait_seconds
    while True:
        devices = list_devices()
        if not devices and not shutil.which("adb"):
            # An iPhone can still appear over USB when adb is not installed.
            pass
        ready = [device for device in devices if device.get("state") == "device"]
        if serial:
            return require_device(serial)
        if len(ready) == 1:
            return ready[0]["serial"]
        if len(ready) > 1:
            if not sys.stdin.isatty():
                raise AdbError("multiple devices connected; pass --serial")
            print("More than one phone is connected:")
            for index, device in enumerate(ready, start=1):
                print(f"  {index}. {device['serial']}  {device.get('display_name') or device.get('model', '?')}")
            choice = input("Select a device number: ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(ready):
                return ready[int(choice) - 1]["serial"]
            raise AdbError("no device selected")
        unauthorized = [device for device in devices if device.get("state") == "unauthorized"]
        if time.time() >= deadline:
            if unauthorized:
                raise AdbError("phone is connected but unauthorized; accept the USB debugging prompt")
            raise AdbError("no authorized phone found. Connect an Android phone with USB debugging, or an iPhone and tap Trust.")
        print("Waiting for a phone. On Android, enable USB debugging. On iPhone, unlock it and tap Trust.")
        time.sleep(2)


def cmd_start(args: argparse.Namespace) -> int:
    serial = choose_device(args.serial)
    ensure_face_model()
    out_dir = _data_dir(args.data_dir)
    if (out_dir / "job.json").exists() or (
        (out_dir / "plan.json").exists() and (out_dir / "analysis.json").exists()
    ):
        print("Existing analysis found. Opening the review page.")
        serve(out_dir, host=args.host, port=args.port, serial=serial, open_browser=not args.no_browser)
        return 0
    inventory_path = out_dir / "inventory.json"
    if inventory_path.exists():
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        files = list(inventory.get("files") or [])
        print(f"Resuming inventory with {len(files)} images")
    else:
        files = list_images(serial, DEFAULT_PATHS)
        write_json(
            inventory_path,
            {
                "serial": serial,
                "paths": DEFAULT_PATHS,
                "count": len(files),
                "bytes": sum(int(item["size"]) for item in files),
                "files": files,
            },
        )
        print(f"Found {len(files)} images")
    batch = files[: args.limit]
    analyzed = analyze_files(
        serial,
        batch,
        cache=out_dir / "cache",
        preview_dir=out_dir / "previews",
        analysis_path=out_dir / "analysis.json",
        thumbs_dir=out_dir / "thumbs",
        checkpoint_cb=lambda fresh: write_json(
            out_dir / "analysis.json",
            {"serial": serial, "photos": fresh},
        ),
    )
    mark_favorites(analyzed, list_favorite_paths(serial))
    plan = build_plan(analyzed)
    write_json(out_dir / "analysis.json", {"serial": serial, "photos": analyzed})
    write_json(out_dir / "plan.json", plan)
    write_markdown(out_dir / "plan.md", plan)
    write_json(out_dir / "current_batch.json", {"paths": [item["path"] for item in batch]})
    print(f"Analyzed {len(analyzed)} photos. Opening the review page.")
    serve(out_dir, host=args.host, port=args.port, serial=serial, open_browser=not args.no_browser)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="opc", description="Clean unwanted phone photos over ADB")
    parser.add_argument("--serial", help="ADB device serial")
    sub = parser.add_subparsers(dest="command", required=True)

    devices = sub.add_parser("devices", help="List ADB devices")
    devices.set_defaults(func=cmd_devices)

    start = sub.add_parser("start", help="Connect a phone, analyze the first batch, and open review")
    start.add_argument("--data-dir", default="")
    start.add_argument("--limit", type=int, default=1000)
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument("--port", type=int, default=8765)
    start.add_argument("--no-browser", action="store_true")
    start.set_defaults(func=cmd_start)

    inventory = sub.add_parser("inventory", help="List images on the phone")
    inventory.add_argument("--paths", nargs="+", default=DEFAULT_PATHS)
    inventory.add_argument("--out", default="")
    inventory.set_defaults(func=cmd_inventory)

    analyze = sub.add_parser("analyze", help="Pull, score, and build a cleanup plan")
    analyze.add_argument("--inventory", default="")
    analyze.add_argument("--cache", default="")
    analyze.add_argument("--preview-dir", default="")
    analyze.add_argument("--out-dir", default="")
    analyze.add_argument("--limit", type=int, default=0, help="Analyze only the first N files")
    analyze.add_argument("--blur-threshold", type=float, default=60.0)
    analyze.add_argument("--max-distance", type=int, default=8)
    analyze.add_argument("--workers", type=int, default=0, help="Analysis worker processes")
    analyze.add_argument("--pull-workers", type=int, default=1, help="Concurrent ADB pulls")
    analyze.set_defaults(func=cmd_analyze)

    delete = sub.add_parser("delete", help="Delete plan candidates; dry-run by default")
    delete.add_argument("--plan", default="")
    delete.add_argument("--apply", action="store_true")
    delete.add_argument("--yes", action="store_true")
    delete.add_argument("--permanent", action="store_true", help="Delete immediately instead of moving photos to Gallery trash")
    delete.set_defaults(func=cmd_delete)

    review = sub.add_parser("review", help="Open the visual review UI")
    review.add_argument("--data-dir", default="")
    review.add_argument("--host", default="127.0.0.1")
    review.add_argument("--port", type=int, default=8765)
    review.add_argument("--no-browser", action="store_true")
    review.set_defaults(func=cmd_review)

    regroup = sub.add_parser("regroup", help="Rebuild the cleanup plan from an existing analysis")
    regroup.add_argument("--analysis", default="")
    regroup.add_argument("--out-dir", default="")
    regroup.add_argument("--max-distance", type=int, default=8)
    regroup.set_defaults(func=cmd_regroup)
    return parser


def cmd_regroup(args: argparse.Namespace) -> int:
    out_dir = _data_dir(args.out_dir)
    analysis_path = Path(args.analysis) if args.analysis else out_dir / "analysis.json"
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    photos = analysis["photos"]
    rescored = rescore_stale_photos(photos)
    if rescored:
        print(f"Rescored {rescored} photos with the current face checks")
    plan = build_plan(photos, max_distance=args.max_distance)
    write_json(analysis_path, analysis)
    write_json(out_dir / "plan.json", plan)
    write_markdown(out_dir / "plan.md", plan)
    print(
        f"Regrouped {plan['photo_count']} photos into {plan['group_count']} groups, "
        f"{plan['delete_count']} delete candidates"
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    serve(
        resolve_data_dir(args.data_dir),
        host=args.host,
        port=args.port,
        serial=args.serial,
        open_browser=not args.no_browser,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (AdbError, FaceModelError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
