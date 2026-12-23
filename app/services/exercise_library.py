"""The built-in library of exercises and yoga poses, read from app/data/exercises once per
process and kept in memory: it's the same for everyone and changes only with a release, so it's
never in the database. app/data/exercises/README.md says where it comes from and its licences.
"""

import hashlib
import json
import uuid
from functools import lru_cache
from pathlib import Path

from app.models.exercise import ExerciseKind, ExercisePublic, ExerciseSource

DATA = Path(__file__).resolve().parents[1] / "data" / "exercises"
FILES = {ExerciseKind.exercise: "exercises.json", ExerciseKind.pose: "poses.json"}
# Never change it: ids are made from it, and users' versions are stored under them.
NAMESPACE = uuid.UUID("5b0c5b1e-6f0e-4d57-9d0b-3b1f6c0f7a52")

# CC BY-SA 4.0 asks for the credit, the licence and that it was changed.
POSES_URL = "https://github.com/syntithenai/open-yoga-poses"
LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"
POSE_ATTRIBUTION = f"Pose data from Open Yoga Poses ({POSES_URL}), CC BY-SA 4.0, changed"


def item_id(kind: ExerciseKind, slug: str) -> uuid.UUID:
    """A library item's id: always the same for the same item, on every server."""
    return uuid.uuid5(NAMESPACE, f"{kind.value}:{slug}")


@lru_cache(maxsize=1)
def library() -> dict[uuid.UUID, ExercisePublic]:
    """Every item, by id. Shared by every request: never change one."""
    items: dict[uuid.UUID, ExercisePublic] = {}
    for kind, name in FILES.items():
        attribution = POSE_ATTRIBUTION if kind is ExerciseKind.pose else None
        for row in json.loads((DATA / name).read_text(encoding="utf-8")):
            key = item_id(kind, row.pop("slug"))
            items[key] = ExercisePublic(
                id=key, kind=kind, source=ExerciseSource.library, attribution=attribution, **row
            )
    return items


@lru_cache(maxsize=1)
def version() -> str:
    """A hash of the library: another once a release changes anything in it."""
    text = "".join(item.model_dump_json() for item in library().values())
    return hashlib.sha256(text.encode()).hexdigest()[:16]
