"""Thin ADB helpers. All device I/O goes through this module."""

from __future__ import annotations

import queue
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable


class AdbError(RuntimeError):
    pass


MIN_TRASH_SDK = 30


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


def run_adb_stream(
    args: list[str],
    serial: str | None = None,
    timeout: int = 120,
    on_line: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> str:
    """Run adb and deliver stdout lines as they arrive."""
    cmd = [adb_bin()]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []
    lines: queue.Queue[str | None] = queue.Queue()

    def read_stdout() -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    lines.put(line)
        finally:
            lines.put(None)

    def read_stderr() -> None:
        if proc.stderr is not None:
            stderr_chunks.append(proc.stderr.read())

    stdout_reader = threading.Thread(target=read_stdout, daemon=True)
    stderr_reader = threading.Thread(target=read_stderr, daemon=True)
    stdout_reader.start()
    stderr_reader.start()
    deadline = time.monotonic() + timeout
    code = 1
    stopped = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=5)
                raise AdbError(f"adb timed out: {' '.join(cmd)}")
            if should_stop and should_stop():
                stopped = True
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                break
            try:
                line = lines.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if line is None:
                break
            stdout_lines.append(line)
            if on_line:
                on_line(line.rstrip("\r\n"))
        if not stopped:
            wait_for = max(0.1, deadline - time.monotonic())
            try:
                code = proc.wait(timeout=wait_for)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.wait(timeout=5)
                raise AdbError(f"adb timed out: {' '.join(cmd)}") from exc
    except Exception:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        raise
    finally:
        stdout_reader.join(timeout=5)
        stderr_reader.join(timeout=5)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    output = "".join(stdout_lines)
    if stopped:
        return output
    if code != 0:
        err = ("".join(stderr_chunks) or output).strip()
        raise AdbError(err or f"adb failed: {' '.join(cmd)}")
    return output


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


def android_sdk(serial: str) -> int:
    try:
        return int(run_adb(["shell", "getprop", "ro.build.version.sdk"], serial=serial, timeout=8).strip())
    except (AdbError, ValueError):
        return 0


def ensure_trash_supported(serial: str) -> None:
    sdk = android_sdk(serial)
    if sdk and sdk < MIN_TRASH_SDK:
        raise AdbError(
            f"Gallery trash needs Android 11 or newer. This phone reports API {sdk}."
        )
    output = run_adb(
        [
            "shell",
            "content query --uri content://media/external/images/media "
            "--projection _id:is_trashed",
        ],
        serial=serial,
        timeout=30,
    )
    if "Error while accessing provider" in output or "Invalid column" in output:
        raise AdbError(
            "This phone does not support Gallery trash through MediaStore. "
            "No photos were removed."
        )


def remote_dir_exists(serial: str, remote_dir: str) -> bool:
    quoted = shlex.quote(remote_dir)
    output = run_adb(
        ["shell", f"if [ -d {quoted} ]; then echo yes; else echo no; fi"],
        serial=serial,
        timeout=30,
    )
    return output.strip() == "yes"


def list_images(serial: str, remote_dirs: list[str]) -> list[dict[str, str | int]]:
    files: list[dict[str, str | int]] = []
    for remote_dir in remote_dirs:
        if not remote_dir_exists(serial, remote_dir):
            continue
        # printf avoids passing tens of thousands of paths to one stat call.
        cmd = (
            f"find '{remote_dir}' -type f "
            r"\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' "
            r"-o -iname '*.webp' -o -iname '*.heic' -o -iname '*.heif' \) "
            r"-printf '%s %p\n'"
        )
        try:
            output = run_adb(["shell", cmd], serial=serial, timeout=300)
        except AdbError:
            fallback = (
                f"find '{remote_dir}' -type f "
                r"\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' "
                r"-o -iname '*.webp' -o -iname '*.heic' -o -iname '*.heif' \) "
                r"-exec stat -c '%s %n' {} \;"
            )
            try:
                output = run_adb(["shell", fallback], serial=serial, timeout=300)
            except AdbError as exc:
                raise AdbError(f"Could not list photos in {remote_dir}: {exc}") from exc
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


PREVIEW_JAR = Path(__file__).with_name("preview-helper.jar")
REMOTE_PREVIEW_JAR = "/data/local/tmp/ppc-preview-helper.jar"
REMOTE_PREVIEW_LIST = "/data/local/tmp/ppc-preview-list.txt"
REMOTE_PREVIEW_DIR = "/data/local/tmp/ppc-previews"
PREVIEW_MAX_SIDE = 2048


