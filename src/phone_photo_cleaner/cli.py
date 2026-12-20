"""Command-line interface for phone photo cleanup."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import shutil
import time

from phone_photo_cleaner.adb import (
    AdbError,
    delete_file,
    list_devices,
    list_images,
    require_device,
)
from phone_photo_cleaner.quality import FaceModelError, ensure_face_model
from phone_photo_cleaner.pipeline import analyze_files
from phone_photo_cleaner.report import build_plan, write_json, write_markdown
from phone_photo_cleaner.review import serve

DEFAULT_PATHS = [
    "/sdcard/DCIM/Camera",
    "/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images",
]


def _data_dir(value: str) -> Path:
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cmd_devices(_: argparse.Namespace) -> int:
    devices = list_devices()
    if not devices:
        print("No devices found.")
        return 1
    for device in devices:
        model = device.get("model", "?")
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
    out = Path(args.out)
    write_json(out, payload)
    print(f"Found {payload['count']} images ({payload['bytes'] / (1024 ** 3):.2f} GB)")
    print(f"Wrote {out}")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    ensure_face_model()
    serial = require_device(args.serial)
    inventory = json.loads(Path(args.inventory).read_text(encoding="utf-8"))
    files = inventory["files"]
    if args.limit:
        files = files[: args.limit]
    out_dir = _data_dir(args.out_dir)
    analyzed = analyze_files(
        serial,
        files,
        cache=Path(args.cache),
        preview_dir=Path(args.preview_dir),
        analysis_path=out_dir / "analysis.json",
        blur_threshold=args.blur_threshold,
        workers=args.workers or None,
        pull_workers=args.pull_workers,
    )
    plan = build_plan(analyzed, max_distance=args.max_distance)
    write_json(out_dir / "analysis.json", {"serial": serial, "photos": analyzed})
    write_json(out_dir / "plan.json", plan)
    write_markdown(out_dir / "plan.md", plan)
    print(
        f"Analyzed {plan['photo_count']} photos, "
        f"{plan['delete_count']} delete candidates, "
        f"{plan['reclaimable_bytes'] / (1024 ** 2):.1f} MB reclaimable"
    )
    print(f"Review {out_dir / 'plan.md'} before deleting anything.")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    serial = require_device(args.serial)
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    candidates = plan["delete_candidates"]
    reclaimable = sum(int(item.get("size") or 0) for item in candidates)
    print(f"{len(candidates)} files marked for deletion ({reclaimable / (1024 ** 2):.1f} MB)")
    for item in candidates:
        print(f"  {item['remote_path']}")
    if not args.apply:
        print("Dry run only. Re-run with --apply --yes to move them to the phone trash folder.")
        return 0
    if not args.yes:
        print("Refusing to delete without --yes")
        return 2
    print(f"Moving {len(candidates)} files ({reclaimable / (1024 ** 2):.1f} MB) to /sdcard/PhonePhotoCleanerTrash")
    deleted = 0
    for item in candidates:
        delete_file(serial, item["remote_path"])
        deleted += 1
        print(f"trashed {item['remote_path']}")
    print(f"Moved {deleted} files to the phone trash folder")
    return 0


def _adb_install_hint() -> str:
    return (
        "adb is not installed. Install Android platform tools, then reconnect the phone.\n"
        "macOS: brew install android-platform-tools\n"
        "Windows: install platform-tools and add adb.exe to PATH\n"
        "Linux: install the android-tools or adb package"
    )


def choose_device(serial: str | None, wait_seconds: int = 60) -> str:
    if not shutil.which("adb"):
        raise AdbError(_adb_install_hint())
    deadline = time.time() + wait_seconds
    while True:
        devices = list_devices()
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
                print(f"  {index}. {device['serial']}  {device.get('model', '?')}")
            choice = input("Select a device number: ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(ready):
                return ready[int(choice) - 1]["serial"]
            raise AdbError("no device selected")
        unauthorized = [device for device in devices if device.get("state") == "unauthorized"]
        if time.time() >= deadline:
            if unauthorized:
                raise AdbError("phone is connected but unauthorized; accept the USB debugging prompt")
            raise AdbError("no authorized Android device found")
        print("Waiting for an authorized phone. Enable USB debugging and accept the prompt.")
        time.sleep(2)


def cmd_start(args: argparse.Namespace) -> int:
    serial = choose_device(args.serial)
    ensure_face_model()
    out_dir = _data_dir(args.data_dir)
    if (out_dir / "plan.json").exists() and (out_dir / "analysis.json").exists():
        print("Existing analysis found. Opening the review page.")
        serve(out_dir, host=args.host, port=args.port, serial=serial, open_browser=not args.no_browser)
        return 0
    inventory_path = out_dir / "inventory.json"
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
    )
    plan = build_plan(analyzed)
    write_json(out_dir / "analysis.json", {"serial": serial, "photos": analyzed})
    write_json(out_dir / "plan.json", plan)
    write_markdown(out_dir / "plan.md", plan)
    write_json(out_dir / "current_batch.json", {"paths": [item["path"] for item in batch]})
    print(f"Analyzed {len(analyzed)} photos. Opening the review page.")
    serve(out_dir, host=args.host, port=args.port, serial=serial, open_browser=not args.no_browser)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ppc", description="Clean unwanted phone photos over ADB")
    parser.add_argument("--serial", help="ADB device serial")
    sub = parser.add_subparsers(dest="command", required=True)

    devices = sub.add_parser("devices", help="List ADB devices")
    devices.set_defaults(func=cmd_devices)

    start = sub.add_parser("start", help="Connect a phone, analyze the first batch, and open review")
    start.add_argument("--data-dir", default="data")
    start.add_argument("--limit", type=int, default=1000)
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument("--port", type=int, default=8765)
    start.add_argument("--no-browser", action="store_true")
    start.set_defaults(func=cmd_start)

    inventory = sub.add_parser("inventory", help="List images on the phone")
    inventory.add_argument("--paths", nargs="+", default=DEFAULT_PATHS)
    inventory.add_argument("--out", default="data/inventory.json")
    inventory.set_defaults(func=cmd_inventory)

    analyze = sub.add_parser("analyze", help="Pull, score, and build a cleanup plan")
    analyze.add_argument("--inventory", default="data/inventory.json")
    analyze.add_argument("--cache", default="data/cache")
    analyze.add_argument("--preview-dir", default="data/previews")
    analyze.add_argument("--out-dir", default="data")
    analyze.add_argument("--limit", type=int, default=0, help="Analyze only the first N files")
    analyze.add_argument("--blur-threshold", type=float, default=60.0)
    analyze.add_argument("--max-distance", type=int, default=8)
    analyze.add_argument("--workers", type=int, default=0, help="Analysis worker processes")
    analyze.add_argument("--pull-workers", type=int, default=3, help="Concurrent ADB pulls")
    analyze.set_defaults(func=cmd_analyze)

    delete = sub.add_parser("delete", help="Delete plan candidates; dry-run by default")
    delete.add_argument("--plan", default="data/plan.json")
    delete.add_argument("--apply", action="store_true")
    delete.add_argument("--yes", action="store_true")
    delete.set_defaults(func=cmd_delete)

    review = sub.add_parser("review", help="Open the visual review UI")
    review.add_argument("--data-dir", default="data")
    review.add_argument("--host", default="127.0.0.1")
    review.add_argument("--port", type=int, default=8765)
    review.add_argument("--no-browser", action="store_true")
    review.set_defaults(func=cmd_review)

    regroup = sub.add_parser("regroup", help="Rebuild the cleanup plan from an existing analysis")
    regroup.add_argument("--analysis", default="data/analysis.json")
    regroup.add_argument("--out-dir", default="data")
    regroup.add_argument("--max-distance", type=int, default=8)
    regroup.set_defaults(func=cmd_regroup)
    return parser


def cmd_regroup(args: argparse.Namespace) -> int:
    analysis = json.loads(Path(args.analysis).read_text(encoding="utf-8"))
    photos = analysis["photos"]
    plan = build_plan(photos, max_distance=args.max_distance)
    out_dir = _data_dir(args.out_dir)
    write_json(Path(args.analysis), analysis)
    write_json(out_dir / "plan.json", plan)
    write_markdown(out_dir / "plan.md", plan)
    print(
        f"Regrouped {plan['photo_count']} photos into {plan['group_count']} groups, "
        f"{plan['delete_count']} delete candidates"
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    serve(
        Path(args.data_dir),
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
