"""Discussion mapping validation and atomic JSON persistence."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from mirror_mr_common import DETAIL_MAX, Stop

MAP_SCHEMA = "mirror-mr-discussion-map/1"
REQUIRED_ENTITY_FIELDS = (
    "gitlab_mr_iid", "gitlab_discussion_id", "gitlab_note_id",
    "github_pr_number", "github_thread_id", "github_comment_id",
    "content_hash", "source_revision", "last_synced_at",
)


def key_of(entity: dict) -> tuple:
    return (int(entity["gitlab_mr_iid"]), str(entity["gitlab_discussion_id"]),
            int(entity["gitlab_note_id"]))


def _validate_map_data(map_data: dict, *, expected_mr_iid: int | None = None,
                       expected_pr_number: int | None = None) -> list[dict]:
    if not isinstance(map_data, dict):
        raise Stop("discussion-map-malformed", detail="map is not an object")
    entities = map_data.get("entities")
    if not isinstance(entities, list):
        raise Stop("discussion-map-malformed",
                   detail="entities must be an array")
    seen_keys: set[tuple] = set()
    mr_iids: set[int] = set()
    for index, entity in enumerate(entities):
        if not isinstance(entity, dict):
            raise Stop("discussion-map-malformed",
                       detail=f"entity {index} is not an object")
        missing = [field for field in REQUIRED_ENTITY_FIELDS
                   if field not in entity]
        if missing:
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} lacks required field(s): "
                f"{', '.join(missing)}")[:DETAIL_MAX])
        for field in ("gitlab_mr_iid", "gitlab_note_id", "github_pr_number"):
            value = entity.get(field)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value <= 0:
                raise Stop("discussion-map-malformed", detail=(
                    f"entity {index} field {field} must be a positive "
                    "integer")[:DETAIL_MAX])
        disc_id = entity.get("gitlab_discussion_id")
        if isinstance(disc_id, bool) or not isinstance(disc_id, str) \
                or not disc_id.strip():
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} field gitlab_discussion_id must be a "
                "non-empty string")[:DETAIL_MAX])
        thread_id = entity.get("github_thread_id")
        if thread_id is not None and (
                isinstance(thread_id, bool) or not isinstance(thread_id, str)
                or not thread_id.strip()):
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} field github_thread_id must be null or a "
                "non-empty string")[:DETAIL_MAX])
        comment_id = entity.get("github_comment_id")
        if comment_id is not None and (
                isinstance(comment_id, bool)
                or not isinstance(comment_id, int) or comment_id <= 0):
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} field github_comment_id must be null or a "
                "positive integer")[:DETAIL_MAX])
        for field in ("content_hash", "source_revision"):
            value = entity.get(field)
            if not isinstance(value, str) or not value.strip():
                raise Stop("discussion-map-malformed", detail=(
                    f"entity {index} field {field} must be a non-empty "
                    "string")[:DETAIL_MAX])
        last_synced = entity.get("last_synced_at")
        if last_synced is not None and (
                not isinstance(last_synced, str) or not last_synced.strip()):
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} field last_synced_at must be null or a "
                "non-empty string")[:DETAIL_MAX])
        if "state" in entity and (
                not isinstance(entity["state"], str)
                or not entity["state"].strip()):
            raise Stop("discussion-map-malformed", detail=(
                f"entity {index} field state must be a non-empty string"
            )[:DETAIL_MAX])
        for field in ("is_root", "outdated"):
            if field in entity and not isinstance(entity[field], bool):
                raise Stop("discussion-map-malformed", detail=(
                    f"entity {index} field {field} must be a boolean"
                )[:DETAIL_MAX])
        for field in ("anchor", "post_intent", "delete_intent"):
            if field in entity and entity[field] is not None \
                    and not isinstance(entity[field], dict):
                raise Stop("discussion-map-malformed", detail=(
                    f"entity {index} field {field} must be null or an object"
                )[:DETAIL_MAX])
        for field in ("rendered_hash", "mirror_id"):
            if field in entity and entity[field] is not None and (
                    not isinstance(entity[field], str)
                    or not entity[field].strip()):
                raise Stop("discussion-map-malformed", detail=(
                    f"entity {index} field {field} must be null or a "
                    "non-empty string")[:DETAIL_MAX])
        key = (entity["gitlab_mr_iid"], entity["gitlab_discussion_id"],
               entity["gitlab_note_id"])
        if key in seen_keys:
            raise Stop("discussion-map-malformed", detail=(
                f"duplicate mapping key {key!r}")[:DETAIL_MAX])
        seen_keys.add(key)
        mr_iids.add(entity["gitlab_mr_iid"])
    if len(mr_iids) > 1:
        raise Stop("discussion-map-mr-mismatch", detail=(
            f"discussion mapping mixes GitLab MR IIDs "
            f"{sorted(mr_iids)}")[:DETAIL_MAX])
    if expected_mr_iid is not None and mr_iids \
            and next(iter(mr_iids)) != int(expected_mr_iid):
        found = next(iter(mr_iids))
        raise Stop("discussion-map-mr-mismatch", detail=(
            f"discussion mapping targets GitLab MR !{found}, refusing to "
            f"apply to !{int(expected_mr_iid)}")[:DETAIL_MAX])
    if expected_pr_number is not None:
        for entity in entities:
            raw_pr = entity["github_pr_number"]
            if raw_pr != int(expected_pr_number):
                raise Stop("discussion-map-pr-mismatch", detail=(
                    f"discussion mapping targets GitHub PR #{raw_pr}, "
                    f"refusing to apply to PR #{int(expected_pr_number)}"
                )[:DETAIL_MAX])
    return entities


def load_map(path: Path, *, mr_iid: int | None = None) -> dict:
    path = Path(path)
    if not path.is_file():
        return {"version": MAP_SCHEMA, "entities": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    except (OSError, ValueError) as error:
        raise Stop("discussion-map-malformed", detail=str(error)[:400])
    if not isinstance(data, dict) or data.get("version") != MAP_SCHEMA \
            or not isinstance(data.get("entities"), list):
        raise Stop("discussion-map-malformed",
                   detail=f"expected {MAP_SCHEMA} with entities[]")
    _validate_map_data(data, expected_mr_iid=mr_iid)
    return data


def save_map(path: Path, data: dict) -> None:
    """Write the mapping atomically as UTF-8 (Cyrillic is never escaped)."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(handle)
    try:
        Path(temp_name).write_bytes(text.encode("utf-8"))
        os.replace(temp_name, path)
    finally:
        if Path(temp_name).exists():
            Path(temp_name).unlink()


def validate_map_pr(map_data: dict, pr_number: int | None) -> None:
    for raw_entity in (map_data or {}).get("entities", []):
        if not isinstance(raw_entity, dict):
            continue
        raw_pr = raw_entity.get("github_pr_number")
        try:
            entity_pr = int(raw_pr)
        except (TypeError, ValueError):
            entity_pr = None
        if pr_number is None or entity_pr != int(pr_number):
            target = ("no existing PR" if pr_number is None
                      else f"PR #{int(pr_number)}")
            raise Stop("discussion-map-pr-mismatch", detail=(
                f"discussion mapping targets GitHub PR #{raw_pr}, "
                f"refusing to apply to {target}"))


__all__ = ["MAP_SCHEMA", "REQUIRED_ENTITY_FIELDS", "_validate_map_data",
           "key_of", "load_map", "save_map", "validate_map_pr"]
