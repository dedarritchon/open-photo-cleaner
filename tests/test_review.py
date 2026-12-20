import json
from pathlib import Path

from phone_photo_cleaner.review import ReviewState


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
