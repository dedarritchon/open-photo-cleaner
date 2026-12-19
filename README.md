# phone-photo-cleaner

Find unwanted photos on an Android phone over ADB: blurry shots, copies, and weaker frames from the same burst. The tool scores each group and keeps the best copy, including group shots where more people have their eyes open.

Nothing is deleted until you review the plan and confirm.

## What it uses

- ADB for inventory, pull, and delete
- Perceptual hashing for copies and near-duplicates
- Laplacian sharpness for blur, scored on faces when they are present
- MediaPipe face landmarks and eye-aspect ratio for closed eyes

This repo is a new project. It borrows the usual local CV approach from tools like [imagededup](https://github.com/idealo/imagededup) and small photo-cullers, and adds the phone workflow those tools lack.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

USB debugging must be enabled, and `adb devices` must show the phone as `device`.

## Usage

```bash
ppc devices
ppc inventory
ppc analyze --limit 50
ppc analyze
ppc delete
```

Review `data/plan.md` first. To delete the proposed copies:

```bash
ppc delete --apply --yes
```

Default scan paths:

- `/sdcard/DCIM/Camera`
- `/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images`

## Agent skill

The skill lives in [`skills/phone-photo-cleaner/SKILL.md`](skills/phone-photo-cleaner/SKILL.md). Point your agent at that file when you want it to run this workflow.

## Tests

```bash
pytest
```
