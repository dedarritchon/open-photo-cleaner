---
name: phone-photo-cleaner
description: Scan an Android phone over ADB for blurry photos, copies, and burst shots, then propose keepers and deletions. Use when the user wants to free phone storage, clean DCIM or WhatsApp images, remove duplicates, or keep the best photo from a group.
---

# Phone photo cleaner

Use this skill to review and clean photos on a USB-connected Android phone. Default to a dry run. Never delete files unless the user explicitly confirms the plan.

## Safety

- Require an authorized `adb devices` entry before scanning.
- Analyze locally. Do not upload photos.
- Start with `inventory` and a small `--limit` sample before a full camera-roll pass.
- Show `data/plan.md` and reclaimable space before any delete.
- `ppc delete` is dry-run unless both `--apply` and `--yes` are present.
- Do not delete unique blurry photos automatically; they are marked `review`.

## Workflow

1. Confirm the phone is connected:
   ```bash
   ppc devices
   ```
2. Inventory camera and WhatsApp images:
   ```bash
   ppc inventory --out data/inventory.json
   ```
3. Analyze a sample first:
   ```bash
   ppc analyze --limit 50
   ```
4. If the sample looks right, analyze the rest:
   ```bash
   ppc analyze
   ```
5. Review `data/plan.md` with the user.
6. Delete only after explicit approval:
   ```bash
   ppc delete
   ppc delete --apply --yes
   ```

## Keeper rules

Within each duplicate or near-duplicate group, keep the photo with the highest score. The score prefers sharp faces, open eyes, overall sharpness, then file size. Unique photos stay unless the user asks to review blurry one-offs.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

USB debugging must be on, and the phone must show as `device`.
