"""Persist completed reviews with their original file identity snapshots."""
import json
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .cache import VideoFile
from .review import Review


def save_review(path: Path, state: dict, review: Review) -> None:
    groups = [tuple(name for name in group if name in review.files) for group in review.groups]
    groups = [group for group in groups if len(group) >= 2]
    memberships = {}
    for index, group in enumerate(groups):
        for name in group:
            memberships.setdefault(name, []).append(index)
    payload = {"version": 1, "state": state, "files": {
        name: {**asdict(review.files[name]), "path": str(review.files[name].path)} for name in memberships
    }, "groups": groups, "memberships": memberships}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_review(path: Path, root: Path) -> tuple[dict, Review] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    state = data["state"]
    if data["version"] != 1 or state["status"] != "done" or state["root"] != str(root):
        return None
    files = {}
    for name, value in data["files"].items():
        video_path = Path(value["path"])
        if not video_path.is_absolute() or not video_path.is_relative_to(root) or ".." in video_path.parts:
            raise ValueError("查重快照路径越界")
        # Keep the ORIGINAL identity. Never replace it with the current stat.
        files[name] = VideoFile(**{**value, "path": video_path})
    groups = [tuple(group) for group in data["groups"]]
    memberships = data["memberships"]
    if set(files) != set(memberships) or any(
        name not in files for group in groups for name in group
    ):
        raise ValueError("查重快照不完整")
    state["result"]["review_id"]  # Require the original review token.
    return state, Review(root, files, groups, memberships)
