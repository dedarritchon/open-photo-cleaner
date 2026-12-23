"""iPhone access over USB. No companion app is required."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
import tempfile
from pathlib import Path
from typing import Callable

from phone_photo_cleaner.adb import AdbError

IOS_PREFIX = "ios:"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".dng"}
LIVE_SUFFIXES = (".mov", ".mp4", ".MOV", ".MP4")


def is_ios_serial(serial: str | None) -> bool:
    return bool(serial) and str(serial).startswith(IOS_PREFIX)


def udid_for(serial: str) -> str:
    return serial[len(IOS_PREFIX) :] if is_ios_serial(serial) else serial


def serial_for(udid: str) -> str:
    return udid if is_ios_serial(udid) else f"{IOS_PREFIX}{udid}"


def afc_path(remote_path: str) -> str:
    return remote_path[1:] if remote_path.startswith("/") else remote_path


def public_path(afc_name: str) -> str:
    return afc_name if afc_name.startswith("/") else f"/{afc_name}"


def _run(coro):
    return asyncio.run(coro)


async def _maybe(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _lockdown(serial: str):
    from pymobiledevice3.lockdown import create_using_usbmux

    try:
        return await create_using_usbmux(serial=udid_for(serial), autopair=True)
    except Exception as exc:  # noqa: BLE001
        raise AdbError(
            "iPhone is connected but not trusted. Unlock it and tap Trust on the phone."
        ) from exc


async def _with_afc(serial: str, callback):
    from pymobiledevice3.services.afc import AfcService

    lockdown = await _lockdown(serial)
    async with AfcService(lockdown) as afc:
        return await callback(afc)


def list_devices() -> list[dict[str, str]]:
    try:
        from pymobiledevice3.usbmux import list_devices as mux_devices
    except ImportError:
        return []

    async def load() -> list[dict[str, str]]:
        found = []
        for device in await mux_devices():
            if not device.is_usb:
                continue
            serial = serial_for(device.serial)
            name = "iPhone"
            state = "device"
            try:
                lockdown = await _lockdown(serial)
                name = str(lockdown.display_name or lockdown.all_values.get("DeviceName") or "iPhone")
            except AdbError:
                state = "unauthorized"
            found.append(
                {
                    "serial": serial,
                    "state": state,
                    "model": name,
                    "display_name": name,
                    "platform": "ios",
                }
            )
        return found

    try:
        return _run(load())
    except Exception:
        return []


def list_images(serial: str, remote_dirs: list[str] | None = None) -> list[dict[str, str | int]]:
    wanted = remote_dirs or ["/DCIM"]

    async def load(afc) -> list[dict[str, str | int]]:
        files: list[dict[str, str | int]] = []
        roots = []
        for remote in wanted:
            root = afc_path(remote) or "DCIM"
            if root.startswith("sdcard") or root.startswith("storage"):
                root = "DCIM"
            roots.append(root)
        for root in roots:
            if not await _maybe(afc.exists(root)):
                continue
            async for dirpath, _dirnames, filenames in afc.walk(root):
                for name in filenames:
                    path = f"{dirpath.rstrip('/')}/{name}"
                    suffix = Path(path).suffix.lower()
                    if suffix not in IMAGE_SUFFIXES:
                        continue
                    info = await _maybe(afc.stat(path))
                    size = int(info.get("st_size") or info.get("size") or 0)
                    files.append({"path": public_path(path), "size": size, "source": public_path(root)})
        files.sort(key=lambda item: str(item["path"]))
        return files

    try:
        return _run(_with_afc(serial, load))
    except AdbError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AdbError(f"Could not list photos on the iPhone: {exc}") from exc


def pull_file(serial: str, remote_path: str, local_path: Path) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)

    async def load(afc) -> None:
        await afc.pull(afc_path(remote_path), str(local_path), progress_bar=False)

    try:
        _run(_with_afc(serial, load))
    except AdbError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AdbError(f"Could not copy {remote_path} from the iPhone: {exc}") from exc


def pull_phone_previews(serial: str, remote_paths: list[str], destinations: dict[str, Path], progress_cb=None) -> list[str]:
    """iPhone previews are made on this computer after the original is copied."""
    return list(remote_paths)


def remote_sha256(serial: str, remote_paths: list[str], progress_cb=None) -> dict[str, str]:
    return {}


def _library_rows(db_path: Path) -> list[dict]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "ZASSET" if "ZASSET" in tables else "ZGENERICASSET" if "ZGENERICASSET" in tables else ""
        if not table:
            return []
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        needed = {"ZFILENAME", "ZDIRECTORY"}
        if not needed <= columns:
            return []
        favorite = "ZFAVORITE" if "ZFAVORITE" in columns else "0"
        hidden = "ZHIDDEN" if "ZHIDDEN" in columns else "0"
        trashed = "ZTRASHEDSTATE" if "ZTRASHEDSTATE" in columns else "0"
        rows = []
        for filename, directory, is_favorite, is_hidden, is_trashed in connection.execute(
            f"SELECT ZFILENAME, ZDIRECTORY, {favorite}, {hidden}, {trashed} FROM {table}"
        ):
            if not filename or not directory:
                continue
            rows.append(
                {
                    "path": public_path(f"{str(directory).strip('/')}/{filename}"),
                    "favorite": bool(is_favorite),
                    "hidden": bool(is_hidden),
                    "trashed": bool(is_trashed),
                }
            )
        return rows
    finally:
        connection.close()


def library_index(serial: str) -> dict[str, dict]:
    async def load(afc) -> dict[str, dict]:
        if not await _maybe(afc.exists("PhotoData/Photos.sqlite")):
            raise AdbError("This iPhone did not expose its photo library over USB.")
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "Photos.sqlite"
            await afc.pull("PhotoData/Photos.sqlite", str(dest), progress_bar=False)
            for suffix in ("-wal", "-shm"):
                remote = f"PhotoData/Photos.sqlite{suffix}"
                if await _maybe(afc.exists(remote)):
                    await afc.pull(remote, str(dest) + suffix, progress_bar=False)
            return {row["path"]: row for row in _library_rows(dest)}

    try:
        return _run(_with_afc(serial, load))
    except AdbError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AdbError(f"Could not read the iPhone photo library: {exc}") from exc


def list_favorite_paths(serial: str) -> set[str]:
    return {path for path, row in library_index(serial).items() if row.get("favorite") and not row.get("trashed")}


def trash_files(
    serial: str,
    remote_paths: list[str],
    on_progress: Callable[[int, int, str], None] | None = None,
    permanent: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Remove confirmed photo files over USB. Favorites stay. This does not use Recently Deleted."""
    index = library_index(serial)
    favorites = {path for path, row in index.items() if row.get("favorite")}
    deleted: list[str] = []
    errors: list[dict[str, str]] = []
    total = len(remote_paths)

    def report(done: int, current: str = "") -> None:
        if on_progress:
            on_progress(done, total, current)

    report(0, "Checking photos")

    async def apply(afc) -> None:
        for path in remote_paths:
            if should_stop and should_stop():
                return
            if path in favorites:
                continue
            remote = afc_path(path)
            try:
                if await _maybe(afc.exists(remote)):
                    await _maybe(afc.rm(remote))
                stem = str(Path(remote).with_suffix(""))
                for suffix in LIVE_SUFFIXES:
                    sidecar = stem + suffix
                    if await _maybe(afc.exists(sidecar)):
                        await _maybe(afc.rm(sidecar))
                if await _maybe(afc.exists(remote)):
                    errors.append({"path": path, "error": f"{path} is still on the iPhone"})
                else:
                    deleted.append(path)
            except Exception as exc:  # noqa: BLE001
                errors.append({"path": path, "error": str(exc)})
            report(len(deleted), path)

    try:
        _run(_with_afc(serial, apply))
    except AdbError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AdbError(f"Could not remove photos from the iPhone: {exc}") from exc
    report(len(deleted), "")
    return deleted, errors
