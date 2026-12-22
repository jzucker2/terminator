"""Writes the built-in library of exercises and poses (app/data/exercises/*.json) from the open
data sets it comes from. Run by hand, never by the app, when taking a newer version of either:

    git clone https://github.com/yuhonas/free-exercise-db <a>
    git clone https://github.com/syntithenai/open-yoga-poses <b>
    python scripts/exercises/build.py <a>/dist/exercises.json <b>/catalog.json

Then update the commits in app/data/exercises/README.md, which says what's taken from each and
what's left out. An item's `slug` decides its id here, which users' own versions of it (and
anything that refers to it) are stored under: one already released must never change or go.
"""

import json
import sys
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[2] / "app/data/exercises"

# Open Yoga Poses' muscles are free text; ours are a fixed list (models/exercise.py), so what's
# worked can be filtered and added up. What isn't here ("nervous system", "face") is left out.
MUSCLES: dict[str, tuple[str, ...]] = {
    "abdominals": (
        "core", "core (light)", "obliques", "abdominals", "abdomen", "belly", "side body",
        "intercostals", "spinal flexors", "pelvic floor (relax)", "whole front line",
    ),
    "abductors": ("outer hips", "hip stabilizers", "it band"),
    "adductors": ("adductors", "inner thighs", "groin"),
    "biceps": ("arms",),
    "calves": (
        "calves", "ankles", "ankles and feet", "shin muscles", "shins", "feet",
    ),
    "chest": ("chest", "chest (passive)", "whole front line"),
    "forearms": ("forearms", "wrists", "wrists and forearms"),
    "glutes": (
        "glutes", "standing-leg glutes", "standing leg glutes and quads", "piriformis", "hips",
        "hip external rotators", "hip rotators", "external rotators",
    ),
    "hamstrings": ("hamstrings", "hamstrings (passive)", "legs"),
    "hip_flexors": ("hip flexors", "psoas"),
    "lats": ("lats", "latissimus dorsi"),
    "lower_back": (
        "lower back", "low back", "low back (passive)", "spinal erectors", "spinal extensors",
        "erector spinae", "spinal rotators", "spine", "back", "postural muscles",
        "postural back", "postural back (passive)",
    ),
    "middle_back": ("upper back", "rhomboids", "back"),
    "neck": ("neck", "throat", "throat (soft)"),
    "quadriceps": ("quads", "quadriceps", "legs", "standing leg glutes and quads"),
    "shoulders": (
        "shoulders", "shoulders (passive)", "shoulders and arms", "rear shoulders",
    ),
    "triceps": ("triceps", "arms"),
}  # fmt: skip
# Its difficulty, 1 (gentle) to 5 (advanced), as our three levels.
LEVELS = {1: "beginner", 2: "beginner", 3: "intermediate", 4: "expert", 5: "expert"}
EQUIPMENT = {
    "body only": "body_weight",
    "kettlebells": "kettlebell",
    "bands": "band",
    "foam roll": "foam_roller",
    "e-z curl bar": "ez_curl_bar",
}


def key(value: str | None) -> str | None:
    return value.replace(" ", "_").replace("-", "_") if value else None


def exercise(item: dict[str, Any]) -> dict[str, Any]:
    equipment = item.get("equipment")
    return {
        "slug": item["id"],
        "name": item["name"].strip(),
        "category": key(item["category"]),
        "level": item.get("level"),
        "equipment": EQUIPMENT.get(equipment) or key(equipment),
        "mechanic": item.get("mechanic"),
        "force": item.get("force"),
        "muscles": [key(m) for m in item["primaryMuscles"]],
        "secondary_muscles": [
            key(m) for m in item["secondaryMuscles"] if m not in item["primaryMuscles"]
        ],
    }


def pose(item: dict[str, Any]) -> dict[str, Any]:
    named = {m.lower() for m in item.get("muscles", [])}
    return {
        "slug": item["id"],
        "name": item["name"].strip(),
        "sanskrit": item.get("sanskrit"),
        "alt_names": [
            n for n in item.get("altNames", []) if n not in (item["name"], item.get("sanskrit"))
        ],
        "category": key(item["category"]),
        "level": LEVELS.get(item.get("difficulty", 0)),
        "muscles": [ours for ours, theirs in MUSCLES.items() if named & set(theirs)],
        "description": item["description"],
        "cues": item.get("alignmentCues", []),
        "modifications": item.get("modifications", []),
        "avoid_if": item.get("avoidIf", []),
        "breath": item.get("breathCue"),
        "gaze": item.get("drishti"),
        "hold_s": item["defaultHoldSec"],
    }


def write(name: str, items: list[dict[str, Any]]) -> None:
    """One item a line, by name, without what's empty: so a newer version's changes are easy
    to read in a diff."""
    seen: set[tuple[str, str]] = set()
    lines = []
    for item in sorted(items, key=lambda i: (i["name"].lower(), i["slug"])):
        same = (item["name"].lower(), item.get("sanskrit") or "")
        if same in seen:
            print(f"{name}: left out {item['slug']}, listed already as {item['name']}")
            continue
        seen.add(same)
        kept = {k: v for k, v in item.items() if v}
        lines.append(json.dumps(kept, ensure_ascii=False))
    (OUT / name).write_text("[\n" + ",\n".join(lines) + "\n]\n")
    print(f"{name}: {len(lines)}")


if __name__ == "__main__":
    exercises, poses = (json.loads(Path(path).read_text()) for path in sys.argv[1:3])
    write("exercises.json", [exercise(item) for item in exercises])
    write("poses.json", [pose(item) for item in poses])