def remote_sha256(serial: str, remote_paths: list[str], progress_cb=None) -> dict[str, str]:
    """Hash original phone files without copying them to this computer."""
    found: dict[str, str] = {}
    for start in range(0, len(remote_paths), 40):
        chunk = remote_paths[start : start + 40]
        command = "sha256sum " + " ".join(shlex.quote(path) for path in chunk)
        output = run_adb(["shell", command], serial=serial, timeout=120)
        if progress_cb:
            progress_cb(min(start + len(chunk), len(remote_paths)), len(remote_paths), chunk[-1])
        for line in output.splitlines():
            digest, _, path = line.strip().partition(" ")
            path = path.strip()
            if len(digest) == 64 and path:
                found[path] = digest
                if path.startswith("/storage/emulated/0/"):
                    found["/sdcard/" + path[len("/storage/emulated/0/") :]] = digest
    return found


def pull_phone_previews(
    serial: str,
    remote_paths: list[str],
    destinations: dict[str, Path],
    progress_cb=None,
) -> list[str]:
    """Create previews on the phone and copy each one over as soon as it is ready."""
    if not remote_paths:
        return []
    if not PREVIEW_JAR.exists():
        return list(remote_paths)
    items = media_items_for_paths(serial, remote_paths)
    missing = [path for path in remote_paths if not items[path]]
    if missing:
        _scan_files(serial, missing)
        items = media_items_for_paths(serial, remote_paths)

    names: dict[str, str] = {}
    lines: list[str] = []
    for index, remote in enumerate(remote_paths, start=1):
        rows = items.get(remote) or []
        media_id = next((row.get("_id", "") for row in rows if row.get("_id")), "")
        out_name = f"{index:04d}.jpg"
        names[out_name] = remote
        lines.append(f"{media_id}\t{storage_path(remote)}\t{out_name}")

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write("\n".join(lines) + "\n")
        local_list = Path(handle.name)
    failed: list[str] = []
    output = ""
    pulled = 0
    pulled_lock = threading.Lock()
    reported: set[str] = set()
    ready_q: queue.Queue[str | None] = queue.Queue()
    queued: set[str] = set()
    queued_lock = threading.Lock()
    stop_poll = threading.Event()

    def report_pulled(remote: str) -> None:
        nonlocal pulled
        with pulled_lock:
            if remote in reported:
                return
            reported.add(remote)
            pulled += 1
            done = pulled
        if progress_cb:
            progress_cb(done, len(remote_paths), remote)

    def enqueue_ok(out_name: str) -> None:
        if out_name not in names:
            return
        with queued_lock:
            if out_name in queued:
                return
            queued.add(out_name)
        ready_q.put(out_name)

    def pull_ready(out_names: list[str]) -> None:
        pending = [name for name in out_names if not destinations[names[name]].exists()]
        if not pending:
            return
        preview_destinations = {
            f"{REMOTE_PREVIEW_DIR}/{out_name}": destinations[names[out_name]]
            for out_name in pending
        }
        phone_to_remote = {
            f"{REMOTE_PREVIEW_DIR}/{out_name}": names[out_name]
            for out_name in pending
        }

        def on_preview_pull(done: int, total: int, current: str) -> None:
            remote = phone_to_remote.get(current, current)
            destination = destinations.get(remote)
            if destination is not None and destination.exists():
                report_pulled(remote)

        try:
            pull_files_tar(
                serial,
                list(preview_destinations),
                preview_destinations,
                chunk_size=max(1, len(preview_destinations)),
                progress_cb=on_preview_pull,
            )
        except (AdbError, OSError, tarfile.TarError):
            pass
        for remote_preview, destination in preview_destinations.items():
            remote = phone_to_remote[remote_preview]
            if not destination.exists():
                try:
                    pull_file(serial, remote_preview, destination)
                except AdbError:
                    continue
            if destination.exists():
                report_pulled(remote)

    def puller() -> None:
        pending: list[str] = []
        while True:
            timeout = 0.25 if pending else 0.4
            try:
                item = ready_q.get(timeout=timeout)
            except queue.Empty:
                if pending:
                    pull_ready(pending)
                    pending = []
                continue
            if item is None:
                if pending:
                    pull_ready(pending)
                return
            pending.append(item)
            if len(pending) >= 12:
                pull_ready(pending)
                pending = []

    def on_preview_line(line: str) -> None:
        parts = line.strip().split()
        if len(parts) == 2 and parts[1] == "ok":
            enqueue_ok(parts[0])

    def poll_previews() -> None:
        previous: set[str] = set()
        while not stop_poll.wait(0.6):
            try:
                listing = run_adb(["shell", f"ls {REMOTE_PREVIEW_DIR}"], serial=serial, timeout=15)
            except AdbError:
                continue
            current = {line.strip() for line in listing.splitlines() if line.strip().endswith(".jpg")}
            for out_name in current & previous:
                enqueue_ok(out_name)
            previous = current

    pull_thread = threading.Thread(target=puller, daemon=True)
    poller = threading.Thread(target=poll_previews, daemon=True)
    try:
        run_adb(["shell", f"rm -rf {REMOTE_PREVIEW_DIR} && mkdir -p {REMOTE_PREVIEW_DIR}"], serial=serial, timeout=30)
        run_adb(["push", str(PREVIEW_JAR), REMOTE_PREVIEW_JAR], serial=serial, timeout=30)
        run_adb(["push", str(local_list), REMOTE_PREVIEW_LIST], serial=serial, timeout=30)
        pull_thread.start()
        poller.start()
        try:
            output = run_adb_stream(
                [
                    "shell",
                    "app_process",
                    f"-Djava.class.path={REMOTE_PREVIEW_JAR}",
                    "/system/bin",
                    "phone_photo_cleaner.PreviewHelper",
                    REMOTE_PREVIEW_LIST,
                    REMOTE_PREVIEW_DIR,
                    str(PREVIEW_MAX_SIDE),
                ],
                serial=serial,
                timeout=max(180, 30 + len(remote_paths)),
                on_line=on_preview_line,
            )
        finally:
            stop_poll.set()
            poller.join(timeout=2)
    except AdbError:
        stop_poll.set()
        ready_q.put(None)
        if pull_thread.is_alive():
            pull_thread.join(timeout=30)
        return list(remote_paths)
    finally:
        local_list.unlink(missing_ok=True)

    status = {}
    for line in output.splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            status[parts[0]] = parts[1]
            if parts[1] == "ok":
                enqueue_ok(parts[0])
    ready_q.put(None)
    pull_thread.join(timeout=max(60, len(remote_paths)))

    for out_name, remote in names.items():
        if status.get(out_name) != "ok":
            failed.append(remote)
            continue
        if not destinations[remote].exists():
            pull_ready([out_name])
        if not destinations[remote].exists():
            failed.append(remote)
    run_adb(["shell", f"rm -rf {REMOTE_PREVIEW_DIR}"], serial=serial, timeout=30)
    return failed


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
    rows: list[dict[str, str]] = []
    names = sorted({Path(path).name.replace("'", "''") for path in remote_paths})
    for start in range(0, len(names), 80):
        quoted = ",".join(f"'{name}'" for name in names[start : start + 80])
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
        rows.extend(_parse_media_rows(output))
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


