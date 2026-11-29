"""Copy prod's What's4Dinner data into the local dinner.db, for rehearsing a migration in dev.

    python -m backend.dinner.pull_prod [--base https://api.stable.guru] [--save before.json] [--save-only]

`--save` also writes what was fetched to a JSON snapshot (check_ingredients_migration compares
against one); `--save-only` writes just the snapshot and leaves the local dinner.db alone.

There's no direct access to the Railway volume, so this rebuilds the database from prod's
read-only GET endpoints, keeping every id (recipes, tags, plans, staples), so plan slots and
"staple:<id>" check-off keys still line up. It only ever reads from prod. The current local
dinner.db is moved aside to dinner.db.<timestamp>.bak first.

Not carried over: check-off state for weeks with no saved plan, or for items no longer on that
week's list. Prod never shows those, so the app never uses them.
"""

import argparse
import asyncio
import datetime
import json
import urllib.error
import urllib.request

from . import store


def _get(base: str, path: str):
    # The host refuses Python's default user agent; any ordinary one gets through.
    request = urllib.request.Request(f"{base}{path}", headers={"User-Agent": "dinner-pull/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _ingredients(base: str) -> list[dict] | None:
    """Prod's canonical list, or None from a prod that predates the ingredient-registry endpoint."""
    try:
        return _get(base, "/dinner/ingredient-registry")["ingredients"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def fetch(base: str) -> dict:
    plans = _get(base, "/dinner/plans")
    weeks = sorted({p["week_start"] for p in plans})
    return {
        "recipes": _get(base, "/dinner/recipes"),
        "ingredients": _ingredients(base),
        "registry": _get(base, "/dinner/tag-registry"),
        "preferences": _get(base, "/dinner/preferences")["tag_ids"],
        "plans": [_get(base, f"/dinner/plans/{p['id']}") for p in plans],
        "staples": _get(base, "/dinner/staples"),
        "shopping": {w: _get(base, f"/dinner/shopping-list?week={w}")["items"] for w in weeks},
    }


async def load(data: dict) -> None:
    await store.create_table()
    async with store.get_db() as db:
        for table in ("recipes", "meal_plan_slots", "meal_plans", "shopping_item_state",
                      "preferred_tags", "tags", "tag_categories", "staples"):
            await db.execute(f"DELETE FROM {table}")
        # create_table() just built (and seeded) the ingredients table: replace it with prod's, ids
        # kept, so recipe rows point at the same rows and section/type edits come along. A prod (or
        # snapshot) from before the endpoint has none: drop the table, and the next startup
        # re-migrates from the recipe names (edits made in prod are lost then).
        if data.get("ingredients") is None:
            await db.execute("DROP TABLE IF EXISTS ingredients")
        else:
            await db.execute("DELETE FROM ingredients")
            await db.executemany(
                "INSERT INTO ingredients (id, name, aliases, fdc_id, food_type, store_section) VALUES (?, ?, ?, ?, ?, ?)",
                [(i["id"], i["name"], json.dumps(i["aliases"]), i["fdc_id"], i["food_type"], i["store_section"])
                 for i in data["ingredients"]],
            )
        await db.executemany(
            "INSERT INTO recipes (id, name, servings, ingredients, steps, tags, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(r["id"], r["name"], r["servings"], json.dumps(r["ingredients"]), json.dumps(r["steps"]),
              json.dumps(r["tags"]), r["created_at"]) for r in data["recipes"]],
        )
        reg = data["registry"]
        await db.executemany("INSERT INTO tag_categories (id, name) VALUES (?, ?)",
                             [(c["id"], c["name"]) for c in reg["categories"]])
        tags = [t for c in reg["categories"] for t in c["tags"]] + reg["uncategorized"]
        await db.executemany("INSERT INTO tags (id, name, category_id) VALUES (?, ?, ?)",
                             [(t["id"], t["name"], t["category_id"]) for t in tags])
        await db.executemany("INSERT INTO preferred_tags (tag_id) VALUES (?)", [(i,) for i in data["preferences"]])
        for p in data["plans"]:
            await db.execute("INSERT INTO meal_plans (id, week_start, created_at) VALUES (?, ?, ?)",
                             (p["id"], p["week_start"], p["created_at"]))
            await db.executemany(
                """INSERT INTO meal_plan_slots
                   (plan_id, day, meal, servings, recipe_id, source, source_day, batch_servings, flagged)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(p["id"], s["day"], s["meal"], s["servings"], s["recipe_id"], s["source"], s["source_day"],
                  s["batch_servings"], int(s["flagged"])) for s in p["slots"]],
            )
        await db.executemany("INSERT INTO staples (id, name, quantity, unit) VALUES (?, ?, ?, ?)",
                             [(s["id"], s["name"], s["quantity"], s["unit"]) for s in data["staples"]])
        await db.executemany(
            "INSERT INTO shopping_item_state (week_start, item_key, status) VALUES (?, ?, ?)",
            [(w, i["key"], i["status"]) for w, items in data["shopping"].items() for i in items if i["status"]],
        )
        await db.commit()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="https://api.stable.guru")
    parser.add_argument("--save", help="also write the fetched data to this JSON file")
    parser.add_argument("--save-only", action="store_true", help="write the snapshot, leave dinner.db alone")
    args = parser.parse_args()
    data = fetch(args.base)  # fetch everything before touching the local file
    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        print(f"Snapshot written to {args.save}")
    if args.save_only:
        return
    if store.DB_PATH.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        store.DB_PATH.rename(store.DB_PATH.with_name(f"dinner.db.{stamp}.bak"))
    asyncio.run(load(data))
    print(f"Pulled into {store.DB_PATH}: {len(data['recipes'])} recipes, "
          f"{len(data['ingredients']) if data.get('ingredients') is not None else 'no (re-migrated)'} ingredients, "
          f"{len(data['plans'])} plans, "
          f"{len(data['staples'])} staples, "
          f"{sum(1 for items in data['shopping'].values() for i in items if i['status'])} check-offs")


if __name__ == "__main__":
    main()
