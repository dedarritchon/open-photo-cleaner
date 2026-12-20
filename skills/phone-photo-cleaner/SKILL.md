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
- Confirmed deletes move the file into the phone Gallery trash and fail if the original path is still present.
- Do not delete unique blurry photos automatically; they are marked `review`.
- Never trash a photo marked favorite on the phone. Show it as Favorite and keep it.

## Workflow

1. For a first run, use `ppc start`. It waits for the phone, analyzes the first batch, and opens review.
2. Confirm the phone is connected:
   ```bash
   ppc devices
   ```
3. Inventory camera and WhatsApp images:
   ```bash
   ppc inventory --out data/inventory.json
   ```
4. Analyze a sample first:
   ```bash
   ppc analyze --limit 50
   ```
5. If the sample looks right, analyze the rest:
   ```bash
   ppc analyze
   ```
6. Open the review UI and let the user select or unselect photos:
   ```bash
   ppc review
   ```
   If the phone disconnects, the current inventory, batch, or delete is saved. After it is plugged in again, choose the device and connect it so the job continues from the last finished step. Restarting the review server keeps that saved job.
7. Delete only after explicit approval in the UI, or with:
   ```bash
   ppc delete
   ppc delete --apply --yes
   ```

## Keeper rules

Within each duplicate or near-duplicate group, keep the highest-scoring photos. The score prefers sharp faces, open eyes, overall sharpness, then file size. Groups of 1–3 keep 1 photo, groups of 4–6 keep 2, and larger groups keep about 20% of their shots. Unique photos stay unless the user asks to review blurry one-offs.

Burst shots of the same subject must stay in one group, even if blur or moving foreground leaves change the frame a few seconds apart. Close-ups and distant shots of the same scene stay in separate groups, and so do shots that only share a background, such as different people on the same beach. A group never keeps more than 20 photos; larger groups are split into equal parts. Loading the next batch groups only the new photos plus the previous photos near the batch cut, and keeps earlier groups unchanged. If an old `data/analysis.json` exists, rebuild the plan with `ppc regroup` instead of leaving similar frames split across groups.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

USB debugging must be on, and the phone must show as `device`.
