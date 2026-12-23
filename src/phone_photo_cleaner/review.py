"""Local review server: inspect proposed deletions, toggle them, then apply."""

from __future__ import annotations

import json
import mimetypes
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import cv2
from PIL import Image

from phone_photo_cleaner.adb import AdbError
from phone_photo_cleaner.device import (
    device_snapshot,
    list_favorite_paths,
    mark_favorites,
    phone_paths,
    pull_file,
    require_device,
    trash_files,
)
from phone_photo_cleaner.pipeline import analyze_files, cleanup_review_media, make_preview, media_bytes, rescore_stale_photos
from phone_photo_cleaner.quality import SCORE_VERSION, FaceScore, QualityScore, load_bgr, render_score_preview, resize_for_analysis, score_bgr, score_reasons
from phone_photo_cleaner.report import build_incremental_plan, build_plan, write_json, write_markdown
from phone_photo_cleaner.settings import apply_blur_threshold, load_settings, save_settings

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
        self.selected_path = data_dir / "selected.json"
        self.job_path = data_dir / "job.json"
        self.batch_path = data_dir / "current_batch.json"
        self.cache_dir = data_dir / "cache"
        self.preview_dir = data_dir / "previews"
        self.thumbs_dir = data_dir / "thumbs"
        self.live_score_path = data_dir / "live_score.jpg"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.plan = self._load_json(self.plan_path, {"photo_count": 0, "group_count": 0, "groups": [], "delete_candidates": []})
        self.analysis = self._load_json(self.analysis_path, {"serial": serial, "photos": []})
        self.photos = {item["remote_path"]: item for item in self.analysis.get("photos", [])}
        if not self.serial:
            self.serial = self._load_serial()
        self.device_linked = bool(device_snapshot(self.serial)["connected"])
        self.deleted, self.deleted_sizes = self._load_deleted()
        self.pending_batch: list[dict] | None = None
        self.pending_delete: list[str] | None = None
        self.pending_permanent = False
        self._delete_stop = threading.Event()
        self.pending_inventory = False
        self.pending_size = 1000
        self.paths_file = data_dir / "scan_paths.json"
        self.settings_path = data_dir / "settings.json"
        self.settings = load_settings(self.settings_path)
        self._favorites: set[str] = set()
        self._favorites_at = 0.0
        self._favorites_loaded = False
        self.batch_cleaned = False
        self.current_batch = self._load_current_batch()
        self.selected = self._load_selected()
        self.lock = threading.Lock()
        self.progress = {
            "running": False,
            "paused": False,
            "done": 0,
            "total": 0,
            "current": "",
            "deleted": [],
            "errors": [],
        }
        self.auto = {
            "running": False,
            "stop": False,
            "stage": "",
            "deleted": 0,
            "error": "",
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
            "steps": self._empty_steps(),
        }
        self._restore_job()
        self._backfill_deleted_sizes()
        self.cleanup_media()

    def _empty_steps(self) -> dict:
        return {
            "preparing": {"done": 0, "total": 0, "status": "pending"},
            "pulling": {"done": 0, "total": 0, "status": "pending"},
            "scoring": {"done": 0, "total": 0, "status": "pending"},
            "grouping": {"done": 0, "total": 0, "status": "pending"},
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
        elif not self.device_linked:
            self._auto_connect(snapshot)
            snapshot = device_snapshot(self.serial)
            present = bool(snapshot["connected"])
        paused = bool(self.pending_batch or self.pending_delete or self.pending_inventory)
        pending = ""
        if self.pending_delete:
            pending = "delete"
        elif self.pending_batch:
            pending = "batch"
        elif self.pending_inventory:
            pending = "inventory"
        return {
            **snapshot,
            "connected": self.device_linked and present,
            "present": present,
            "paused": paused,
            "pending": pending,
        }

    def _auto_connect(self, snapshot: dict) -> None:
        ready = [device for device in snapshot.get("devices") or [] if device.get("state") == "device"]
        chosen = None
        if self.serial and any(device["serial"] == self.serial for device in ready):
            chosen = self.serial
        elif len(ready) == 1:
            analysis_serial = self.analysis.get("serial")
            if not analysis_serial or analysis_serial == ready[0]["serial"]:
                chosen = ready[0]["serial"]
        if not chosen:
            return
        self.serial = chosen
        self.device_linked = True
        self._save_serial()
        self._resume_pending()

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
            self.progress["running"] = False
            self.progress["errors"] = [
                {"path": "", "error": "Confirm again to finish moving the remaining photos to trash."}
            ]
            return
        if self.pending_inventory:
            size = self.pending_size
            self.pending_inventory = False
            self.start_session(size)
            return
        if self.pending_batch:
            files = list(self.pending_batch)
            self.pending_batch = None
            self.start_next_batch(files=files)

    def scan_paths(self) -> list[str]:
        from phone_photo_cleaner.device import default_paths, is_ios

        if self.paths_file.exists():
            try:
                paths = json.loads(self.paths_file.read_text(encoding="utf-8")).get("paths") or []
                if paths:
                    cleaned = [str(path) for path in paths]
                    if is_ios(self.serial) and not all(path.startswith("/DCIM") for path in cleaned):
                        return default_paths(self.serial)
                    if not is_ios(self.serial) and any(path.startswith("/DCIM") for path in cleaned):
                        return default_paths(self.serial)
                    return cleaned
            except json.JSONDecodeError:
                pass
        return default_paths(self.serial)

    def set_scan_paths(self, paths: list[str]) -> list[str]:
        cleaned = [str(path) for path in paths if str(path).startswith("/")]
        if len(cleaned) != 1:
            raise AdbError("choose one photo folder")
        self.paths_file.write_text(json.dumps({"paths": cleaned}, indent=2), encoding="utf-8")
        return cleaned

    def update_settings(self, payload: dict) -> dict:
        previous = dict(self.settings)
        self.settings = save_settings(self.settings_path, {**self.settings, **payload})
        regroup_keys = (
            "max_distance",
            "max_group_size",
            "always_delete_blurry",
            "blur_threshold",
            "burst_window_seconds",
            "score_gap_min",
            "score_gap_ratio",
        )
        needs_regroup = any(previous.get(key) != self.settings.get(key) for key in regroup_keys)
        if self.photos and needs_regroup:
            photos = list(self.analysis.get("photos") or [])
            apply_blur_threshold(photos, float(self.settings["blur_threshold"]))
            plan = build_plan(
                photos,
                max_distance=int(self.settings["max_distance"]),
                settings=self.settings,
            )
            write_json(self.analysis_path, {"serial": self.analysis.get("serial"), "photos": photos})
            write_json(self.plan_path, plan)
            write_markdown(self.data_dir / "plan.md", plan)
            self.reload_from_disk()
        return self.settings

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
            if (
                inventory.get("serial") == serial
                and inventory.get("files")
                and inventory.get("paths") == self.scan_paths()
            ):
                return inventory
        from phone_photo_cleaner.device import list_images

        paths = self.scan_paths()
        files = list_images(serial, paths)
        inventory = {
            "serial": serial,
            "paths": paths,
            "count": len(files),
            "bytes": sum(int(item["size"]) for item in files),
            "files": files,
        }
        write_json(self.inventory_path, inventory)
        self.batch["inventory_count"] = inventory["count"]
        return inventory

    def start_session(self, size: int = 1000) -> dict:
        self.pending_size = size
        try:
            self.ensure_inventory()
        except AdbError:
            if not device_snapshot(self.serial)["connected"]:
                self.pending_inventory = True
                self._save_job(
                    {
                        "kind": "inventory",
                        "status": "paused",
                        "serial": self.serial,
                        "size": size,
                    }
                )
            raise
        self.pending_inventory = False
        return self.start_next_batch(size)

    def _load_current_batch(self) -> set[str]:
        self.batch_cleaned = False
        if self.batch_path.exists():
            try:
                payload = json.loads(self.batch_path.read_text(encoding="utf-8"))
                paths = [path for path in payload.get("paths", []) if path in self.photos]
                self.batch_cleaned = bool(payload.get("cleaned"))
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

    def _save_current_batch(self, paths: list[str], cleaned: bool = False) -> None:
        self.current_batch = set(paths)
        self.batch_cleaned = cleaned
        self.batch_path.write_text(
            json.dumps({"paths": paths, "cleaned": cleaned}, indent=2),
            encoding="utf-8",
        )

    def _default_selected(self) -> set[str]:
        return set(self.recommended_deletes())

    def recommended_deletes(self) -> list[str]:
        if self.batch_cleaned:
            return []
        paths = []
        for group in self.plan.get("groups", []):
            for item in group.get("members", []):
                remote = item.get("remote_path")
                if (
                    item.get("action") == "delete"
                    and remote
                    and remote in self.current_batch
                    and remote not in self.deleted
                    and not item.get("favorite")
                ):
                    paths.append(remote)
        return paths

    def _load_selected(self) -> set[str]:
        if self.selected_path.exists():
            try:
                payload = json.loads(self.selected_path.read_text(encoding="utf-8"))
                paths = payload.get("selected", [])
                return {path for path in paths if path in self.photos and path not in self.deleted}
            except json.JSONDecodeError:
                pass
        if self.batch_cleaned:
            return set()
        return self._default_selected()

    def _save_selected(self) -> None:
        self.selected_path.write_text(
            json.dumps({"selected": sorted(self.selected)}, indent=2),
            encoding="utf-8",
        )

    def _save_job(self, payload: dict) -> None:
        self.job_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _clear_job(self) -> None:
        if self.job_path.exists():
            self.job_path.unlink()

    def _restore_job(self) -> None:
        if not self.job_path.exists():
            return
        try:
            job = json.loads(self.job_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return
        if job.get("serial") and not self.serial:
            self.serial = str(job["serial"])
        kind = job.get("kind")
        if kind == "delete":
            targets = [path for path in job.get("targets", []) if path not in self.deleted]
            self.pending_delete = targets or None
            self.pending_permanent = bool(job.get("permanent"))
        elif kind == "batch":
            self.pending_batch = list(job.get("files") or []) or None
        elif kind == "inventory":
            self.pending_inventory = True
            self.pending_size = int(job.get("size") or 1000)
        if self.pending_delete or self.pending_batch or self.pending_inventory:
            self.batch["stage"] = "paused"
            self.batch["error"] = "Phone disconnected. Reconnect to continue this job."

    def _load_deleted(self) -> tuple[set[str], dict[str, int]]:
        if not self.deleted_path.exists():
            return set(), {}
        try:
            payload = json.loads(self.deleted_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return set(), {}
        deleted = set(payload.get("deleted", []))
        sizes = {
            str(path): int(size)
            for path, size in (payload.get("sizes") or {}).items()
            if str(path) in deleted
        }
        return deleted, sizes

    def _photo_size(self, remote_path: str) -> int:
        photo = self.photos.get(remote_path) or {}
        if photo.get("size") is not None:
            return int(photo["size"])
        inventory = self._load_json(self.inventory_path, {"files": []})
        for item in inventory.get("files", []):
            if item.get("path") == remote_path and item.get("size") is not None:
                return int(item["size"])
        return int(self.deleted_sizes.get(remote_path) or 0)

    def _backfill_deleted_sizes(self) -> None:
        changed = False
        for path in self.deleted:
            if path in self.deleted_sizes:
                continue
            size = self._photo_size(path)
            if size:
                self.deleted_sizes[path] = size
                changed = True
        if changed or (self.deleted and not self.deleted_path.exists()):
            self._save_deleted()

    def saved_bytes(self) -> int:
        return sum(int(self.deleted_sizes.get(path) or self._photo_size(path)) for path in self.deleted)

    def _save_deleted(self) -> None:
        self.deleted_path.write_text(
            json.dumps(
                {
                    "deleted": sorted(self.deleted),
                    "saved_bytes": self.saved_bytes(),
                    "sizes": {path: self.deleted_sizes[path] for path in sorted(self.deleted_sizes) if path in self.deleted},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _media_keep_paths(self) -> set[str]:
        remaining = {path for path in self.photos if path not in self.deleted}
        keep = {path for path in self.current_batch if path in remaining}
        for group in self.plan.get("groups", []):
            members = [
                member.get("remote_path")
                for member in group.get("members", [])
                if member.get("remote_path") in remaining
            ]
            if any(path in self.current_batch for path in members):
                keep.update(path for path in members if path)
        if self.pending_batch:
            keep.update(str(item.get("path") or "") for item in self.pending_batch)
        keep.discard("")
        return keep

    def cleanup_media(self) -> int:
        if self.batch.get("running") or self.progress.get("running"):
            return 0
        return cleanup_review_media(
            self.cache_dir,
            self.preview_dir,
            self.thumbs_dir,
            list(self.photos.values()),
            self._media_keep_paths(),
        )

    def cache_bytes(self) -> int:
        return media_bytes(self.cache_dir, self.preview_dir, self.thumbs_dir)

    def remaining_photos(self) -> dict[str, dict]:
        return {path: photo for path, photo in self.photos.items() if path not in self.deleted}

    def favorite_paths(self) -> set[str]:
        if not self.serial or not self.device_linked:
            return self._favorites
        if self._favorites_loaded and time.time() - self._favorites_at < 15:
            return self._favorites
        try:
            self._favorites = list_favorite_paths(self.serial)
            self._favorites_at = time.time()
            self._favorites_loaded = True
        except AdbError:
            return self._favorites
        protected = {path for path in self.selected if phone_paths(path) & self._favorites}
        if protected:
            self.selected -= protected
            self._save_selected()
        return self._favorites

    def is_favorite(self, remote_path: str, favorites: set[str] | None = None) -> bool:
        known = self.favorite_paths() if favorites is None else favorites
        return bool(phone_paths(remote_path) & known)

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
                "deleted_count": len(self.deleted),
                "saved_bytes": self.saved_bytes(),
                "cache_bytes": self.cache_bytes(),
                "group_count": 0,
                "selected_count": 0,
                "selected_bytes": 0,
                "groups": [],
                "progress": dict(self.progress),
                "batch": {"running": False, "stage": "", "done": 0, "total": 0, "current": "", "analyzed_count": 0, "inventory_count": 0, "error": ""},
            "device": device,
            "next_batch_available": False,
            "current_batch_count": 0,
            "scan_paths": self.scan_paths(),
            "scan_folders": self.scan_folders(),
            "resume_delete": bool(self.pending_delete),
            "settings": dict(self.settings),
            "auto": dict(self.auto),
        }
        groups = []
        remaining = self.remaining_photos()
        favorites = self.favorite_paths()
        visible_selected = set()
        for group in self.plan["groups"]:
            members = []
            in_current_batch = False
            seen_members: set[str] = set()
            for member in group["members"]:
                remote = member["remote_path"]
                if remote in seen_members or remote in self.deleted or remote not in remaining:
                    continue
                seen_members.add(remote)
                if remote in self.current_batch:
                    in_current_batch = True
                photo = remaining[remote]
                favorite = self.is_favorite(remote, favorites)
                selected = remote in self.selected and not favorite
                if selected:
                    visible_selected.add(remote)
                reasons = list(member.get("reasons") or [])
                action = member["action"]
                if favorite:
                    action = "keep"
                    reasons = ["favorite"]
                members.append(
                    {
                        **member,
                        "action": action,
                        "reasons": reasons,
                        "score_reasons": score_reasons(photo.get("quality") or {}, int(photo.get("size") or member.get("size") or 0)),
                        "favorite": favorite,
                        "selected": selected,
                        "thumb": f"/thumb?path={quote(remote, safe='')}",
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
            "saved_bytes": self.saved_bytes(),
            "cache_bytes": self.cache_bytes(),
            "group_count": len(groups),
            "selected_count": len(self.selected),
            "selected_bytes": selected_bytes,
            "groups": groups,
            "progress": dict(self.progress),
            "batch": dict(self.batch),
            "show_photos": True,
            "device": device,
            "next_batch_available": self._next_batch_available(),
            "settings": dict(self.settings),
            "folder_analyzed_count": self._folder_analyzed_count(),
            "folder_inventory_count": self._inventory_count(),
            "current_batch_count": len(self.current_batch),
            "scan_paths": self.scan_paths(),
            "scan_folders": self.scan_folders(),
            "resume_delete": bool(self.pending_delete),
            "auto": dict(self.auto),
        }

    def _folder_analyzed_count(self) -> int:
        prefixes = tuple(path.rstrip("/") + "/" for path in self.scan_paths())
        return sum(1 for path in self.photos if path.startswith(prefixes))

    def _next_batch_available(self) -> bool:
        inventory_count = self._inventory_count()
        if inventory_count <= 0:
            return bool(self.photos)
        return self._folder_analyzed_count() < inventory_count

    def scan_folders(self) -> list[dict[str, str]]:
        from phone_photo_cleaner.device import scan_folders

        return scan_folders(self.serial)

    def set_selected(self, remote_path: str, selected: bool) -> None:
        if remote_path not in self.photos or remote_path in self.deleted:
            raise KeyError(remote_path)
        if selected and self.is_favorite(remote_path):
            self.selected.discard(remote_path)
            self._save_selected()
            return
        if selected:
            self.selected.add(remote_path)
        else:
            self.selected.discard(remote_path)
        self._save_selected()

    def _ensure_preview(self, remote_path: str) -> Path:
        photo = self.photos[remote_path]
        preview = Path(photo.get("preview_path") or "")
        if preview.name and preview.exists():
            return preview
        local = Path(photo.get("local_path") or "")
        if not local.name:
            local = self.cache_dir / Path(remote_path).name
        if not local.exists() and self.device_status()["connected"]:
            pull_file(self.serial or "", remote_path, local)
        if not preview.name:
            preview = self.preview_dir / f"{local.stem}.jpg"
            photo["preview_path"] = str(preview)
        if local.exists():
            make_preview(local, preview)
        if preview.exists():
            return preview
        raise FileNotFoundError(remote_path)

    def preview_file(self, remote_path: str) -> Path:
        return self._ensure_preview(remote_path)

    def scored_preview_jpeg(self, remote_path: str) -> bytes:
        preview = self.preview_file(remote_path)
        photo = self.photos[remote_path]
        quality_data = photo.get("quality") or {}
        image = resize_for_analysis(load_bgr(preview))
        faces = [FaceScore(**face) for face in quality_data.get("faces") or []]
        stale = int(quality_data.get("score_version") or 0) != SCORE_VERSION
        missing_boxes = bool(quality_data.get("face_count")) and not any(face.w and face.h for face in faces)
        if stale or missing_boxes or not quality_data:
            quality = score_bgr(
                image,
                path=str(preview),
                blur_threshold=float(self.settings.get("blur_threshold") or 60),
            )
        else:
            quality = QualityScore(
                path=str(preview),
                width=int(quality_data.get("width") or image.shape[1]),
                height=int(quality_data.get("height") or image.shape[0]),
                sharpness=float(quality_data.get("sharpness") or 0),
                face_count=int(quality_data.get("face_count") or 0),
                eyes_open_ratio=float(quality_data.get("eyes_open_ratio") or 0),
                face_sharpness=float(quality_data.get("face_sharpness") or 0),
                blurry=bool(quality_data.get("blurry")),
                faces=faces,
            )
        rendered = render_score_preview(image, quality, float(self.settings.get("blur_threshold") or 60))
        ok, encoded = cv2.imencode(".jpg", rendered)
        if not ok:
            raise OSError("could not encode preview")
        return encoded.tobytes()

    def thumb_path(self, remote_path: str) -> Path:
        photo = self.photos[remote_path]
        preview = Path(photo.get("preview_path") or "")
        local = Path(photo.get("local_path") or "")
        stem = preview.stem or local.stem or Path(remote_path).stem
        thumb = self.thumbs_dir / f"{stem}.jpg"
        if thumb.exists() and (not preview.exists() or thumb.stat().st_mtime >= preview.stat().st_mtime):
            return thumb
        source = self._ensure_preview(remote_path)
        with Image.open(source) as image:
            image = image.convert("RGB")
            image.thumbnail((480, 480))
            image.save(thumb, "JPEG", quality=82)
        return thumb

    def start_auto(self) -> dict:
        with self.lock:
            if self.auto["running"] or self.batch["running"] or self.progress["running"]:
                return dict(self.auto)
            if not self.device_status()["connected"]:
                raise AdbError("phone is disconnected")
            self.auto = {
                "running": True,
                "stop": False,
                "stage": "starting",
                "deleted": 0,
                "error": "",
            }
        thread = threading.Thread(target=self._run_auto, daemon=True)
        thread.start()
        return dict(self.auto)

    def stop_auto(self) -> dict:
        with self.lock:
            self.auto["stop"] = True
            if self.auto["running"]:
                self.auto["stage"] = "stopping"
        return dict(self.auto)

    def _wait_until_idle(self) -> None:
        while self.batch["running"] or self.progress["running"]:
            if self.auto["stop"]:
                return
            threading.Event().wait(0.4)

    def _run_auto(self) -> None:
        try:
            while not self.auto["stop"]:
                if not self.device_status()["connected"]:
                    with self.lock:
                        self.auto["running"] = False
                        self.auto["stage"] = "paused"
                        self.auto["error"] = "Phone disconnected. Confirm auto mode again after reconnecting."
                    return
                targets = self.recommended_deletes()
                if targets:
                    with self.lock:
                        self.auto["stage"] = "trashing"
                    self.start_apply(targets)
                    self._wait_until_idle()
                    if self.pending_delete or self.progress.get("errors"):
                        with self.lock:
                            self.auto["running"] = False
                            self.auto["stage"] = "paused" if self.pending_delete else "error"
                            self.auto["error"] = "Auto mode stopped before the batch finished."
                        return
                    with self.lock:
                        self.auto["deleted"] += len(self.progress.get("deleted") or [])
                if self.auto["stop"]:
                    break
                if not self._next_batch_available():
                    break
                with self.lock:
                    self.auto["stage"] = "loading"
                self.start_next_batch()
                self._wait_until_idle()
                if self.batch.get("stage") in {"error", "paused"}:
                    with self.lock:
                        self.auto["running"] = False
                        self.auto["stage"] = self.batch.get("stage") or "error"
                        self.auto["error"] = self.batch.get("error") or "Auto mode stopped during the next batch."
                    return
            with self.lock:
                self.auto["running"] = False
                self.auto["stage"] = "stopped" if self.auto["stop"] else "done"
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.auto["running"] = False
                self.auto["stage"] = "error"
                self.auto["error"] = str(exc)

    def start_apply(self, targets: list[str] | None = None) -> dict:
        with self.lock:
            if self.progress["running"]:
                return dict(self.progress)
            if not self.device_status()["connected"]:
                raise AdbError("phone is disconnected")
            resume_permanent = self.pending_permanent if targets is None and self.pending_delete else None
            if targets is None and self.pending_delete:
                targets = list(self.pending_delete)
            self.pending_delete = None
            self.pending_permanent = False
            targets = sorted(
                path
                for path in (targets or [path for path in self.selected if path not in self.deleted])
                if not self.is_favorite(path)
            )
            permanent = bool(self.settings.get("delete_permanently")) if resume_permanent is None else resume_permanent
            self._save_job(
                {
                    "kind": "delete",
                    "status": "running",
                    "serial": self.serial,
                    "targets": targets,
                    "permanent": permanent,
                }
            )
            self._delete_stop.clear()
            self.progress = {
                "running": True,
                "paused": False,
                "done": 0,
                "total": len(targets),
                "current": "",
                "deleted": [],
                "errors": [],
            }
        thread = threading.Thread(target=self._apply_targets, args=(targets, permanent), daemon=True)
        thread.start()
        return dict(self.progress)

    def pause_apply(self) -> dict:
        with self.lock:
            if self.progress.get("running"):
                self.progress["current"] = "Pausing"
                self._delete_stop.set()
            return dict(self.progress)

    def _apply_targets(self, targets: list[str], permanent: bool = False) -> None:
        try:
            serial = require_device(self.serial)
        except AdbError as exc:
            with self.lock:
                self.pending_delete = list(targets)
                self.pending_permanent = permanent
                self._save_job(
                    {
                        "kind": "delete",
                        "status": "paused",
                        "serial": self.serial,
                        "targets": targets,
                        "permanent": permanent,
                    }
                )
                self.progress["running"] = False
                self.progress["errors"] = [{"path": "", "error": str(exc)}]
            return

        deleted: list[str] = []
        errors: list[dict] = []
        if not device_snapshot(serial)["connected"]:
            with self.lock:
                self.pending_delete = list(targets)
                self.pending_permanent = permanent
                self._save_job(
                    {
                        "kind": "delete",
                        "status": "paused",
                        "serial": serial,
                        "targets": list(targets),
                        "permanent": permanent,
                    }
                )
                self.progress["running"] = False
                self.progress["current"] = ""
                self.progress["errors"] = [{"path": targets[0] if targets else "", "error": "phone disconnected"}]
            return
        with self.lock:
            self.progress["current"] = "Checking photos"

        def on_progress(done: int, total: int, current: str = "") -> None:
            with self.lock:
                self.progress["done"] = done
                if total:
                    self.progress["total"] = total
                self.progress["current"] = current

        try:
            deleted, errors = trash_files(
                serial,
                targets,
                on_progress=on_progress,
                permanent=permanent,
                should_stop=self._delete_stop.is_set,
            )
        except AdbError as exc:
            if not device_snapshot(serial)["connected"]:
                with self.lock:
                    self.pending_delete = list(targets)
                    self.pending_permanent = permanent
                    self._save_job(
                        {
                            "kind": "delete",
                            "status": "paused",
                            "serial": serial,
                            "targets": list(targets),
                            "permanent": permanent,
                        }
                    )
                    self.progress["running"] = False
                    self.progress["paused"] = True
                    self.progress["current"] = ""
                    self.progress["errors"] = [{"path": targets[0] if targets else "", "error": "phone disconnected"}]
                return
            deleted, errors = [], [{"path": path, "error": str(exc)} for path in targets]
        stopped = self._delete_stop.is_set()
        remaining = [path for path in targets if path not in set(deleted)]
        with self.lock:
            self.progress["done"] = len(deleted) if stopped else len(targets)
            self.progress["deleted"] = list(deleted)
            self.progress["errors"] = list(errors)
            self.deleted.update(deleted)
            for path in deleted:
                self.selected.discard(path)
                size = self._photo_size(path)
                if size:
                    self.deleted_sizes[path] = size
            self._save_deleted()
            self._save_selected()
            if stopped and remaining:
                self.pending_delete = remaining
                self.pending_permanent = permanent
                self._save_job(
                    {
                        "kind": "delete",
                        "status": "paused",
                        "serial": serial,
                        "targets": remaining,
                        "permanent": permanent,
                    }
                )
                self.progress["running"] = False
                self.progress["paused"] = True
                self.progress["current"] = ""
                return
            self._save_current_batch(sorted(self.current_batch), cleaned=True)
            self._clear_job()
            self.progress["running"] = False
            self.progress["paused"] = False
            self.progress["current"] = ""
            self.cleanup_media()

    def reload_from_disk(self) -> None:
        self.plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.analysis = json.loads(self.analysis_path.read_text(encoding="utf-8"))
        self.photos = {item["remote_path"]: item for item in self.analysis["photos"]}
        self.current_batch = self._load_current_batch()
        self.selected = self._load_selected() if self.batch_cleaned else self._default_selected()
        self._save_selected()
        self.batch["analyzed_count"] = len(self.photos)
        self.batch["inventory_count"] = self._inventory_count()

    def start_next_batch(self, size: int | None = None, files: list[dict] | None = None) -> dict:
        size = int(size or self.settings.get("batch_size") or 1000)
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
            self._save_job(
                {
                    "kind": "batch",
                    "status": "running",
                    "serial": self.serial,
                    "files": take,
                }
            )
            self.batch = {
                "running": True,
                "stage": "starting",
                "done": 0,
                "total": len(take),
                "current": "",
                "analyzed_count": len(self.photos),
                "inventory_count": int(inventory.get("count", 0)),
                "error": "",
                "steps": self._empty_steps(),
                "live": None,
                "pulled": [],
            }
        thread = threading.Thread(target=self._run_batch, args=(take,), daemon=True)
        thread.start()
        return dict(self.batch)

    def _publish_pulled(self, remote: str) -> None:
        preview = self.preview_dir / f"{Path(remote).stem}.jpg"
        if not preview.exists():
            return
        card = {"name": Path(remote).name, "stamp": time.time()}
        with self.lock:
            pulled = [item for item in self.batch.get("pulled") or [] if item.get("name") != card["name"]]
            pulled.append(card)
            self.batch["pulled"] = pulled

    def pull_card_path(self, name: str) -> Path:
        safe = Path(name).name
        pulled = {item.get("name") for item in self.batch.get("pulled") or []}
        live_name = (self.batch.get("live") or {}).get("name")
        in_batch = any(Path(path).name == safe for path in self.current_batch)
        if safe not in pulled and safe != live_name and not in_batch:
            raise FileNotFoundError(safe)
        preview = self.preview_dir / f"{Path(safe).stem}.jpg"
        if preview.exists():
            return preview
        source = self.preview_dir / f"{Path(safe).stem}.source.jpg"
        if source.exists():
            return source
        raise FileNotFoundError(safe)

    def _publish_live_score(self, photo: dict) -> None:
        preview = Path(photo.get("preview_path") or "")
        if not preview.exists():
            return
        quality_data = photo.get("quality") or {}
        faces = [FaceScore(**face) for face in quality_data.get("faces") or []]
        quality = QualityScore(
            path=str(preview),
            width=int(quality_data.get("width") or 0),
            height=int(quality_data.get("height") or 0),
            sharpness=float(quality_data.get("sharpness") or 0),
            face_count=int(quality_data.get("face_count") or 0),
            eyes_open_ratio=float(quality_data.get("eyes_open_ratio") or 0),
            face_sharpness=float(quality_data.get("face_sharpness") or 0),
            blurry=bool(quality_data.get("blurry")),
            faces=faces,
        )
        image = resize_for_analysis(load_bgr(preview))
        rendered = render_score_preview(image, quality, float(self.settings.get("blur_threshold") or 60))
        cv2.imwrite(str(self.live_score_path), rendered)
        live = {
            "name": Path(photo.get("remote_path") or preview.name).name,
            "sharpness": round(quality.face_sharpness if quality.face_count else quality.sharpness, 1),
            "face_count": quality.face_count,
            "eyes_open_ratio": round(quality.eyes_open_ratio, 2),
            "blurry": quality.blurry,
            "stamp": time.time(),
        }
        with self.lock:
            self.batch["live"] = live
            scored_name = live["name"]
            self.batch["pulled"] = [
                item for item in self.batch.get("pulled") or [] if item.get("name") != scored_name
            ]

    def _run_batch(self, files: list[dict]) -> None:
        def on_progress(stage: str, done: int, total: int, current: str = "") -> None:
            with self.lock:
                self.batch["stage"] = stage
                self.batch["done"] = done
                self.batch["total"] = total
                self.batch["current"] = current
                steps = self.batch.setdefault("steps", self._empty_steps())
                if stage in steps:
                    steps[stage] = {
                        "done": done,
                        "total": total,
                        "status": "done" if total and done >= total else "active",
                    }
                if stage == "preparing" and total and done >= total:
                    steps["preparing"]["status"] = "done"
                if stage == "grouping":
                    for earlier in ("preparing", "pulling", "scoring"):
                        earlier_total = steps[earlier]["total"] or 1
                        steps[earlier] = {"done": earlier_total, "total": earlier_total, "status": "done"}
            if stage == "pulling" and current:
                self._publish_pulled(current)

        try:
            serial = require_device(self.serial)
            existing = list(self.analysis["photos"])

            def checkpoint(fresh_so_far: list[dict]) -> None:
                merged_now = {item["remote_path"]: item for item in existing}
                for item in fresh_so_far:
                    merged_now[item["remote_path"]] = item
                photos_now = sorted(merged_now.values(), key=lambda item: item["remote_path"])
                write_json(self.analysis_path, {"serial": serial, "photos": photos_now})
                self.analysis = {"serial": serial, "photos": photos_now}
                self.photos = {item["remote_path"]: item for item in photos_now}

            fresh = analyze_files(
                serial,
                files,
                cache=self.cache_dir,
                preview_dir=self.preview_dir,
                analysis_path=self.analysis_path,
                progress_cb=on_progress,
                thumbs_dir=self.thumbs_dir,
                checkpoint_cb=checkpoint,
                scored_cb=self._publish_live_score,
                pulled_cb=self._publish_pulled,
            )
            merged = {item["remote_path"]: item for item in existing}
            for item in fresh:
                merged[item["remote_path"]] = item
            photos = sorted(merged.values(), key=lambda item: item["remote_path"])
            mark_favorites(photos, list_favorite_paths(serial))
            mark_favorites(fresh, list_favorite_paths(serial))
            on_progress("grouping", 0, len(fresh))

            def on_group(done: int, total: int) -> None:
                on_progress("grouping", done, total)

            plan = build_incremental_plan(
                existing,
                fresh,
                self.plan,
                progress_cb=on_group,
                settings=self.settings,
            )
            write_json(self.analysis_path, {"serial": serial, "photos": photos})
            write_json(self.plan_path, plan)
            write_markdown(self.data_dir / "plan.md", plan)
            self._save_current_batch([item["path"] for item in files])
            with self.lock:
                self.reload_from_disk()
                self._clear_job()
                self.batch["running"] = False
                self.cleanup_media()
                self.batch["stage"] = "done"
                self.batch["done"] = len(files)
                self.batch["total"] = len(files)
                self.batch["current"] = ""
                for step in self.batch.get("steps", {}).values():
                    total = step.get("total") or 1
                    step.update({"done": total, "total": total, "status": "done"})
        except Exception as exc:  # noqa: BLE001
            disconnected = not device_snapshot(self.serial)["connected"]
            with self.lock:
                self.batch["running"] = False
                if disconnected:
                    self.pending_batch = files
                    self._save_job(
                        {
                            "kind": "batch",
                            "status": "paused",
                            "serial": self.serial,
                            "files": files,
                        }
                    )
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
                relative = Path(parsed.path[len("/web/"):])
                file_path = (WEB_DIR / relative).resolve()
                if WEB_DIR.resolve() not in file_path.parents and file_path != WEB_DIR.resolve():
                    self._json(404, {"error": "not found"})
                    return
                if not file_path.is_file():
                    self._json(404, {"error": "not found"})
                    return
                content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                if file_path.suffix == ".js":
                    content_type = "text/javascript; charset=utf-8"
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
            if parsed.path == "/pull-card":
                name = parse_qs(parsed.query).get("name", [""])[0]
                try:
                    image = state.pull_card_path(name)
                    self._send(200, image.read_bytes(), "image/jpeg")
                except (FileNotFoundError, OSError):
                    self._json(404, {"error": "preview unavailable"})
                return
            if parsed.path == "/live-score":
                if not state.live_score_path.exists():
                    self._json(404, {"error": "no live preview"})
                    return
                self._send(200, state.live_score_path.read_bytes(), "image/jpeg")
                return
            if parsed.path == "/preview-score":
                remote = parse_qs(parsed.query).get("path", [""])[0]
                if remote not in state.photos:
                    self._json(404, {"error": "unknown photo"})
                    return
                try:
                    self._send(200, state.scored_preview_jpeg(remote), "image/jpeg")
                except (FileNotFoundError, OSError, AdbError, ValueError, cv2.error):
                    self._json(404, {"error": "preview unavailable"})
                return
            if parsed.path in {"/thumb", "/preview"}:
                remote = parse_qs(parsed.query).get("path", [""])[0]
                if remote not in state.photos:
                    self._json(404, {"error": "unknown photo"})
                    return
                try:
                    image = state.preview_file(remote) if parsed.path == "/preview" else state.thumb_path(remote)
                    self._send(200, image.read_bytes(), "image/jpeg")
                except (FileNotFoundError, OSError, AdbError):
                    self._json(404, {"error": "preview unavailable"})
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
            if parsed.path == "/api/auto":
                if not payload.get("confirm"):
                    self._json(400, {"error": "confirm required"})
                    return
                try:
                    auto = state.start_auto()
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, auto)
                return
            if parsed.path == "/api/auto/stop":
                self._json(200, state.stop_auto())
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
            if parsed.path == "/api/apply/pause":
                self._json(200, state.pause_apply())
                return
            if parsed.path == "/api/start":
                size = int(payload.get("size") or state.settings.get("batch_size") or 1000)
                try:
                    batch = state.start_session(size)
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, batch)
                return
            if parsed.path == "/api/next-batch":
                size = int(payload.get("size") or state.settings.get("batch_size") or 1000)
                try:
                    batch = state.start_next_batch(size)
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, batch)
                return
            if parsed.path == "/api/settings":
                try:
                    settings = state.update_settings(payload)
                except Exception as exc:  # noqa: BLE001
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, {"settings": settings, "plan": state.payload()})
                return
            if parsed.path == "/api/paths":
                try:
                    paths = state.set_scan_paths(list(payload.get("paths") or []))
                except AdbError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(200, {"paths": paths})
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

    def refresh_stale_scores() -> None:
        try:
            photos = list(state.analysis.get("photos") or [])
            rescored = rescore_stale_photos(photos, blur_threshold=float(state.settings["blur_threshold"]))
            if not rescored:
                return
            plan = build_plan(
                photos,
                max_distance=int(state.settings["max_distance"]),
                settings=state.settings,
            )
            with state.lock:
                if state.batch["running"] or state.progress["running"]:
                    return
                write_json(state.analysis_path, {"serial": state.analysis.get("serial"), "photos": photos})
                write_json(state.plan_path, plan)
                write_markdown(state.data_dir / "plan.md", plan)
                state.reload_from_disk()
            print(f"Rescored {rescored} photos with the current face checks")
        except Exception as exc:  # noqa: BLE001
            print(f"Could not rescore photos: {exc}")

    threading.Thread(target=refresh_stale_scores, daemon=True).start()
    if state.device_linked and (state.pending_batch or state.pending_inventory):
        state._resume_pending()
    elif state.pending_delete:
        state._resume_pending()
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
