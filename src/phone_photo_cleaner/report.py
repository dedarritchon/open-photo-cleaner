"""Build a reviewable cleanup plan from scored photos."""

from __future__ import annotations

import json
from pathlib import Path

from phone_photo_cleaner.duplicates import group_duplicates
from phone_photo_cleaner.quality import keeper_score


def build_plan(analyzed: list[dict], max_distance: int = 8) -> dict:
    groups = group_duplicates(analyzed, max_distance=max_distance)
    decisions = []
    delete_candidates = []
    keepers = []

    for group_id, group in enumerate(groups, start=1):
        ranked = sorted(
            group,
            key=lambda item: keeper_score_from_item(item),
            reverse=True,
        )
        keeper = ranked[0]
        keepers.append(keeper["remote_path"])
        group_decision = {
            "group_id": group_id,
            "size": len(group),
            "keeper": keeper["remote_path"],
            "members": [],
        }
        for item in ranked:
            reasons = []
            action = "keep"
            if item["remote_path"] != keeper["remote_path"]:
                action = "delete"
                reasons.append("lower_quality_copy")
            if item["quality"]["blurry"] and item["remote_path"] != keeper["remote_path"]:
                reasons.append("blurry")
            if item["quality"]["face_count"] and item["quality"]["eyes_open_ratio"] < 1:
                reasons.append("eyes_closed")
            if item["quality"]["blurry"] and len(group) == 1:
                action = "review"
                reasons.append("blurry_unique")
            member = {
                "remote_path": item["remote_path"],
                "size": item["size"],
                "action": action,
                "reasons": reasons,
                "score": round(keeper_score_from_item(item), 2),
                "sharpness": round(item["quality"]["sharpness"], 2),
                "face_count": item["quality"]["face_count"],
                "eyes_open_ratio": round(item["quality"]["eyes_open_ratio"], 2),
            }
            group_decision["members"].append(member)
            if action == "delete":
                delete_candidates.append(member)
        decisions.append(group_decision)

    reclaimable = sum(item["size"] for item in delete_candidates)
    return {
        "photo_count": len(analyzed),
        "group_count": len(groups),
        "keeper_count": len(keepers),
        "delete_count": len(delete_candidates),
        "reclaimable_bytes": reclaimable,
        "groups": decisions,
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
    )
    return keeper_score(quality, item["size"])


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def write_markdown(path: Path, plan: dict) -> None:
    lines = [
        "# Photo cleanup plan",
        "",
        f"- Photos analyzed: {plan['photo_count']}",
        f"- Groups: {plan['group_count']}",
        f"- Delete candidates: {plan['delete_count']}",
        f"- Reclaimable: {plan['reclaimable_bytes'] / (1024 ** 2):.1f} MB",
        "",
        "Nothing is deleted until `ppc delete --apply --yes` is run.",
        "",
    ]
    for group in plan["groups"]:
        if group["size"] == 1 and group["members"][0]["action"] == "keep":
            continue
        lines.append(f"## Group {group['group_id']} ({group['size']} photos)")
        lines.append(f"Keeper: `{group['keeper']}`")
        for member in group["members"]:
            reason = ", ".join(member["reasons"]) or "best_in_group"
            lines.append(
                f"- {member['action']}: `{member['remote_path']}` "
                f"(score {member['score']}, {reason})"
            )
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
