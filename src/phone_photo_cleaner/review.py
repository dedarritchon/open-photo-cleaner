"""Local review server: inspect proposed deletions, toggle them, then apply."""

from __future__ import annotations

import json
import mimetypes
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image

from phone_photo_cleaner.adb import AdbError, delete_file, device_snapshot, require_device
from phone_photo_cleaner.pipeline import analyze_files
from phone_photo_cleaner.report import build_incremental_plan, write_json, write_markdown

WEB_DIR = Path(__file__).resolve().parent / "web"


class ReviewState:
    def __init__(self, data_dir: Path, serial: str | None = None):
        self.data_dir = data_dir
        self.serial = serial
        self.device_path = data_dir / "device.json"
        self.plan_path = data_dir / "plan.json"
        self.analysis_path = data_dir / "analysis.json"
        self.inventory_path = data_dir / "inventory.json"
        self.deleted_path = data_dir / "deleted.json"
        self.batch_path = data_dir / "current_batch.json"
        self.cache_dir = data_dir / "cache"
        self.preview_dir = data_dir / "previews"
        self.thumbs_dir = data_dir / "thumbs"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.plan = self._load_json(self.plan_path, {"photo_count": 0, "group_count": 0, "groups": [], "delete_candidates": []})
        self.analysis = self._load_json(self.analysis_path, {"serial": serial, "photos": []})
        self.photos = {item["remote_path"]: item for item in self.analysis.get("photos", [])}
        if not self.serial:
            self.serial = self._load_serial()
        self.device_linked = bool(device_snapshot(self.serial)["connected"])
        self.deleted = set(self._load_deleted())
        self.pending_batch: list[dict] | None = None
        self.pending_delete: list[str] | None = None
        self.current_batch = self._load_current_batch()
        self.selected = self._default_selected()
        self.lock = threading.Lock()
        self.progress = {
            "running": False,
            "done": 0,
            "total": 0,
            "current": "",
            "deleted": [],
            "errors": [],
        }
        self.batch = {
            "running": False,
            "stage": "",
            "done": 0,
            "total": 0,
            "current": "",
            "analyzed_count": len(self.photos),
            "inventory_count": self._inventory_count(),
            "error": "",
        }

    def _load_json(self, path: Path, fallback: dict) -> dict:
        if not path.exists():
            return dict(fallback)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return dict(fallback)

    def _load_serial(self) -> str | None:
        if self.device_path.exists():
            try:
                serial = json.loads(self.device_path.read_text(encoding="utf-8")).get("serial")
                if serial:
                    return str(serial)
            except json.JSONDecodeError:
                pass
        return self.analysis.get("serial") or None

    def _save_serial(self) -> None:
        self.device_path.write_text(json.dumps({"serial": self.serial}, indent=2), encoding="utf-8")

    def device_status(self) -> dict:
        snapshot = device_snapshot(self.serial)
        present = bool(snapshot["connected"])
        if not present:
            self.device_linked = False
        paused = bool(self.pending_batch or self.pending_delete)
        return {
            **snapshot,
            "connected": self.device_linked and present,
            "present": present,
            "paused": paused,
            "pending": "batch" if self.pending_batch else "delete" if self.pending_delete else "",
        }

    def connect_device(self, serial: str) -> dict:
        snapshot = device_snapshot(serial)
        match = next((device for device in snapshot["devices"] if device["serial"] == serial), None)
        if match is None:
            raise AdbError(f"device {serial} is not connected")
        if match.get("state") != "device":
            raise AdbError(f"device {serial} is {match.get('state')}")
        self.serial = serial
        self.device_linked = True
        self._save_serial()
        self._resume_pending()
        return self.device_status()

    def _resume_pending(self) -> None:
        if self.pending_delete:
            targets = list(self.pending_delete)
            self.pending_delete = None
            self.start_apply(targets)
            return
        if self.pending_batch:
            files = list(self.pending_batch)
            self.pending_batch = None
            self.start_next_batch(files=files)

    def _inventory_count(self) -> int:
        if not self.inventory_path.exists():
            return 0
        try:
            return int(json.loads(self.inventory_path.read_text(encoding="utf-8")).get("count", 0))
        except (json.JSONDecodeError, TypeError, ValueError):
            return 0

    def ensure_inventory(self) -> dict:
        serial = require_device(self.serial)
        self.serial = serial
        if self.inventory_path.exists():
            inventory = json.loads(self.inventory_path.read_text(encoding="utf-8"))
            if inventory.get("serial") == serial and inventory.get("files"):
                return inventory
        from phone_photo_cleaner.adb import list_images
        from phone_photo_cleaner.cli import DEFAULT_PATHS

        files = list_images(serial, DEFAULT_PATHS)
        inventory = {
            "serial": serial,
            "paths": DEFAULT_PATHS,
            "count": len(files),
            "bytes": sum(int(item["size"]) for item in files),
            "files": files,
        }
        write_json(self.inventory_path, inventory)
        self.batch["inventory_count"] = inventory["count"]
        return inventory

    def start_session(self, size: int = 1000) -> dict:
        self.ensure_inventory()
        return self.start_next_batch(size)

    def _load_current_batch(self) -> set[str]:
        if self.batch_path.exists():
            try:
                payload = json.loads(self.batch_path.read_text(encoding="utf-8"))
                paths = [path for path in payload.get("paths", []) if path in self.photos]
                if paths:
                    return set(paths)
            except json.JSONDecodeError:
                pass
        return self._infer_latest_batch()

    def _infer_latest_batch(self) -> set[str]:
        if not self.inventory_path.exists():
            return set(self.photos)
        inventory = json.loads(self.inventory_path.read_text(encoding="utf-8"))
        analyzed = [item["path"] for item in inventory["files"] if item["path"] in self.photos]
        return set(analyzed[-1000:] if len(analyzed) > 1000 else analyzed)

    def _save_current_batch(self, paths: list[str]) -> None:
        self.current_batch = set(paths)
        self.batch_path.write_text(
            json.dumps({"paths": paths}, indent=2),
            encoding="utf-8",
        )

    def _default_selected(self) -> set[str]:
        return {
            item["remote_path"]
            for item in self.plan.get("delete_candidates", [])
            if item["remote_path"] not in self.deleted and item["remote_path"] in self.current_batch
        }

    def _load_deleted(self) -> list[str]:
        if not self.deleted_path.exists():
            return []
        try:
            payload = json.loads(self.deleted_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
        return list(payload.get("deleted", []))

    def _save_deleted(self) -> None:
        self.deleted_path.write_text(
            json.dumps({"deleted": sorted(self.deleted)}, indent=2),
            encoding="utf-8",
        )

    def remaining_photos(self) -> dict[str, dict]:
        return {path: photo for path, photo in self.photos.items() if path not in self.deleted}

    def photos_visible(self) -> bool:
        status = self.device_status()
        if not status["connected"]:
            return False
        analysis_serial = self.analysis.get("serial")
        return not analysis_serial or analysis_serial == self.serial

    def payload(self) -> dict:
        device = self.device_status()
        if not self.photos_visible():
            return {
                "show_photos": False,
                "photo_count": 0,
                "remaining_count": 0,
                "deleted_count": 0,
                "group_count": 0,
                "selected_count": 0,
                "selected_bytes": 0,
                "groups": [],
                "progress": dict(self.progress),
                "batch": {"running": False, "stage": "", "done": 0, "total": 0, "current": "", "analyzed_count": 0, "inventory_count": 0, "error": ""},
                "device": device,
                "next_batch_available": False,
                "current_batch_count": 0,
            }
        groups = []
        remaining = self.remaining_photos()
        visible_selected = set()
        for group in self.plan["groups"]:
            members = []
            in_current_batch = False
            for member in group["members"]:
                remote = member["remote_path"]
                if remote in self.deleted or remote not in remaining:
                    continue
                if remote in self.current_batch:
                    in_current_batch = True
                photo = remaining[remote]
                selected = remote in self.selected
                if selected:
                    visible_selected.add(remote)
                members.append(
                    {
                        **member,
                        "selected": selected,
                        "thumb": f"/thumb?path={remote}",
                        "local_path": photo.get("local_path") or member.get("local_path", ""),
                        "current_batch": remote in self.current_batch,
                    }
                )
            if not members or not in_current_batch:
                continue
            if len(members) == 1 and members[0]["action"] == "delete":
                members[0]["action"] = "keep"
                members[0]["reasons"] = ["last_remaining_in_group"]
                members[0]["selected"] = False
                visible_selected.discard(members[0]["remote_path"])
            interesting = len(members) > 1 or any(member["action"] != "keep" for member in members)
            if not interesting:
                continue
            groups.append({**group, "size": len(members), "members": members})
        selected_bytes = sum(
            int(remaining[path]["size"]) for path in visible_selected if path in remaining
        )
        self.selected = visible_selected
        return {
            "photo_count": self.plan["photo_count"],
            "remaining_count": len(remaining),
            "deleted_count": len(self.deleted),
            "group_count": len(groups),
            "selected_count": len(self.selected),
            "selected_bytes": selected_bytes,
            "groups": groups,
            "progress": dict(self.progress),
            "batch": dict(self.batch),
            "show_photos": True,
            "device": device,
            "next_batch_available": len(self.photos) < self._inventory_count(),
            "current_batch_count": len(self.current_batch),
        }

    def set_selected(self, remote_path: str, selected: bool) -> None:
        if remote_path not in self.photos or remote_path in self.deleted:
            raise KeyError(remote_path)
        if selected:
            self.selected.add(remote_path)
        else:
            self.selected.discard(remote_path)

    def preview_file(self, remote_path: str) -> Path:
        photo = self.photos[remote_path]
        preview = Path(photo.get("preview_path") or "")
        if preview.exists():
            return preview
        local = Path(photo.get("local_path") or "")
        if local.exists():
            return local
        return self.thumb_path(remote_path)

    def thumb_path(self, remote_path: str) -> Path:
        photo = self.photos[remote_path]
        source = Path(photo.get("preview_path") or "")
        if not source.exists():
            source = Path(photo["local_path"])
        thumb = self.thumbs_dir / (source.stem + ".jpg")
        if thumb.exists() and thumb.stat().st_mtime >= source.stat().st_mtime:
            return thumb
        with Image.open(source) as image:
            image = image.convert("RGB")
            image.thumbnail((480, 480))
            image.save(thumb, "JPEG", quality=82)
        return thumb

    def start_apply(self, targets: list[str] | None = None) -> dict:
        with self.lock:
            if self.progress["running"]:
                return dict(self.progress)
            if not self.device_status()["connected"]:
                raise AdbError("phone is disconnected")
            targets = sorted(targets or [path for path in self.selected if path not in self.deleted])
            self.progress = {
                "running": True,
                "done": 0,
                "total": len(targets),
                "current": "",
                "deleted": [],
                "errors": [],
            }
        thread = threading.Thread(target=self._apply_targets, args=(targets,), daemon=True)
        thread.start()
        return dict(self.progress)

    def _apply_targets(self, targets: list[str]) -> None:
        try:
            serial = require_device(self.serial)
        except AdbError as exc:
            with self.lock:
                self.progress["running"] = False
                self.progress["errors"] = [{"path": "", "error": str(exc)}]
            return

        deleted: list[str] = []
        errors: list[dict] = []
        for index, remote_path in enumerate(targets, start=1):
            if not device_snapshot(serial)["connected"]:
                with self.lock:
                    self.deleted.update(deleted)
                    for path in deleted:
                        self.selected.discard(path)
                    self._save_deleted()
                    self.pending_delete = targets[index - 1 :]
                    self.progress["running"] = False
                    self.progress["current"] = ""
                    self.progress["deleted"] = list(deleted)
                    self.progress["errors"] = [{"path": remote_path, "error": "phone disconnected"}]
                return
            with self.lock:
                self.progress["current"] = remote_path
            try:
                delete_file(serial, remote_path)
                deleted.append(remote_path)
            except AdbError as exc:
                if not device_snapshot(serial)["connected"]:
                    with self.lock:
                        self.deleted.update(deleted)
                        for path in deleted:
                            self.selected.discard(path)
                        self._save_deleted()
                        self.pending_delete = targets[index - 1 :]
                        self.progress["running"] = False
                        self.progress["current"] = ""
                        self.progress["deleted"] = list(deleted)
                        self.progress["errors"] = [{"path": remote_path, "error": "phone disconnected"}]
                    return
                errors.append({"path": remote_path, "error": str(exc)})
            with self.lock:
                self.progress["done"] = index
                self.progress["deleted"] = list(deleted)
                self.progress["errors"] = list(errors)

        with self.lock:
            self.deleted.update(deleted)
            for path in deleted:
                self.selected.discard(path)
            self._save_deleted()
            self.progress["running"] = False
            self.progress["current"] = ""

    def reload_from_disk(self) -> None:
        self.plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.analysis = json.loads(self.analysis_path.read_text(encoding="utf-8"))
        self.photos = {item["remote_path"]: item for item in self.analysis["photos"]}
        self.current_batch = self._load_current_batch()
        self.selected = self._default_selected()
        self.batch["analyzed_count"] = len(self.photos)
        self.batch["inventory_count"] = self._inventory_count()

    def start_next_batch(self, size: int = 1000, files: list[dict] | None = None) -> dict:
        with self.lock:
            if self.batch["running"] or self.progress["running"]:
                return dict(self.batch)
            if not self.device_status()["connected"]:
                raise AdbError("phone is disconnected")
            if files is None:
                inventory = self.ensure_inventory()
                analyzed_paths = set(self.photos)
                remaining = [item for item in inventory["files"] if item["path"] not in analyzed_paths]
                take = remaining[: max(1, size)]
            else:
                take = files
                inventory = {"count": self._inventory_count()}
            self.batch = {
                "running": True,
                "stage": "starting",
                "done": 0,
                "total": len(take),
                "current": "",
                "analyzed_count": len(self.photos),
                "inventory_count": int(inventory.get("count", 0)),
                "error": "",
            }
        thread = threading.Thread(target=self._run_batch, args=(take,), daemon=True)
        thread.start()
        return dict(self.batch)

    def _run_batch(self, files: list[dict]) -> None:
        def on_progress(stage: str, done: int, total: int, current: str = "") -> None:
            with self.lock:
                self.batch["stage"] = stage
                self.batch["done"] = done
                self.batch["total"] = total
                self.batch["current"] = current

        try:
            serial = require_device(self.serial)
            existing = list(self.analysis["photos"])
            fresh = analyze_files(
                serial,
                files,
                cache=self.cache_dir,
                preview_dir=self.preview_dir,
                analysis_path=self.analysis_path,
                progress_cb=on_progress,
            )
            merged = {item["remote_path"]: item for item in existing}
            for item in fresh:
                merged[item["remote_path"]] = item
            photos = sorted(merged.values(), key=lambda item: item["remote_path"])
            on_progress("grouping", 0, len(fresh))

            def on_group(done: int, total: int) -> None:
                on_progress("grouping", done, total)

            plan = build_incremental_plan(existing, fresh, self.plan, progress_cb=on_group)
            write_json(self.analysis_path, {"serial": serial, "photos": photos})
            write_json(self.plan_path, plan)
            write_markdown(self.data_dir / "plan.md", plan)
            self._save_current_batch([item["path"] for item in files])
            with self.lock:
                self.reload_from_disk()
                self.batch["running"] = False
                self.batch["stage"] = "done"
                self.batch["done"] = len(files)
                self.batch["total"] = len(files)
                self.batch["current"] = ""
        except Exception as exc:  # noqa: BLE001
            disconnected = not device_snapshot(self.serial)["connected"]
            with self.lock:
                self.batch["running"] = False
                if disconnected:
                    self.pending_batch = files
                    self.batch["stage"] = "paused"
                    self.batch["error"] = "Phone disconnected. Reconnect to continue this batch."
                else:
                    self.batch["stage"] = "error"
                    self.batch["error"] = str(exc)


def make_handler(state: ReviewState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload).encode("utf-8"), "application/json")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in {"/", "/index.html"}:
                html = (WEB_DIR / "index.html").read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
                return
            if parsed.path.startswith("/web/"):
                name = Path(parsed.path).name
                file_path = WEB_DIR / name
                if not file_path.exists():
                    self._json(404, {"error": "not found"})
                    return
                content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                self._send(200, file_path.read_bytes(), content_type)
                return
            if parsed.path == "/api/plan":
                self._json(200, state.payload())
                return
            if parsed.path == "/api/device":
                self._json(200, state.device_status())
                return
            if parsed.path == "/api/progress":
                self._json(200, {**state.progress, "plan": state.payload()})
                return
            if parsed.path == "/api/batch-progress":
                self._json(200, {**state.batch, "plan": state.payload()})
                return
            if parsed.path in {"/thumb", "/preview"}:
                remote = parse_qs(parsed.query).get("path", [""])[0]
                if remote not in state.photos:
                    self._json(404, {"error": "unknown photo"})
                    return
                image = state.preview_file(remote) if parsed.path == "/preview" else state.thumb_path(remote)
                self._send(200, image.read_bytes(), "image/jpeg")
                return
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._json(400, {"error": "invalid json"})
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/select":
                try:
                    state.set_selected(payload["path"], bool(payload["selected"]))
                except KeyError:
                    self._json(404, {"error": "unknown photo"})
                    return
                self._json(200, state.payload())
                return
            if parsed.path == "/api/apply":
                if not payload.get("confirm"):
                    self._json(400, {"error": "confirm required"})
                    return
                try:
                    progress = state.start_apply()
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, progress)
                return
            if parsed.path == "/api/start":
                size = int(payload.get("size") or 1000)
                try:
                    batch = state.start_session(size)
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, batch)
                return
            if parsed.path == "/api/next-batch":
                size = int(payload.get("size") or 1000)
                try:
                    batch = state.start_next_batch(size)
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, batch)
                return
            if parsed.path == "/api/device/connect":
                try:
                    status = state.connect_device(str(payload.get("serial") or ""))
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, status)
                return
            self._json(404, {"error": "not found"})

    return Handler


def serve(data_dir: Path, host: str = "127.0.0.1", port: int = 8765, serial: str | None = None, open_browser: bool = True) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    state = ReviewState(data_dir, serial=serial)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    url = f"http://{host}:{port}/"
    print(f"Review UI: {url}")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nReview server stopped")
        server.server_close()
