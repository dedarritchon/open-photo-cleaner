# Open Photo Cleaner

Android photo cleaner for duplicate gallery photos, burst shots, and blurry frames. Connect the phone over USB, review similar shots, and free storage after you confirm. Analysis stays on your computer. Nothing is uploaded.

Use it to:

- Clean an Android gallery and free phone space
- Find duplicate and similar photos
- Keep the best shot from a burst
- Leave favorite photos untouched

The command is `opc`. The older `ppc` command still works.

## How it works

1. **Connect.** `opc start` waits for an authorized Android phone over ADB.
2. **Inventory.** It lists photos in one folder at a time. The default is the camera roll.
3. **Make previews on the phone.** A small on-device helper writes a JPEG whose long side is about 2048 px. The Mac then resizes that JPEG to a 1024 px review preview. If the phone cannot make a preview, the original file is pulled instead.
4. **Score locally.** Each preview is checked for sharpness, faces, and open eyes. Human faces use the bundled MediaPipe model. If no human face is found, a bundled cat-face cascade looks for a frontal animal face and open eyes. If that misses, a 1 MB bundled detector finds dogs and cats and marks the head. Exact copies use SHA-256. Similar shots use perceptual hashes, framing, and capture time.
5. **Group and propose keepers.** Near-duplicates and burst shots land in one group. The sharper faces, open eyes, and larger files are kept. Favorites stay. Close scores are marked Review.
6. **Confirm.** The review page shows the groups. Confirmed photos move to Gallery trash, or are deleted immediately if permanent delete is on.
7. **Resume.** Inventory, the current batch, scores, and an interrupted delete are saved. Reconnect the phone and continue from the last finished step.

Analysis, grouping, and the review page all run on this computer. The review server binds only to `127.0.0.1`.

## Speed

These numbers are from one USB run on a MacBook Pro with an Apple M3 Pro and 36 GB of memory, against a camera roll of ordinary phone JPEGs.

| Step | What was measured | Result |
| --- | --- | --- |
| Full originals | Pull and score 1,000 camera photos by copying each original over ADB | 494 seconds, about 2.0 photos/s |
| Phone previews | Same 1,000 photos, using on-device 1024 px JPEGs | 228 seconds, about 4.4 photos/s |
| Scoring only | Rescore 999 already-local previews, no USB transfer | 35 seconds, about 29 photos/s |
| Transfer size | Same 1,000 originals | 8.82 GB total, 8.82 MB average |
| Review preview | Mac-made 1024 px JPEG from the original | 178 KB average |

The slow part is USB transfer, not scoring. Asking the phone for a smaller JPEG cuts that transfer by more than 80%. The current pipeline asks for a 2048 px phone JPEG and then resizes it on the Mac, so sharpness stays close to the full-photo scores. On a 12-photo check, that resize matched the original-pipeline sharpness within a few points. A 1024 px phone JPEG was faster to move, but it made many photos look sharper than the originals and changed keep/delete decisions.

A later 1,000-photo timing of the 2048 px path was interrupted when the phone disconnected, so the table keeps the completed measurements. Scoring a cached batch is much faster than the first pass. Trash moves through an on-device MediaStore helper instead of deleting files one `adb` command at a time.

Speed depends on the phone, the cable, photo size, and whether scores are already cached.

## Requirements

- Python 3.10 or newer
- For Android: platform tools (`adb`), Android 11 or newer, and USB debugging
- For iPhone: a USB cable, the phone unlocked, and Trust accepted on the phone

iPhone support works over USB without a companion app. The tool reads the photo library database to keep favorites. A USB delete removes the photo file from the iPhone. It cannot move that photo to Recently Deleted.

## Install

```bash
# macOS
brew install android-platform-tools

# Linux
# install the adb or android-tools package for your distribution

# Windows
# install Android platform-tools and add adb.exe to PATH
```

Then install the app:

```bash
git clone https://github.com/dedarritchon/open-photo-cleaner.git
cd open-photo-cleaner
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

On Windows, activate with `.venv\Scripts\activate`.

## Connect the phone

1. Enable Developer options and USB debugging.
2. Plug in the phone and accept the USB debugging prompt.
3. Confirm the device is authorized:

```bash
adb devices
```

## Clean photos

```bash
opc start
```

`opc start` waits for an authorized phone, analyzes the first batch, and opens the review page at `http://127.0.0.1:8765/`.

Review data is stored in the user data directory:

- macOS and Linux: `~/.local/share/open-photo-cleaner/`
- Windows: `%LOCALAPPDATA%\open-photo-cleaner\`

If an earlier install already wrote `~/.local/share/phone-photo-cleaner/` or a local `data/` folder, that folder is reused.

On the review page you can:

- Choose one folder at a time. The default is the camera roll.
- Connect or switch the phone if it disconnects.
- Inspect groups, including groups that need a closer look.
- See favorite photos marked with a heart. Favorites are never moved to trash.
- Click a photo for a larger preview and use the arrow keys to move through the group.
- Uncheck anything you want to keep.
- Change batch size, grouping distance, blur handling, and other settings.
- Load the next batch, or run auto mode through the remaining batches.
- Confirm a delete. The page shows the file count and reclaimable space again before anything moves.
- If a delete is interrupted, reconnect and confirm again before the remaining photos move.

`opc review` opens the same page even before the first scan. Use **Start scan** after the phone is connected.

## Command-line path

```bash
opc devices
opc inventory
opc analyze --limit 1000
opc review
opc delete              # dry run
opc delete --apply --yes
```

`opc delete` stays a dry run unless both `--apply` and `--yes` are present. If a review selection exists, CLI delete uses that selection. `--permanent` deletes immediately instead of using Gallery trash.

## Privacy

- Analysis, grouping, and the review page all run on this computer.
- Photos and previews are not uploaded to any server.
- The review page is served only on `127.0.0.1`.
- The human face model, the cat-face cascades, and the dog detector ship with the app. Scans do not download models.
- If the bundled face model is missing, analysis stops instead of scoring photos without an eye check.

## Known limits

- Android and iPhone are supported over USB. iPhone delete removes the file and does not use Recently Deleted.
- Gallery trash requires Android 11 or newer. Older phones stop instead of permanently deleting files.
- iPhone photos that exist only in iCloud are skipped until the original is on the phone.
- The default folder is the camera roll. Screenshots and WhatsApp can be selected one folder at a time. Removable SD cards are not scanned.
- Grouping is a local heuristic. Review close groups before confirming trash.
- Wireless ADB is optional. USB is the supported path.

## License

MIT
