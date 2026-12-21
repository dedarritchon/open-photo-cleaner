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
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return ""
        if args and args[0] == "shell" and "content query" in args[1]:
            return "Row: 0 _id=42, _data=/storage/emulated/0/DCIM/Camera/shot.jpg, _display_name=shot.jpg"
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            return "/sdcard/DCIM/Camera/shot.jpg"
        return ""

    def fake_stream(args, serial=None, timeout=120, on_line=None):
        calls.append(args)
        if on_line:
            on_line("42 1")
        return "42 1\n"

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb_stream", fake_stream)
    try:
        delete_file("abc", "/sdcard/DCIM/Camera/shot.jpg")
    except AdbError as exc:
        assert "still visible" in str(exc)
    else:
        raise AssertionError("delete_file should fail when the photo remains")
    assert any(
        (call[0] == "shell" and "TrashHelper" in " ".join(call))
        or (call[0] == "shell" and "content://media/external/file/42" in call[1] and "is_trashed:i:1" in call[1])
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
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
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

    def fake_stream(args, serial=None, timeout=120, on_line=None):
        calls.append(args)
        if on_line:
            on_line("42 1")
            on_line("43 1")
        return "42 1\n43 1\n"

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb_stream", fake_stream)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files(
        "abc",
        ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"],
    )
    assert deleted == ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"]
    assert errors == []
    queries = [call for call in calls if call[0] == "shell" and "_display_name IN" in call[1]]
    helper = [call for call in calls if call[0] == "shell" and "TrashHelper" in " ".join(call)]
    updates = [call for call in calls if call[0] == "shell" and "is_trashed:i:1" in call[1]]
    assert len(queries) == 1
    assert helper or (len(updates) == 1 and "file/42" in updates[0][1] and "file/43" in updates[0][1])


def test_permanent_delete_uses_the_helper_delete_mode(monkeypatch):
    calls = []
    remaining_checks = {"count": 0}

    def fake_run(args, serial=None, timeout=120):
        calls.append(args)
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            remaining_checks["count"] += 1
            if remaining_checks["count"] == 1:
                return "/sdcard/DCIM/Camera/a.jpg"
            return ""
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return ""
        if args and args[0] == "shell" and "content query" in args[1]:
            return "Row: 0 _id=42, _data=/storage/emulated/0/DCIM/Camera/a.jpg, _display_name=a.jpg"
        return ""

    def fake_stream(args, serial=None, timeout=120, on_line=None):
        calls.append(args)
        if on_line:
            on_line("42 1")
        return "42 1\n"

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb_stream", fake_stream)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files("abc", ["/sdcard/DCIM/Camera/a.jpg"], permanent=True)
    assert deleted == ["/sdcard/DCIM/Camera/a.jpg"]
    assert errors == []
    deletes = [call for call in calls if call[0] == "shell" and "content delete" in call[1] and "file/42" in call[1]]
    assert deletes
    assert any(call[0] == "shell" and "rm -f " in call[1] for call in calls)


def test_trash_files_reports_progress_while_the_helper_runs(monkeypatch):
    remaining_checks = {"count": 0}
    progress = []

    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and "if [ -f " in args[1]:
            remaining_checks["count"] += 1
            if remaining_checks["count"] == 1:
                return "/sdcard/DCIM/Camera/a.jpg\n/sdcard/DCIM/Camera/b.jpg"
            return ""
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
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

    def fake_stream(args, serial=None, timeout=120, on_line=None):
        if on_line:
            on_line("42 1")
            on_line("43 1")
        return "42 1\n43 1\n"

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb_stream", fake_stream)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files(
        "abc",
        ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"],
        on_progress=lambda done, total, current: progress.append((done, total, current)),
    )
    assert deleted == ["/sdcard/DCIM/Camera/a.jpg", "/sdcard/DCIM/Camera/b.jpg"]
    assert errors == []
    assert len(progress) > 1
    assert progress[0] == (0, 2, "Checking photos")
    assert (1, 2, "/sdcard/DCIM/Camera/a.jpg") in progress
    assert (2, 2, "/sdcard/DCIM/Camera/b.jpg") in progress
    assert progress[-1][0] == 2


def test_trash_files_treats_an_already_missing_photo_as_done(monkeypatch):
    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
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
        if args and args[0] == "shell" and args[1] == "getprop":
            return "34"
        if args and args[0] == "shell" and "is_trashed" in str(args[1]):
            return "Row: 0 _id=1, is_trashed=0"
        if args and args[0] == "shell" and "is_favorite=1" in args[1]:
            return "Row: 0 _data=/storage/emulated/0/DCIM/Camera/fav.jpg, is_favorite=1"
        raise AssertionError(f"favorite photo should not be trashed: {args}")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import trash_files

    deleted, errors = trash_files("abc", ["/sdcard/DCIM/Camera/fav.jpg"])
    assert deleted == []
    assert errors == []


def test_trash_stops_when_gallery_trash_is_unavailable(monkeypatch):
    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and args[1] == "getprop":
            return "29"
        raise AssertionError(f"trash should stop before touching photos: {args}")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import trash_files

    try:
        trash_files("abc", ["/sdcard/DCIM/Camera/shot.jpg"])
    except AdbError as exc:
        assert "Android 11" in str(exc)
    else:
        raise AssertionError("old Android should not trash photos")


def test_list_images_uses_find_printf_for_large_folders(monkeypatch):
    commands = []

    def fake_run(args, serial=None, timeout=120):
        commands.append(args[1] if args and args[0] == "shell" else "")
        if args and args[0] == "shell" and "if [ -d " in args[1]:
            return "yes"
        if args and args[0] == "shell" and "-printf" in args[1]:
            return "123 /sdcard/DCIM/Camera/a.jpg\n"
        raise AssertionError(f"unexpected adb call: {args}")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import list_images

    files = list_images("abc", ["/sdcard/DCIM/Camera"])
    assert files == [{"path": "/sdcard/DCIM/Camera/a.jpg", "size": 123, "source": "/sdcard/DCIM/Camera"}]
    assert any("-printf" in command for command in commands)


def test_list_images_reports_a_folder_read_failure(monkeypatch):
    def fake_run(args, serial=None, timeout=120):
        if args and args[0] == "shell" and "if [ -d " in args[1]:
            return "yes"
        raise AdbError("find failed")

    monkeypatch.setattr("phone_photo_cleaner.adb.run_adb", fake_run)
    from phone_photo_cleaner.adb import list_images

    try:
        list_images("abc", ["/sdcard/DCIM/Camera"])
    except AdbError as exc:
        assert "Could not list photos" in str(exc)
    else:
        raise AssertionError("folder read failures should be visible")
