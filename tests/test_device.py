from phone_photo_cleaner.adb import device_snapshot


def test_device_snapshot_detects_disconnect(monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.adb.list_devices",
        lambda: [{"serial": "abc", "state": "device", "model": "phone"}],
    )
    connected = device_snapshot("abc")
    assert connected["connected"]
    missing = device_snapshot("other")
    assert not missing["connected"]
    assert missing["devices"][0]["serial"] == "abc"