HELPER_JAR = Path(__file__).with_name("trash-helper.jar")
REMOTE_HELPER = "/data/local/tmp/ppc-trash-helper.jar"
REMOTE_IDS = "/data/local/tmp/ppc-trash-ids.txt"


def _trash_with_helper(
    serial: str,
    media_ids: list[str],
    on_id: Callable[[str], None] | None = None,
    permanent: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    if not HELPER_JAR.exists() or not media_ids or permanent:
        return False
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write("\n".join(media_ids) + "\n")
        local_ids = Path(handle.name)
    seen: set[str] = set()

    def on_line(line: str) -> None:
        media_id = line.split(" ", 1)[0].strip()
        if media_id.isdigit() and media_id not in seen:
            seen.add(media_id)
            if on_id:
                on_id(media_id)

    try:
        run_adb(["push", str(HELPER_JAR), REMOTE_HELPER], serial=serial, timeout=30)
        run_adb(["push", str(local_ids), REMOTE_IDS], serial=serial, timeout=30)
        output = run_adb_stream(
            [
                "shell",
                "app_process",
                f"-Djava.class.path={REMOTE_HELPER}",
                "/system/bin",
                "phone_photo_cleaner.TrashHelper",
                REMOTE_IDS,
            ],
            serial=serial,
            timeout=max(180, 30 + len(media_ids) * 2),
            on_line=on_line,
            should_stop=should_stop,
        )
    except AdbError:
        return False
    finally:
        local_ids.unlink(missing_ok=True)
    if should_stop and should_stop():
        return True
    if "Error" in output or "Exception" in output:
        return False
    return True


def _trash_media_ids(
    serial: str,
    media_ids: list[str],
    on_id: Callable[[str], None] | None = None,
    permanent: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    ids = [media_id for media_id in media_ids if str(media_id).isdigit()]
    if _trash_with_helper(serial, ids, on_id=on_id, permanent=permanent, should_stop=should_stop):
        return
    for start in range(0, len(ids), TRASH_PARALLEL):
        if should_stop and should_stop():
            return
        chunk = ids[start : start + TRASH_PARALLEL]
        if permanent:
            command = " ".join(
                f"content delete --uri content://media/external/file/{media_id} &" for media_id in chunk
            )
        else:
            command = " ".join(
                f"content update --uri content://media/external/file/{media_id} --bind is_trashed:i:1 &"
                for media_id in chunk
            )
        output = run_adb(["shell", command + " wait"], serial=serial, timeout=60)
        if "Error while accessing provider" in output:
            raise AdbError(output.strip())
        if on_id:
            for media_id in chunk:
                on_id(media_id)


def _remove_leftover_files(serial: str, remote_paths: list[str]) -> None:
    if not remote_paths:
        return
    for start in range(0, len(remote_paths), 40):
        chunk = remote_paths[start : start + 40]
        parts = []
        for path in chunk:
            quoted = shlex.quote(path)
            parent = shlex.quote(str(Path(path).parent))
            name = shlex.quote(Path(path).name)
            parts.append(f"rm -f {quoted}")
            parts.append(
                f"for trashed in {parent}/.trashed-*-{name}; do "
                f"[ -e \"$trashed\" ] && rm -f \"$trashed\"; done"
            )
        run_adb(["shell", "; ".join(parts)], serial=serial, timeout=60)


def remaining_paths(serial: str, remote_paths: list[str]) -> list[str]:
    if not remote_paths:
        return []
    found: list[str] = []
    for start in range(0, len(remote_paths), 80):
        chunk = remote_paths[start : start + 80]
        command = "; ".join(
            f"if [ -f {shlex.quote(path)} ]; then echo {shlex.quote(path)}; fi" for path in chunk
        )
        output = run_adb(["shell", command], serial=serial, timeout=30)
        found.extend(line.strip() for line in output.splitlines() if line.strip())
    return found


def trash_files(
    serial: str,
    remote_paths: list[str],
    on_progress: Callable[[int, int, str], None] | None = None,
    permanent: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Move photos into Gallery trash, or delete them permanently, then confirm they are gone."""
    deleted: list[str] = []
    errors: list[dict[str, str]] = []

    def report(done: int, total: int, current: str = "") -> None:
        if on_progress:
            on_progress(done, total, current)

    ensure_trash_supported(serial)
    favorites = list_favorite_paths(serial)
    remote_paths = [path for path in remote_paths if not (phone_paths(path) & favorites)]
    total = len(remote_paths)
    report(0, total, "Checking photos")
    still_present = set(remaining_paths(serial, remote_paths))
    for path in remote_paths:
        if path not in still_present:
            deleted.append(path)
            report(len(deleted), total, path)
    pending = [path for path in remote_paths if path in still_present]
    if not pending:
        report(len(deleted), total, "")
        return deleted, errors
    if should_stop and should_stop():
        report(len(deleted), total, "")
        return deleted, errors
    report(len(deleted), total, "Looking up gallery")
    items = media_items_for_paths(serial, pending)
    missing = [path for path in pending if not items[path]]
    if missing:
        _scan_files(serial, missing)
        items = media_items_for_paths(serial, pending)
    ready: list[str] = []
    media_ids: list[str] = []
    id_to_paths: dict[str, list[str]] = defaultdict(list)
    pending_ids: dict[str, set[str]] = {}
    moved: set[str] = set(deleted)
    for path in pending:
        rows = items[path]
        if not rows:
            errors.append({"path": path, "error": f"{path} is not in the phone gallery index"})
            continue
        ready.append(path)
        ids = {row["_id"] for row in rows if row.get("_id")}
        pending_ids[path] = set(ids)
        for media_id in ids:
            id_to_paths[media_id].append(path)
            media_ids.append(media_id)

    def on_id(media_id: str) -> None:
        for path in id_to_paths.get(media_id, []):
            leftover = pending_ids.get(path)
            if leftover is None:
                continue
            leftover.discard(media_id)
            if not leftover and path not in moved:
                moved.add(path)
                report(len(moved), total, path)

    if media_ids and not (should_stop and should_stop()):
        report(len(moved), total, "Deleting photos" if permanent else "Moving photos")
        _trash_media_ids(serial, media_ids, on_id=on_id, permanent=permanent, should_stop=should_stop)
    stopped = bool(should_stop and should_stop())
    if permanent and not stopped:
        _remove_leftover_files(serial, ready)
    report(len(moved), total, "Confirming delete" if permanent else "Confirming trash")
    still = set(remaining_paths(serial, ready))
    for path in ready:
        if path in still:
            if stopped:
                continue
            action = "deleted" if permanent else "moved to trash"
            errors.append({"path": path, "error": f"{path} is still visible in its original folder after being {action}"})
        else:
            deleted.append(path)
    report(len(deleted), total, "")
    return deleted, errors


def delete_file(serial: str, remote_path: str) -> None:
    """Move a photo into the phone's native MediaStore trash."""
    _deleted, errors = trash_files(serial, [remote_path])
    if errors:
        raise AdbError(errors[0]["error"])
