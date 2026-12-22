# The built-in exercises and poses

The library `app/services/exercise_library.py` serves (docs/exercises.md). Written by
`scripts/exercises/build.py`; don't edit the JSON by hand.

## `poses.json`

Pose data from [Open Yoga Poses](https://github.com/syntithenai/open-yoga-poses), © Steve Ryan
and Open Yoga Poses contributors, licensed
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) (`LICENSE-poses`): **not** under
this repository's MIT licence. Anything made from this file is shared under the same licence.

From its `catalog.json` at commit `36b699fb4c7b05d707094539077a7270bc07f11e`, changed: some
fields left out (its `goodFor`, often cut off mid-word, among them), others renamed, difficulty
turned into three levels, muscles into a fixed list, and one entry listed twice left out.

## `exercises.json`

Names, muscles, equipment, level, category, mechanic and force from
[free-exercise-db](https://github.com/yuhonas/free-exercise-db) (the Unlicense: public domain) at
commit `a304abf2afcf2d2e89db658431f2a1ae52b5ebf1`.

**Its pictures and instructions are left out on purpose.** The project's README says not to
assume the pictures are public domain (they were
[collected from the web](https://github.com/wrkout/exercises.json/issues/305)), and its
instructions turn up word for word on bodybuilding.com, so its licence can't cover them. Don't
add either.
