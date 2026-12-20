# Phone Photo Cleaner

Local Android photo cleanup over ADB. Photos stay on this computer. Nothing is uploaded. Confirmed deletes move files into `PhonePhotoCleanerTrash` on the phone so a mistaken choice can be undone.

## Install

Python 3.10 or newer, plus Android platform tools.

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
git clone https://github.com/dedarritchon/phone-photo-cleaner.git
cd phone-photo-cleaner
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
ppc start
```

`ppc start` waits for an authorized phone, analyzes the first 1,000 photos, and opens the review page at `http://127.0.0.1:8765/`.

On the review page you can:

- Connect or switch the phone if it disconnects.
- Inspect groups, including red-tinted groups that need a closer look.
- Click a photo for a larger preview and use the arrow keys to move through the group.
- Uncheck anything you want to keep.
- Load the next batch.
- Confirm a delete. The page shows the file count and reclaimable space again before anything moves.

`ppc review` opens the same page even before the first scan. Use **Start scan** after the phone is connected.

## Command-line path

```bash
ppc devices
ppc inventory
ppc analyze --limit 1000
ppc review
ppc delete              # dry run
ppc delete --apply --yes
```

`ppc delete` stays a dry run unless both `--apply` and `--yes` are present.

## Privacy

- Analysis runs locally.
- Cached previews live in `data/` and are gitignored.
- The face model is downloaded once from the MediaPipe model host into `~/.cache/phone-photo-cleaner/`.
- If that download fails, analysis stops instead of scoring photos without an eye check.

## License

MIT
