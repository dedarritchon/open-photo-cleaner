"""Thin ADB helpers. All device I/O goes through this module."""

from __future__ import annotations

import shutil
import subprocess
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
        devices.append(info)
    return devices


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


def pull_file(serial: str, remote_path: str, local_path: Path) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    run_adb(["pull", remote_path, str(local_path)], serial=serial, timeout=180)


def delete_file(serial: str, remote_path: str) -> None:
    run_adb(["shell", "rm", "-f", remote_path], serial=serial, timeout=60)
