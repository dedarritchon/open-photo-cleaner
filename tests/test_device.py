from phone_photo_cleaner.adb import AdbError, delete_file, device_display_name, device_snapshot


def test_device_snapshot_detects_disconnect(monkeypatch):
    monkeypatch.setattr(
        "phone_photo_cleaner.adb.list_devices",
        lambda: [{"serial": "abc", "state": "device", "model": "phone", "display_name": "Pixel 8"}],
    )
    connected = device_snapshot("abc")
    assert connected["connected"]
    missing = device_snapshot("other")
    assert not missing["connected"]
    assert missing["devices"][0]["serial"] == "abc"


def test_device_display_name_prefers_market_name(monkeypatch):
    monkeypatch.setattr("phone_photo_cleaner.adb._DISPLAY_NAMES", {})
    monkeypatch.setattr(
        "phone_photo_cleaner.adb._prop",
        lambda serial, name: {
            "ro.product.marketname": "Xiaomi 15 Ultra",
            "ro.product.brand": "Xiaomi",
            "ro.product.model": "TESTMODEL",
        }.get(name, ""),
    )
    assert device_display_name("abc", "TESTMODEL") == "Xiaomi 15 Ultra"


def test_delete_file_fails_if_the_photo_is_still_on_the_phone(monkeypatch):
    calls = []

    def fake_run(args, serial=None, timeout=120):
        calls.append(args)
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return ""
        if args and args[0] == "shell" and "content query" in args[1]:
            return "Row: 0 _id=42, _data=/storage/emulated/0/DCIM/Camera/shot.jpg, _display_name=shot.jpg"
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            return "/sdcard/DCIM/Camera/shot.jpg"
        return ""

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    try:
        delete_file("abc", "/sdcard/DCIM/Camera/shot.jpg")
    except AdbError as exc:
        assert "still visible" in str(exc)
    else:
        raise AssertionError("delete_file should fail when the photo remains")
    assert any(
        call[0] == "shell" and "content://media/external/file/42" in call[1] and "is_trashed:i:1" in call[1]
        for call in calls
    )


def test_trash_files_looks_up_and_trashes_a_batch(monkeypatch):
    calls = []

    remaining_checks = {"count": 0}

    def fake_run(args, serial=None, timeout=120):
        calls.append(args)
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            remaining_checks["count"] += 1
            if remaining_checks["count"] == 1:
                return "/sdcard/DCIM/Camera/a.jpg\n/sdcard/DCIM/Camera/b.jpg"
            return ""
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return ""
        if args and args[0] == "shell" and "content query" in args[1]:
            return "\n".join(
                [
                    "Row: 0 _id=42, _data=/storage/emulated/0/DCIM/Camera/a.jpg, _display_name=a.jpg",
                    "Row: 1 _id=43, _data=/storage/emulated/0/DCIM/Camera/b.jpg, _display_name=b.jpg",
                ]
            )
        return ""

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files(
        "abc",
        ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"],
    )
    assert deleted == ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"]
    assert errors == []
    queries = [call for call in calls if call[0] == "shell" and "_display_name IN" in call[1]]
    updates = [call for call in calls if call[0] == "shell" and "is_trashed:i:1" in call[1]]
    assert len(queries) == 1
    assert len(updates) == 1
    assert "file/42" in updates[0][1] and "file/43" in updates[0][1]


def test_trash_files_treats_an_already_missing_photo_as_done(monkeypatch):
    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return ""
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            return ""
        raise AssertionError(f"unexpected adb call: {args}")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files("abc", ["/sdcard/DCIM/Camera/gone.jpg"])
    assert deleted == ["/sdcard/DCIM/Camera/gone.jpg"]
    assert errors == []


def test_trash_files_skips_favorite_photos(monkeypatch):
    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return "Row: 0 _data=/storage/emulated/0/DCIM/Camera/fav.jpg, is_favorite=1"
        raise AssertionError(f"favorite photo should not be trashed: {args}")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files("abc", ["/sdcard/DCIM/Camera/fav.jpg"])
    assert deleted == []
    assert errors == []
