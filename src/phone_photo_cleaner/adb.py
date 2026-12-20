"""Thin ADB helpers. All device I/O goes through this module."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tarfile
from collections import defaultdict
from pathlib import Path


class AdbError(RuntimeError):
    pass


def adb_bin() -> str:
    path = shutil.which("adb")
    if not path:
        raise AdbError("adb is not installed or not on PATH")
    return path


def run_adb(args: list[str], serial: str | None = None, timeout: int = 120) -> str:
    cmd = [adb_bin()]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    try:
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"adb timed out: {' '.join(cmd)}") from exc
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        raise AdbError(err or f"adb failed: {' '.join(cmd)}")
    return result.stdout


_DISPLAY_NAMES: dict[str, str] = {}


def _prop(serial: str, name: str) -> str:
    try:
        return run_adb(["shell", "getprop", name], serial=serial, timeout=8).strip()
    except AdbError:
        return ""


def device_display_name(serial: str, fallback: str = "") -> str:
    cached = _DISPLAY_NAMES.get(serial)
    if cached:
        return cached
    market = _prop(serial, "ro.product.marketname") or _prop(serial, "ro.product.vendor.marketname")
    brand = _prop(serial, "ro.product.brand") or _prop(serial, "ro.product.manufacturer")
    model = _prop(serial, "ro.product.model") or fallback
    if market:
        name = market if not brand or market.lower().startswith(brand.lower()) else f"{brand} {market}"
    elif brand and model:
        name = f"{brand} {model}"
    else:
        name = model or fallback or serial
    _DISPLAY_NAMES[serial] = name
    return name


def list_devices() -> list[dict[str, str]]:
    output = run_adb(["devices", "-l"])
    devices: list[dict[str, str]] = []
    for line in output.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        serial, state = parts[0], parts[1]
        info = {"serial": serial, "state": state}
        for part in parts[2:]:
            if ":" in part:
                key, value = part.split(":", 1)
                info[key] = value
        if state == "device":
            info["display_name"] = device_display_name(serial, info.get("model", ""))
        else:
            info["display_name"] = info.get("model") or serial
        devices.append(info)
    return devices


def device_snapshot(serial: str | None = None) -> dict:
    try:
        devices = list_devices()
    except AdbError as exc:
        return {
            "connected": False,
            "serial": serial,
            "devices": [],
            "error": str(exc),
        }
    ready = [device for device in devices if device.get("state") == "device"]
    connected = bool(serial) and any(device["serial"] == serial for device in ready)
    if not serial and len(ready) == 1:
        connected = True
        serial = ready[0]["serial"]
    return {
        "connected": connected,
        "serial": serial,
        "devices": devices,
        "error": "",
    }


def require_device(serial: str | None = None) -> str:
    devices = [d for d in list_devices() if d["state"] == "device"]
    if serial:
        match = next((d for d in devices if d["serial"] == serial), None)
        if not match:
            raise AdbError(f"device {serial} is not connected and authorized")
        return serial
    if not devices:
        unauthorized = [d for d in list_devices() if d["state"] == "unauthorized"]
        if unauthorized:
            raise AdbError("phone is connected but unauthorized; accept the USB debugging prompt")
        raise AdbError("no authorized Android device found")
    if len(devices) > 1:
        serials = ", ".join(d["serial"] for d in devices)
        raise AdbError(f"multiple devices connected ({serials}); pass --serial")
    return devices[0]["serial"]


def list_images(serial: str, remote_dirs: list[str]) -> list[dict[str, str | int]]:
    files: list[dict[str, str | int]] = []
    for remote_dir in remote_dirs:
        # toybox find is available on modern Android; fall back to a simple ls if needed.
        cmd = (
            f"find '{remote_dir}' -type f "
            r"\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' "
            r"-o -iname '*.webp' -o -iname '*.heic' -o -iname '*.heif' \) "
            r"-exec stat -c '%s %n' {} +"
        )
        try:
            output = run_adb(["shell", cmd], serial=serial, timeout=300)
        except AdbError:
            continue
        for line in output.splitlines():
            line = line.strip()
            if not line or " " not in line:
                continue
            size_str, path = line.split(" ", 1)
            try:
                size = int(size_str)
            except ValueError:
                continue
            files.append({"path": path, "size": size, "source": remote_dir})
    files.sort(key=lambda item: str(item["path"]))
    return files


def run_adb_bytes(args: list[str], serial: str | None = None, timeout: int = 300) -> bytes:
    cmd = [adb_bin()]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    try:
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"adb timed out: {' '.join(cmd)}") from exc
    if result.returncode != 0:
        err = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        raise AdbError(err or f"adb failed: {' '.join(cmd)}")
    return result.stdout


def pull_file(serial: str, remote_path: str, local_path: Path) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    run_adb(["pull", remote_path, str(local_path)], serial=serial, timeout=180)


def pull_files_tar(
    serial: str,
    remotes: list[str],
    destinations: dict[str, Path],
    chunk_size: int = 100,
    progress_cb=None,
) -> None:
    """Pull many files in a few tar streams instead of one adb process per photo."""
    by_parent: dict[str, list[str]] = defaultdict(list)
    for remote in remotes:
        parent, _, _name = remote.rpartition("/")
        by_parent[parent].append(remote)

    done = 0
    total = len(remotes)
    for parent, paths in by_parent.items():
        for start in range(0, len(paths), chunk_size):
            chunk = paths[start : start + chunk_size]
            names = [path.rpartition("/")[2] for path in chunk]
            quoted = " ".join(shlex.quote(name) for name in names)
            remote_cmd = f"cd {shlex.quote(parent)} && tar -cf - {quoted}"
            cmd = [adb_bin()]
            if serial:
                cmd.extend(["-s", serial])
            cmd.extend(["exec-out", remote_cmd])
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                if proc.stdout is None:
                    raise AdbError("adb tar stream produced no output")
                name_to_remote = dict(zip(names, chunk))
                seen: set[str] = set()
                with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                    for member in archive:
                        name = Path(member.name).name
                        remote = name_to_remote.get(name)
                        if remote is None:
                            continue
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise AdbError(f"tar stream missing {remote}")
                        dest = destinations[remote]
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with dest.open("wb") as handle:
                            shutil.copyfileobj(extracted, handle, length=1024 * 1024)
                        seen.add(remote)
                        done += 1
                        if progress_cb:
                            progress_cb(done, total, remote)
                missing = [remote for remote in chunk if remote not in seen]
                stderr = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace").strip()
                code = proc.wait(timeout=600)
                if missing:
                    raise AdbError(f"tar stream missing {missing[0]}")
                if code != 0:
                    raise AdbError(stderr or "adb tar stream failed")
            except Exception:
                proc.kill()
                proc.wait(timeout=10)
                raise
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


def remote_exists(serial: str, remote_path: str) -> bool:
    quoted = shlex.quote(remote_path)
    output = run_adb(
        ["shell", f"if [ -f {quoted} ]; then echo yes; else echo no; fi"],
        serial=serial,
        timeout=30,
    )
    return output.strip() == "yes"


def storage_path(remote_path: str) -> str:
    if remote_path.startswith("/sdcard/"):
        return "/storage/emulated/0/" + remote_path[len("/sdcard/") :]
    return remote_path


def phone_paths(remote_path: str) -> set[str]:
    paths = {remote_path, storage_path(remote_path)}
    if remote_path.startswith("/storage/emulated/0/"):
        paths.add("/sdcard/" + remote_path[len("/storage/emulated/0/") :])
    return paths


def mark_favorites(photos: list[dict], favorites: set[str]) -> None:
    for photo in photos:
        photo["favorite"] = bool(phone_paths(str(photo.get("remote_path") or "")) & favorites)


def list_favorite_paths(serial: str) -> set[str]:
    """Return favorite photo paths in both /sdcard and /storage forms."""
    output = run_adb(
        [
            "shell",
            "content query --uri content://media/external/images/media "
            "--projection _data:is_favorite "
            '--where "is_favorite=1"',
        ],
        serial=serial,
        timeout=60,
    )
    if "Error while accessing provider" in output:
        raise AdbError(output.strip())
    paths: set[str] = set()
    for line in output.splitlines():
        if "_data=" not in line:
            continue
        data = line.split("_data=", 1)[1].split(",", 1)[0].strip()
        if data:
            paths.update(phone_paths(data))
    return paths


TRASH_BATCH = 24
TRASH_PARALLEL = 8


def _parse_media_rows(output: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in output.splitlines():
        if "_id=" not in line or "_data=" not in line:
            continue
        fields: dict[str, str] = {}
        for part in line.split(", "):
            if "=" in part:
                key, value = part.split("=", 1)
                fields[key.split()[-1]] = value
        rows.append(fields)
    return rows


def _matches_photo(remote_path: str, data: str) -> bool:
    wanted = {remote_path, storage_path(remote_path)}
    return data in wanted or data.endswith("/Pictures/Gallery/owner/compr/" + Path(remote_path).name)


def media_items_for_paths(serial: str, remote_paths: list[str]) -> dict[str, list[dict[str, str]]]:
    found = {path: [] for path in remote_paths}
    if not remote_paths:
        return found
    names = sorted({Path(path).name.replace("'", "''") for path in remote_paths})
    quoted = ",".join(f"'{name}'" for name in names)
    # adb shell drops nested quotes unless the whole command is one argument.
    output = run_adb(
        [
            "shell",
            "content query --uri content://media/external/images/media "
            "--projection _id:_data:_display_name "
            f"--where \"_display_name IN ({quoted})\"",
        ],
        serial=serial,
        timeout=60,
    )
    if "Error while accessing provider" in output:
        raise AdbError(output.strip())
    rows = _parse_media_rows(output)
    for path in remote_paths:
        found[path] = [row for row in rows if _matches_photo(path, row.get("_data", ""))]
    return found


def media_items(serial: str, remote_path: str) -> list[dict[str, str]]:
    return media_items_for_paths(serial, [remote_path])[remote_path]


def _scan_files(serial: str, remote_paths: list[str]) -> None:
    if not remote_paths:
        return
    command = "; ".join(
        "content call --uri content://media --method scan_file --arg "
        + shlex.quote(storage_path(path))
        for path in remote_paths
    )
    run_adb(["shell", command], serial=serial, timeout=60)


def _trash_media_ids(serial: str, media_ids: list[str]) -> None:
    ids = [media_id for media_id in media_ids if str(media_id).isdigit()]
    for start in range(0, len(ids), TRASH_PARALLEL):
        chunk = ids[start : start + TRASH_PARALLEL]
        command = " ".join(
            f"content update --uri content://media/external/file/{media_id} --bind is_trashed:i:1 &"
            for media_id in chunk
        )
        output = run_adb(["shell", command + " wait"], serial=serial, timeout=60)
        if "Error while accessing provider" in output:
            raise AdbError(output.strip())


def remaining_paths(serial: str, remote_paths: list[str]) -> list[str]:
    if not remote_paths:
        return []
    command = "; ".join(
        f"if [ -f {shlex.quote(path)} ]; then echo {shlex.quote(path)}; fi" for path in remote_paths
    )
    output = run_adb(["shell", command], serial=serial, timeout=30)
    return [line.strip() for line in output.splitlines() if line.strip()]


def trash_files(serial: str, remote_paths: list[str]) -> tuple[list[str], list[dict[str, str]]]:
    """Move photos into Gallery trash in batches and confirm the original paths are gone."""
    deleted: list[str] = []
    errors: list[dict[str, str]] = []
    favorites = list_favorite_paths(serial)
    remote_paths = [path for path in remote_paths if not (phone_paths(path) & favorites)]
    for start in range(0, len(remote_paths), TRASH_BATCH):
        chunk = remote_paths[start : start + TRASH_BATCH]
        still_present = set(remaining_paths(serial, chunk))
        for path in chunk:
            if path not in still_present:
                deleted.append(path)
        chunk = [path for path in chunk if path in still_present]
        if not chunk:
            continue
        items = media_items_for_paths(serial, chunk)
        missing = [path for path in chunk if not items[path]]
        if missing:
            _scan_files(serial, missing)
            items = media_items_for_paths(serial, chunk)
        ready: list[str] = []
        media_ids: list[str] = []
        for path in chunk:
            rows = items[path]
            if not rows:
                errors.append({"path": path, "error": f"{path} is not in the phone gallery index"})
                continue
            ready.append(path)
            media_ids.extend(row["_id"] for row in rows if row.get("_id"))
        if media_ids:
            _trash_media_ids(serial, media_ids)
        still = set(remaining_paths(serial, ready))
        for path in ready:
            if path in still:
                errors.append({"path": path, "error": f"{path} is still visible in its original folder"})
            else:
                deleted.append(path)
    return deleted, errors


def delete_file(serial: str, remote_path: str) -> None:
    """Move a photo into the phone's native MediaStore trash."""
    _deleted, errors = trash_files(serial, [remote_path])
    if errors:
        raise AdbError(errors[0]["error"])
