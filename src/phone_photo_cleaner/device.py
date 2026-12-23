"""Phone access for Android over ADB and iPhone over USB."""

from __future__ import annotations

from pathlib import Path

from phone_photo_cleaner import adb, ios
from phone_photo_cleaner.adb import AdbError, mark_favorites, phone_paths

IOS_SCAN_FOLDERS = [{"id": "photos", "label": "Photos", "path": "/DCIM"}]
IOS_DEFAULT_PATHS = ["/DCIM"]


def is_ios(serial: str | None) -> bool:
    return ios.is_ios_serial(serial)


def list_devices() -> list[dict[str, str]]:
    devices: list[dict[str, str]] = []
    try:
        for device in adb.list_devices():
            devices.append({**device, "platform": "android"})
    except AdbError:
        pass
    devices.extend(ios.list_devices())
    return devices


def device_snapshot(serial: str | None = None) -> dict:
    devices = list_devices()
    ready = [device for device in devices if device.get("state") == "device"]
    connected = bool(serial) and any(device["serial"] == serial for device in ready)
    if not serial and len(ready) == 1:
        connected = True
        serial = ready[0]["serial"]
    current = next((device for device in devices if device.get("serial") == serial), {})
    return {
        "connected": connected,
        "serial": serial,
        "devices": devices,
        "platform": current.get("platform") or ("ios" if is_ios(serial) else "android" if serial else ""),
        "error": "",
    }


def require_device(serial: str | None = None) -> str:
    devices = [device for device in list_devices() if device.get("state") == "device"]
    if serial:
        match = next((device for device in devices if device["serial"] == serial), None)
        if not match:
            raise AdbError(f"device {serial} is not connected and authorized")
        return serial
    if not devices:
        waiting = [device for device in list_devices() if device.get("state") == "unauthorized"]
        if waiting:
            raise AdbError("phone is connected but not trusted; accept the prompt on the phone")
        raise AdbError("no authorized phone found")
    if len(devices) > 1:
        serials = ", ".join(device["serial"] for device in devices)
        raise AdbError(f"multiple devices connected ({serials}); pass --serial")
    return devices[0]["serial"]


def default_paths(serial: str | None) -> list[str]:
    if is_ios(serial):
        return list(IOS_DEFAULT_PATHS)
    from phone_photo_cleaner.cli import DEFAULT_PATHS

    return list(DEFAULT_PATHS)


def scan_folders(serial: str | None) -> list[dict[str, str]]:
    if is_ios(serial):
        return list(IOS_SCAN_FOLDERS)
    from phone_photo_cleaner.cli import SCAN_FOLDERS

    return list(SCAN_FOLDERS)


def list_images(serial: str, remote_dirs: list[str]) -> list[dict[str, str | int]]:
    if is_ios(serial):
        return ios.list_images(serial, remote_dirs)
    return adb.list_images(serial, remote_dirs)


def list_favorite_paths(serial: str) -> set[str]:
    if is_ios(serial):
        return ios.list_favorite_paths(serial)
    return adb.list_favorite_paths(serial)


def pull_file(serial: str, remote_path: str, local_path: Path) -> None:
    if is_ios(serial):
        ios.pull_file(serial, remote_path, local_path)
        return
    adb.pull_file(serial, remote_path, local_path)


def pull_phone_previews(serial: str, remote_paths: list[str], destinations: dict[str, Path], progress_cb=None) -> list[str]:
    if is_ios(serial):
        return ios.pull_phone_previews(serial, remote_paths, destinations, progress_cb=progress_cb)
    return adb.pull_phone_previews(serial, remote_paths, destinations, progress_cb=progress_cb)


def remote_sha256(serial: str, remote_paths: list[str], progress_cb=None) -> dict[str, str]:
    if is_ios(serial):
        return ios.remote_sha256(serial, remote_paths, progress_cb=progress_cb)
    return adb.remote_sha256(serial, remote_paths, progress_cb=progress_cb)


def trash_files(serial: str, remote_paths: list[str], on_progress=None, permanent: bool = False, should_stop=None):
    if is_ios(serial):
        return ios.trash_files(
            serial,
            remote_paths,
            on_progress=on_progress,
            permanent=permanent,
            should_stop=should_stop,
        )
    return adb.trash_files(
        serial,
        remote_paths,
        on_progress=on_progress,
        permanent=permanent,
        should_stop=should_stop,
    )
