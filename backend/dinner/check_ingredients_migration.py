"""Check the canonical-ingredients migration: a pre-migration snapshot against migrated data.

    python -m backend.dinner.check_ingredients_migration before.json [--after local|https://api.stable.guru]

`before.json` comes from `pull_prod --save` (taken before migrating). `--after local` (default)
reads the local dinner.db through the route functions; a URL reads that server's API, read-only.

Everything must match except ingredient names, which must have moved to their canonical names
(seed name or alias → name): recipes, saved plans, and each saved week's shopping list, check-off
state included. Exits non-zero on any difference.
"""

import argparse
import asyncio
import datetime
import json
import sys

from . import pull_prod, routes
from .ingredients import ingredient_key, load_seed


async def _after(source: str) -> dict:
    if source != "local":
        return pull_prod.fetch(source)
    plans = await routes.list_plans(None)
    weeks = sorted({p["week_start"] for p in plans})
    return json.loads(json.dumps({
        "recipes": await routes.list_recipes(),
        "plans": [await routes.get_plan(p["id"]) for p in plans],
        "shopping": {w: (await routes.shopping_list(datetime.date.fromisoformat(w)))["items"] for w in weeks},
    }, default=str))


def compare(before: dict, after: dict) -> tuple[list[str], int]:
    canon = {n: r["name"] for r in load_seed() for n in [r["name"], *r["aliases"]]}
    fix = lambda n: canon.get(ingredient_key(n), ingredient_key(n))
    problems: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        if not ok:
            problems.append(f"{label}: {detail}")

    after_recipes = {r["id"]: r for r in after["recipes"]}
    check("recipe ids", set(after_recipes) == {r["id"] for r in before["recipes"]})
    for b in before["recipes"]:
        a = after_recipes.get(b["id"])
        if a is None:
            continue
        for f in ("name", "servings", "steps", "tags", "created_at"):
            check(f"recipe {b['id']} {f}", b[f] == a[f], f"{b[f]!r} != {a[f]!r}")
        want = [(fix(i["name"]), i["qty"], i["unit"], i.get("optional", False)) for i in b["ingredients"] if i["name"].strip()]
        got = [(i["name"], i["qty"], i["unit"], i["optional"]) for i in a["ingredients"]]
        check(f"recipe {b['id']} ingredients", want == got, f"\n  want {want}\n  got  {got}")

    check("plans", before["plans"] == after["plans"])

    lines = 0
    for week, items in before["shopping"].items():
        after_items = {i["key"]: i for i in after["shopping"].get(week, [])}
        check(f"{week} line count", len(items) == len(after_items), f"{len(items)} != {len(after_items)}")
        for b in items:
            key = b["key"] if b.get("staple") else f"{fix(b['name'])}|{b['unit'].lower()}"
            a = after_items.get(key)
            if a is None:
                check(f"{week} {b['key']}", False, f"missing (expected as {key})")
                continue
            lines += 1
            for f in ("qty", "unit", "optional", "sources", "status"):
                check(f"{week} {b['key']} {f}", b[f] == a[f], f"{b[f]!r} != {a[f]!r}")
            if not b.get("staple"):
                check(f"{week} {key} aisle", a.get("store_section") not in (None, "Other"), repr(a.get("store_section")))
    return problems, lines


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("before")
    parser.add_argument("--after", default="local")
    args = parser.parse_args()
    with open(args.before, encoding="utf-8") as f:
        before = json.load(f)
    problems, lines = compare(before, asyncio.run(_after(args.after)))
    print(f"{len(before['recipes'])} recipes, {len(before['plans'])} plans, {lines} shopping lines compared")
    print("\n".join(problems) or "OK: no differences beyond the canonical renames")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
