"""Build a reviewable cleanup plan from scored photos."""

from __future__ import annotations

import json
from pathlib import Path

from datetime import timedelta

from phone_photo_cleaner.duplicates import BURST_WINDOW_SECONDS, capture_time, group_duplicates, hamming
from phone_photo_cleaner.quality import keeper_score, score_reasons


SCORE_GAP_MIN = 5.0
SCORE_GAP_RATIO = 0.05
NEAR_COPY_DISTANCE = 8


def keeper_quota(group_size: int) -> int:
    """Keep more photos as a similar-shot group gets larger."""
    if group_size <= 3:
        return 1
    if group_size <= 6:
        return 2
    return max(2, min(group_size - 1, round(group_size * 0.2)))


def near_copy_of_kept(item: dict, kept: list[dict], max_distance: int = NEAR_COPY_DISTANCE) -> bool:
    item_hash = item.get("phash")
    if not item_hash:
        return False
    for keeper in kept:
        keeper_hash = keeper.get("phash")
        if keeper_hash and hamming(item_hash, keeper_hash) <= max_distance:
            return True
    return False


def clear_score_gap(
    keeper_score: float,
    candidate_score: float,
    gap_min: float = SCORE_GAP_MIN,
    gap_ratio: float = SCORE_GAP_RATIO,
) -> bool:
    """True when a candidate is clearly weaker than the lowest chosen keeper."""
    gap = keeper_score - candidate_score
    return gap > gap_min and gap / max(abs(keeper_score), 1.0) > gap_ratio


def build_plan(
    analyzed: list[dict],
    max_distance: int = 8,
    progress_cb=None,
    settings: dict | None = None,
) -> dict:
    settings = settings or {}
    groups = group_duplicates(
        analyzed,
        max_distance=int(settings.get("max_distance", max_distance)),
        burst_window_seconds=int(settings.get("burst_window_seconds", BURST_WINDOW_SECONDS)),
        max_group_size=int(settings.get("max_group_size", 20)),
        progress_cb=progress_cb,
    )
    return plan_from_groups(groups, photo_count=len(analyzed), settings=settings)


def plan_from_groups(groups: list[list[dict]], photo_count: int, settings: dict | None = None) -> dict:
    settings = settings or {}
    gap_min = float(settings.get("score_gap_min", SCORE_GAP_MIN))
    gap_ratio = float(settings.get("score_gap_ratio", SCORE_GAP_RATIO))
    near_copy_distance = int(settings.get("max_distance", NEAR_COPY_DISTANCE))
    always_delete_blurry = bool(settings.get("always_delete_blurry", False))
    decisions = []
    delete_candidates = []
    keepers = []

    for group_id, group in enumerate(groups, start=1):
        ranked = sorted(
            group,
            key=lambda item: keeper_score_from_item(item),
            reverse=True,
        )
        keep_count = keeper_quota(len(ranked))
        original_size = len(ranked)
        kept_paths = {item["remote_path"] for item in ranked[:keep_count]}
        keeper = ranked[0]
        cutoff = keeper_score_from_item(ranked[keep_count - 1]) if ranked else 0.0
        keepers.extend(item["remote_path"] for item in ranked[:keep_count])
        group_decision = {
            "group_id": group_id,
            "size": len(group),
            "original_size": original_size,
            "keeper": keeper["remote_path"],
            "keepers": [item["remote_path"] for item in ranked[:keep_count]],
            "members": [],
        }
        for index, item in enumerate(ranked):
            reasons = []
            action = "keep"
            if item["remote_path"] not in kept_paths:
                score = keeper_score_from_item(item)
                near_copy = near_copy_of_kept(item, ranked[:keep_count], near_copy_distance)
                if clear_score_gap(cutoff, score, gap_min, gap_ratio) or (near_copy and score < cutoff):
                    action = "delete"
                    reasons.append("near_copy" if near_copy and not clear_score_gap(cutoff, score, gap_min, gap_ratio) else "lower_quality_copy")
                else:
                    action = "review"
                    reasons.append("score_too_close")
            elif index == 0 and len(group) > 1:
                reasons.append("best_in_group")
            elif len(group) > 1:
                reasons.append("kept_for_group_size")
            if item["quality"]["blurry"] and item["remote_path"] not in kept_paths:
                reasons.append("blurry")
            if item["quality"]["face_count"] and item["quality"]["eyes_open_ratio"] < 1:
                reasons.append("eyes_closed")
            if item["quality"]["blurry"] and len(group) == 1:
                action = "delete" if always_delete_blurry else "review"
                reasons.append("blurry_unique")
            elif item["quality"]["blurry"] and always_delete_blurry and item["remote_path"] not in kept_paths:
                action = "delete"
            if item.get("favorite"):
                action = "keep"
                reasons = ["favorite"]
                if item["remote_path"] not in keepers:
                    keepers.append(item["remote_path"])
                    group_decision["keepers"].append(item["remote_path"])
            member = {
                "remote_path": item["remote_path"],
                "local_path": item.get("local_path", ""),
                "size": item["size"],
                "action": action,
                "reasons": reasons,
                "score": round(keeper_score_from_item(item), 2),
                "score_reasons": score_reasons(item["quality"], item["size"]),
                "sharpness": round(item["quality"]["sharpness"], 2),
                "face_count": item["quality"]["face_count"],
                "eyes_open_ratio": round(item["quality"]["eyes_open_ratio"], 2),
                "favorite": bool(item.get("favorite")),
            }
            group_decision["members"].append(member)
            if action == "delete":
                delete_candidates.append(member)
        decisions.append(group_decision)

    reclaimable = sum(item["size"] for item in delete_candidates)
    return {
        "photo_count": photo_count,
        "group_count": len(groups),
        "keeper_count": len(keepers),
        "delete_count": len(delete_candidates),
        "reclaimable_bytes": reclaimable,
        "groups": decisions,
        "delete_candidates": delete_candidates,
    }


