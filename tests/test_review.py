import json
import threading
import time
from pathlib import Path

from phone_photo_cleaner.review import ReviewState


def test_missing_inventory_still_allows_the_next_batch(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    photo = {
        "remote_path": "/sdcard/DCIM/Camera/a.jpg",
        "local_path": str(tmp_path / "a.jpg"),
        "size": 10,
    }
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": [photo]}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps({"photo_count": 1, "group_count": 0, "groups": [], "delete_candidates": []}),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    assert state.payload()["next_batch_available"] is True


def test_pull_card_serves_only_a_recently_pulled_preview(tmp_path: Path):
    state = ReviewState(tmp_path)
    preview_dir = tmp_path / "previews"
    preview_dir.mkdir(exist_ok=True)
    preview = preview_dir / "IMG_1.jpg"
    preview.write_bytes(b"jpeg")
    state.batch["pulled"] = [{"name": "IMG_1.jpg", "stamp": 1}]
    assert state.pull_card_path("IMG_1.jpg") == preview
    state.batch["live"] = {"name": "IMG_1.jpg"}
    state.batch["pulled"] = [item for item in state.batch["pulled"] if item["name"] != "IMG_1.jpg"]
    assert state.batch["pulled"] == []
    state.current_batch = {"/sdcard/DCIM/Camera/IMG_1.jpg"}
    assert state.pull_card_path("IMG_1.jpg") == preview
    try:
        state.pull_card_path("other.jpg")
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("unknown pull card should be rejected")


def test_scan_paths_accept_only_one_folder(tmp_path: Path):
    state = ReviewState(tmp_path)
    assert state.set_scan_paths(["/sdcard/DCIM/Camera"]) == ["/sdcard/DCIM/Camera"]
    try:
        state.set_scan_paths(["/sdcard/DCIM/Camera", "/sdcard/DCIM/Screenshots"])
    except Exception as exc:
        assert "one photo folder" in str(exc)
    else:
        raise AssertionError("multiple folders should be rejected")


def test_recommended_deletes_skip_review_and_favorites(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    photos = [
        {"remote_path": "/sdcard/DCIM/Camera/keep.jpg", "local_path": "", "size": 10},
        {"remote_path": "/sdcard/DCIM/Camera/drop.jpg", "local_path": "", "size": 10},
        {"remote_path": "/sdcard/DCIM/Camera/review.jpg", "local_path": "", "size": 10},
        {"remote_path": "/sdcard/DCIM/Camera/fav.jpg", "local_path": "", "size": 10},
    ]
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": photos}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps(
            {
                "photo_count": 4,
                "group_count": 1,
                "groups": [
                    {
                        "group_id": 1,
                        "members": [
                            {"remote_path": "/sdcard/DCIM/Camera/keep.jpg", "action": "keep"},
                            {"remote_path": "/sdcard/DCIM/Camera/drop.jpg", "action": "delete"},
                            {"remote_path": "/sdcard/DCIM/Camera/review.jpg", "action": "review"},
                            {"remote_path": "/sdcard/DCIM/Camera/fav.jpg", "action": "delete", "favorite": True},
                        ],
                    }
                ],
                "delete_candidates": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "current_batch.json").write_text(
        json.dumps({"paths": [photo["remote_path"] for photo in photos]}),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    assert state.recommended_deletes() == ["/sdcard/DCIM/Camera/drop.jpg"]


def test_review_reconnects_the_saved_phone_without_a_click(tmp_path: Path, monkeypatch):
    present = {"value": False}

    def snapshot(serial=None):
        devices = [{"serial": "abc", "state": "device", "model": "Phone"}] if present["value"] else []
        return {
            "connected": bool(present["value"] and (serial in (None, "abc"))),
            "serial": serial or "abc",
            "devices": devices,
            "error": "",
        }

    monkeypatch.setattr("phone_photo_cleaner.review.device_snapshot", snapshot)
    (tmp_path / "device.json").write_text(json.dumps({"serial": "abc"}), encoding="utf-8")
    state = ReviewState(tmp_path, serial="abc")
    assert state.device_status()["connected"] is False
    present["value"] = True
    status = state.device_status()
    assert status["connected"] is True
    assert status["serial"] == "abc"


def test_review_opens_without_prior_analysis(tmp_path: Path):
    state = ReviewState(tmp_path)
    payload = state.payload()
    assert payload["photo_count"] == 0
    assert payload["groups"] == []
    assert "device" in payload


def test_review_restores_a_paused_delete_job(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": False, "serial": serial, "devices": [], "error": ""},
    )
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "kind": "delete",
                "status": "paused",
                "serial": "abc",
                "targets": ["/sdcard/DCIM/Camera/a.jpg"],
            }
        ),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    assert state.pending_delete == ["/sdcard/DCIM/Camera/a.jpg"]
    assert state.device_status()["paused"]
    assert state.device_status()["pending"] == "delete"
    state._resume_pending()
    assert state.pending_delete == ["/sdcard/DCIM/Camera/a.jpg"]
    assert state.progress["running"] is False


def test_review_restores_saved_selection(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    photo = {
        "remote_path": "/sdcard/DCIM/Camera/a.jpg",
        "local_path": str(tmp_path / "a.jpg"),
        "size": 10,
    }
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": [photo]}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps({"photo_count": 1, "group_count": 0, "groups": [], "delete_candidates": []}),
        encoding="utf-8",
    )
    (tmp_path / "selected.json").write_text(
        json.dumps({"selected": ["/sdcard/DCIM/Camera/a.jpg"]}),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    assert state.selected == {"/sdcard/DCIM/Camera/a.jpg"}


def test_review_tracks_saved_space_and_cleans_old_batch_files(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    current = tmp_path / "previews" / "now.jpg"
    old = tmp_path / "previews" / "old.jpg"
    current.parent.mkdir()
    (tmp_path / "thumbs").mkdir()
    (tmp_path / "cache").mkdir()
    current.write_bytes(b"now")
    old.write_bytes(b"old-preview")
    (tmp_path / "thumbs" / "now.jpg").write_bytes(b"thumb")
    (tmp_path / "thumbs" / "old.jpg").write_bytes(b"old-thumb")
    (tmp_path / "previews" / "old.framing.npz").write_bytes(b"frame")
    photos = [
        {
            "remote_path": "/sdcard/DCIM/Camera/now.jpg",
            "local_path": str(tmp_path / "cache" / "now.jpg"),
            "preview_path": str(current),
            "size": 100,
        },
        {
            "remote_path": "/sdcard/DCIM/Camera/old.jpg",
            "local_path": str(tmp_path / "cache" / "old.jpg"),
            "preview_path": str(old),
            "framing_path": str(tmp_path / "previews" / "old.framing.npz"),
            "size": 2500,
        },
    ]
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": photos}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps(
            {
                "photo_count": 2,
                "group_count": 1,
                "groups": [
                    {
                        "members": [
                            {"remote_path": "/sdcard/DCIM/Camera/now.jpg", "action": "keep", "reasons": [], "score": 1},
                        ]
                    }
                ],
                "delete_candidates": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "current_batch.json").write_text(
        json.dumps({"paths": ["/sdcard/DCIM/Camera/now.jpg"]}),
        encoding="utf-8",
    )
    (tmp_path / "deleted.json").write_text(
        json.dumps({"deleted": ["/sdcard/DCIM/Camera/old.jpg"]}),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    payload = state.payload()
    assert payload["deleted_count"] == 1
    assert payload["saved_bytes"] == 2500
    assert current.exists()
    assert not old.exists()
    assert (tmp_path / "previews" / "old.framing.npz").exists()
    saved = json.loads((tmp_path / "deleted.json").read_text(encoding="utf-8"))
    assert saved["saved_bytes"] == 2500


def test_apply_reports_trash_progress_before_finishing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    monkeypatch.setattr("phone_photo_cleaner.review.require_device", lambda serial=None: serial or "abc")
    monkeypatch.setattr("phone_photo_cleaner.review.list_favorite_paths", lambda serial: set())
    started = threading.Event()
    release = threading.Event()
    targets = ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"]

    def fake_trash(serial, remote_paths, on_progress=None, permanent=False, should_stop=None):
        if on_progress:
            on_progress(0, len(remote_paths), "Checking photos")
            on_progress(1, len(remote_paths), remote_paths[0])
        started.set()
        release.wait(2)
        if on_progress:
            on_progress(len(remote_paths), len(remote_paths), "")
        return list(remote_paths), []

    monkeypatch.setattr("phone_photo_cleaner.review.trash_files", fake_trash)
    state = ReviewState(tmp_path, serial="abc")
    state.start_apply(targets)
    assert started.wait(2)
    assert state.progress["running"] is True
    assert state.progress["done"] == 1
    assert state.progress["total"] == 2
    release.set()
    deadline = time.time() + 2
    while state.progress["running"] and time.time() < deadline:
        time.sleep(0.01)
    assert state.progress["running"] is False
    assert state.progress["done"] == 2
    assert state.progress["deleted"] == targets


def test_pause_apply_keeps_remaining_photos_for_resume(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    monkeypatch.setattr("phone_photo_cleaner.review.require_device", lambda serial=None: serial or "abc")
    monkeypatch.setattr("phone_photo_cleaner.review.list_favorite_paths", lambda serial: set())
    started = threading.Event()
    targets = ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"]

    def fake_trash(serial, remote_paths, on_progress=None, permanent=False, should_stop=None):
        if on_progress:
            on_progress(1, len(remote_paths), remote_paths[0])
        started.set()
        deadline = time.time() + 2
        while time.time() < deadline and not (should_stop and should_stop()):
            time.sleep(0.01)
        return [remote_paths[0]], []

    monkeypatch.setattr("phone_photo_cleaner.review.trash_files", fake_trash)
    state = ReviewState(tmp_path, serial="abc")
    state.start_apply(targets)
    assert started.wait(2)
    state.pause_apply()
    deadline = time.time() + 2
    while state.progress["running"] and time.time() < deadline:
        time.sleep(0.01)
    assert state.progress["running"] is False
    assert state.progress["paused"] is True
    assert state.progress["deleted"] == [targets[0]]
    assert state.pending_delete == [targets[1]]
    assert targets[0] in state.deleted
    assert targets[1] not in state.deleted


def test_cleaned_batch_does_not_schedule_another_delete_wave(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    photos = [
        {
            "remote_path": "/sdcard/DCIM/Camera/keep.jpg",
            "local_path": str(tmp_path / "keep.jpg"),
            "size": 10,
        },
        {
            "remote_path": "/sdcard/DCIM/Camera/drop.jpg",
            "local_path": str(tmp_path / "drop.jpg"),
            "size": 10,
        },
    ]
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": photos}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps(
            {
                "photo_count": 2,
                "group_count": 1,
                "groups": [
                    {
                        "group_id": 1,
                        "original_size": 2,
                        "members": [
                            {"remote_path": "/sdcard/DCIM/Camera/keep.jpg", "action": "keep", "reasons": [], "score": 2},
                            {"remote_path": "/sdcard/DCIM/Camera/drop.jpg", "action": "delete", "reasons": [], "score": 1},
                        ],
                    }
                ],
                "delete_candidates": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "current_batch.json").write_text(
        json.dumps({"paths": [photo["remote_path"] for photo in photos], "cleaned": True}),
        encoding="utf-8",
    )
    (tmp_path / "deleted.json").write_text(json.dumps({"deleted": []}), encoding="utf-8")
    state = ReviewState(tmp_path, serial="abc")
    assert state.batch_cleaned is True
    assert state.recommended_deletes() == []
    assert state.selected == set()


def test_missing_thumb_is_rebuilt_from_the_preview(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.review.device_snapshot",
        lambda serial=None: {"connected": True, "serial": serial or "abc", "devices": [], "error": ""},
    )
    preview = tmp_path / "previews" / "shot.jpg"
    preview.parent.mkdir()
    from PIL import Image

    Image.new("RGB", (40, 60), "red").save(preview, "JPEG")
    photo = {
        "remote_path": "/sdcard/DCIM/Camera/shot.jpg",
        "local_path": str(tmp_path / "cache" / "shot.jpg"),
        "preview_path": str(preview),
        "size": 10,
    }
    (tmp_path / "analysis.json").write_text(json.dumps({"serial": "abc", "photos": [photo]}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps({"photo_count": 1, "group_count": 0, "groups": [], "delete_candidates": []}),
        encoding="utf-8",
    )
    state = ReviewState(tmp_path, serial="abc")
    thumb = state.thumb_path("/sdcard/DCIM/Camera/shot.jpg")
    assert thumb.exists()
    assert thumb.parent == tmp_path / "thumbs"
