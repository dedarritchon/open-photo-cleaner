import sqlite3
from pathlib import Path

from phone_photo_cleaner.device import is_ios, scan_folders
from phone_photo_cleaner.ios import _library_rows, public_path, serial_for, trash_files


def _library(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ZASSET (ZFILENAME TEXT, ZDIRECTORY TEXT, ZFAVORITE INTEGER, ZHIDDEN INTEGER, ZTRASHEDSTATE INTEGER)"
    )
    connection.executemany(
        "INSERT INTO ZASSET VALUES (?, ?, ?, ?, ?)",
        [
            ("IMG_0001.HEIC", "DCIM/100APPLE", 1, 0, 0),
            ("IMG_0002.HEIC", "DCIM/100APPLE", 0, 0, 0),
            ("IMG_0003.HEIC", "DCIM/100APPLE", 0, 0, 1),
        ],
    )
    connection.commit()
    connection.close()


def test_ios_serial_and_photo_folder():
    assert serial_for("abc") == "ios:abc"
    assert is_ios("ios:abc")
    assert not is_ios("android-serial")
    assert scan_folders("ios:abc") == [{"id": "photos", "label": "Photos", "path": "/DCIM"}]
    assert public_path("DCIM/100APPLE/IMG_0001.HEIC") == "/DCIM/100APPLE/IMG_0001.HEIC"


def test_library_rows_read_favorites_from_photos_sqlite(tmp_path: Path):
    db = tmp_path / "Photos.sqlite"
    _library(db)
    rows = {row["path"]: row for row in _library_rows(db)}
    assert rows["/DCIM/100APPLE/IMG_0001.HEIC"]["favorite"] is True
    assert rows["/DCIM/100APPLE/IMG_0002.HEIC"]["favorite"] is False
    assert rows["/DCIM/100APPLE/IMG_0003.HEIC"]["trashed"] is True


def test_ios_trash_keeps_favorites_and_removes_the_file(monkeypatch):
    removed = []

    class FakeAfc:
        def __init__(self):
            self.files = {
                "DCIM/100APPLE/IMG_0001.HEIC",
                "DCIM/100APPLE/IMG_0002.HEIC",
                "DCIM/100APPLE/IMG_0002.MOV",
            }

        def exists(self, path):
            return path in self.files

        def rm(self, path):
            self.files.discard(path)
            removed.append(path)
            return [path]

    afc = FakeAfc()

    async def fake_with_afc(serial, callback):
        return await callback(afc)

    monkeypatch.setattr("phone_photo_cleaner.ios._with_afc", fake_with_afc)
    monkeypatch.setattr(
        "phone_photo_cleaner.ios.library_index",
        lambda serial: {
            "/DCIM/100APPLE/IMG_0001.HEIC": {"favorite": True, "trashed": False},
            "/DCIM/100APPLE/IMG_0002.HEIC": {"favorite": False, "trashed": False},
        },
    )

    deleted, errors = trash_files(
        "ios:phone",
        ["/DCIM/100APPLE/IMG_0001.HEIC", "/DCIM/100APPLE/IMG_0002.HEIC"],
    )
    assert deleted == ["/DCIM/100APPLE/IMG_0002.HEIC"]
    assert errors == []
    assert "DCIM/100APPLE/IMG_0001.HEIC" in afc.files
    assert "DCIM/100APPLE/IMG_0002.HEIC" not in afc.files
    assert "DCIM/100APPLE/IMG_0002.MOV" not in afc.files