def boundary_previous_paths(
    previous_photos: list[dict],
    new_photos: list[dict],
    previous_plan: dict | None,
    window_seconds: int = BURST_WINDOW_SECONDS,
) -> set[str]:
    """Previous photos that can still belong with the new batch.

    Camera batches are chronological, so only the cut between batches, plus
    exact copies, need to be compared again. Existing groups that touch that
    cut are pulled in whole so a burst is not split at the batch edge.
    """
    seed: set[str] = set()
    new_times = [stamp for stamp in (capture_time(photo) for photo in new_photos) if stamp]
    if new_times:
        start = min(new_times) - timedelta(seconds=window_seconds)
        end = max(new_times) + timedelta(seconds=window_seconds)
        for photo in previous_photos:
            stamp = capture_time(photo)
            if stamp is not None and start <= stamp <= end:
                seed.add(photo["remote_path"])
    new_hashes = {photo["sha256"] for photo in new_photos}
    for photo in previous_photos:
        if photo.get("sha256") in new_hashes:
            seed.add(photo["remote_path"])

    if previous_plan:
        changed = True
        while changed:
            changed = False
            for group in previous_plan.get("groups", []):
                paths = [member["remote_path"] for member in group.get("members", [])]
                if any(path in seed for path in paths):
                    for path in paths:
                        if path not in seed:
                            seed.add(path)
                            changed = True
    return seed


def build_incremental_plan(
    previous_photos: list[dict],
    new_photos: list[dict],
    previous_plan: dict | None,
    max_distance: int = 8,
    progress_cb=None,
    settings: dict | None = None,
) -> dict:
    """Group a new batch against the previous batch edge, and keep older groups."""
    settings = settings or {}
    max_distance = int(settings.get("max_distance", max_distance))
    if not previous_photos or not previous_plan:
        return build_plan(
            previous_photos + new_photos,
            max_distance=max_distance,
            progress_cb=progress_cb,
            settings=settings,
        )

    seed = boundary_previous_paths(previous_photos, new_photos, previous_plan)
    previous_by_path = {photo["remote_path"]: photo for photo in previous_photos}
    new_by_path = {photo["remote_path"]: photo for photo in new_photos}
    regroup = [previous_by_path[path] for path in seed if path in previous_by_path and path not in new_by_path]
    regroup.extend(new_by_path.values())
    fresh = plan_from_groups(
        group_duplicates(
            regroup,
            max_distance=max_distance,
            burst_window_seconds=int(settings.get("burst_window_seconds", BURST_WINDOW_SECONDS)),
            max_group_size=int(settings.get("max_group_size", 20)),
            progress_cb=progress_cb,
        ),
        photo_count=len(previous_photos) + len(new_photos),
        settings=settings,
    )

    kept_groups = []
    for group in previous_plan.get("groups", []):
        paths = {member["remote_path"] for member in group.get("members", [])}
        if paths & seed:
            continue
        kept_groups.append(group)

    merged_groups = kept_groups + fresh["groups"]
    for index, group in enumerate(merged_groups, start=1):
        group["group_id"] = index
    delete_candidates = [
        member
        for group in merged_groups
        for member in group["members"]
        if member["action"] == "delete"
    ]
    keepers = [
        member["remote_path"]
        for group in merged_groups
        for member in group["members"]
        if member["action"] == "keep"
    ]
    return {
        "photo_count": len(previous_photos) + len(new_photos),
        "group_count": len(merged_groups),
        "keeper_count": len(keepers),
        "delete_count": len(delete_candidates),
        "reclaimable_bytes": sum(item["size"] for item in delete_candidates),
        "groups": merged_groups,
        "delete_candidates": delete_candidates,
    }


def keeper_score_from_item(item: dict) -> float:
    from phone_photo_cleaner.quality import FaceScore, QualityScore

    q = item["quality"]
    faces = [FaceScore(**face) for face in q.get("faces", [])]
    quality = QualityScore(
        path=q["path"],
        width=q["width"],
        height=q["height"],
        sharpness=q["sharpness"],
        face_count=q["face_count"],
        eyes_open_ratio=q["eyes_open_ratio"],
        face_sharpness=q["face_sharpness"],
        blurry=q["blurry"],
        faces=faces,
        score_version=int(q.get("score_version") or 0),
    )
    return keeper_score(quality, item["size"])


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")


def write_markdown(path: Path, plan: dict) -> None:
    lines = [
        "# Photo cleanup plan",
        "",
        f"- Photos analyzed: {plan['photo_count']}",
        f"- Groups: {plan['group_count']}",
        f"- Delete candidates: {plan['delete_count']}",
        f"- Reclaimable: {plan['reclaimable_bytes'] / (1024 ** 2):.1f} MB",
        "",
        "Nothing is deleted until `opc delete --apply --yes` is run.",
        "",
    ]
    for group in plan["groups"]:
        if group["size"] == 1 and group["members"][0]["action"] == "keep":
            continue
        lines.append(f"## Group {group['group_id']} ({group['size']} photos)")
        kept = group.get("keepers") or [group["keeper"]]
        lines.append("Keepers: " + ", ".join(f"`{path}`" for path in kept))
        for member in group["members"]:
            reason = ", ".join(member["reasons"]) or "best_in_group"
            lines.append(
                f"- {member['action']}: `{member['remote_path']}` "
                f"(score {member['score']}, {reason})"
            )
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
