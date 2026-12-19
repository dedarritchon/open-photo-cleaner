"""Command-line interface for phone photo cleanup."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from phone_photo_cleaner.adb import (
    AdbError,
    delete_file,
    list_devices,
    list_images,
    pull_file,
    require_device,
)
from phone_photo_cleaner.duplicates import file_sha256, perceptual_hash
from phone_photo_cleaner.quality import score_image
from phone_photo_cleaner.report import build_plan, write_json, write_markdown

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
    serial = require_device(args.serial)
    inventory = json.loads(Path(args.inventory).read_text(encoding="utf-8"))
    files = inventory["files"]
    if args.limit:
        files = files[: args.limit]
    cache = Path(args.cache)
    analyzed = []
    for index, item in enumerate(files, start=1):
        remote = item["path"]
        local = cache / Path(remote).name
        # Avoid collisions when WhatsApp and Camera share filenames.
        if local.exists() and local.stat().st_size != int(item["size"]):
            local = cache / f"{index}_{Path(remote).name}"
        if not local.exists():
            print(f"[{index}/{len(files)}] pull {remote}")
            pull_file(serial, remote, local)
        else:
            print(f"[{index}/{len(files)}] cached {remote}")
        quality = score_image(local, blur_threshold=args.blur_threshold)
        analyzed.append(
            {
                "remote_path": remote,
                "local_path": str(local),
                "size": int(item["size"]),
                "sha256": file_sha256(local),
                "phash": perceptual_hash(local),
                "quality": quality.to_dict(),
            }
        )
    plan = build_plan(analyzed, max_distance=args.max_distance)
    out_dir = _data_dir(args.out_dir)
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
    print(f"{len(candidates)} files marked for deletion")
    for item in candidates:
        print(f"  {item['remote_path']}")
    if not args.apply:
        print("Dry run only. Re-run with --apply --yes to delete.")
        return 0
    if not args.yes:
        print("Refusing to delete without --yes")
        return 2
    deleted = 0
    for item in candidates:
        delete_file(serial, item["remote_path"])
        deleted += 1
        print(f"deleted {item['remote_path']}")
    print(f"Deleted {deleted} files")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ppc", description="Clean unwanted phone photos over ADB")
    parser.add_argument("--serial", help="ADB device serial")
    sub = parser.add_subparsers(dest="command", required=True)

    devices = sub.add_parser("devices", help="List ADB devices")
    devices.set_defaults(func=cmd_devices)

    inventory = sub.add_parser("inventory", help="List images on the phone")
    inventory.add_argument("--paths", nargs="+", default=DEFAULT_PATHS)
    inventory.add_argument("--out", default="data/inventory.json")
    inventory.set_defaults(func=cmd_inventory)

    analyze = sub.add_parser("analyze", help="Pull, score, and build a cleanup plan")
    analyze.add_argument("--inventory", default="data/inventory.json")
    analyze.add_argument("--cache", default="data/cache")
    analyze.add_argument("--out-dir", default="data")
    analyze.add_argument("--limit", type=int, default=0, help="Analyze only the first N files")
    analyze.add_argument("--blur-threshold", type=float, default=60.0)
    analyze.add_argument("--max-distance", type=int, default=8)
    analyze.set_defaults(func=cmd_analyze)

    delete = sub.add_parser("delete", help="Delete plan candidates; dry-run by default")
    delete.add_argument("--plan", default="data/plan.json")
    delete.add_argument("--apply", action="store_true")
    delete.add_argument("--yes", action="store_true")
    delete.set_defaults(func=cmd_delete)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except AdbError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
