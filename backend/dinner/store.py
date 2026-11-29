import json
import logging
import sqlite3

from backend.config import DATA_DIR
from contextlib import asynccontextmanager

import aiosqlite

from .ingredients import FOOD_TYPES, OTHER_SECTION, STORE_SECTIONS, ingredient_key, load_seed, lookup, rekey_state
from .tags import (
    DINNER_TAG,
    LUNCH_TAG,
    MEAL_CATEGORY,
    PROTECTED_CATEGORIES,
    PROTECTED_TAGS,
    SEED,
    clean_name,
    tag_key,
)

DB_PATH = DATA_DIR / "dinner.db"
log = logging.getLogger(__name__)


class RegistryError(Exception):
    """Registry rule broken; `status` is the HTTP code the route should answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@asynccontextmanager
async def get_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(str(DB_PATH)) as db:
        db.row_factory = aiosqlite.Row
        yield db


async def create_table() -> None:
    async with get_db() as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS recipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                servings REAL NOT NULL,
                ingredients TEXT NOT NULL DEFAULT '[]',
                steps TEXT NOT NULL DEFAULT '[]',
                tags TEXT NOT NULL DEFAULT '[]',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Meal plans: every save is a new row, so past weeks stay as history.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS meal_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS meal_plan_slots (
                plan_id INTEGER NOT NULL REFERENCES meal_plans(id),
                day INTEGER NOT NULL,
                meal TEXT NOT NULL,
                servings INTEGER NOT NULL,
                recipe_id INTEGER,
                source TEXT,
                source_day INTEGER,
                batch_servings REAL,
                flagged INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (plan_id, day, meal)
            )"""
        )
        # Check-off state lives per week, not per plan, so re-saving the plan keeps it.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS shopping_item_state (
                week_start TEXT NOT NULL,
                item_key TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (week_start, item_key)
            )"""
        )
        # Tag registry. Recipes reference tags by name (JSON list), not by id.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS tag_categories (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE
            )"""
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                category_id INTEGER REFERENCES tag_categories(id)
            )"""
        )
        await _seed_registry(db)
        # Standing planner preferences: a row = that tag is selected by default. Each week's draft
        # starts from these in the browser; accepted plans don't store preferences.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS preferred_tags (
                tag_id INTEGER PRIMARY KEY REFERENCES tags(id)
            )"""
        )
        # Staples: week-to-week items outside any recipe. AUTOINCREMENT so a deleted staple's id
        # (and so its "staple:<id>" check-off key) is never reused.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS staples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                quantity TEXT,
                unit TEXT
            )"""
        )
        await db.commit()
    await _migrate_ingredients()


# --- Canonical ingredients ----------------------------------------------------------------------
# Recipes store ingredient rows as {qty, unit, name, ingredient_id, optional}. Writes resolve the
# typed name (or an alias) to an id, creating our own ingredient when it's new; reads take the name
# from the id. The stored `name` is the canonical name at save time, kept only so the code from
# before this migration can still read the data (a rollback is a plain redeploy). See ingredients.py.

INGREDIENTS_DDL = """
    CREATE TABLE ingredients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        aliases TEXT NOT NULL DEFAULT '[]',
        fdc_id INTEGER,
        food_type TEXT,
        store_section TEXT NOT NULL
    )"""


async def _migrate_ingredients() -> None:
    """One-time move from free-text ingredient names to the canonical list; runs at startup while
    the `ingredients` table doesn't exist yet. Snapshots the database to
    dinner.db.pre-ingredients.bak first, and does everything in one transaction, so a failure
    leaves the database as it was (and the app refuses to start rather than run half-migrated)."""
    async with get_db() as db:
        if await (await db.execute("SELECT 1 FROM sqlite_master WHERE name = 'ingredients'")).fetchone():
            return
        has_recipes = (await (await db.execute("SELECT COUNT(*) FROM recipes")).fetchone())[0] > 0
    if has_recipes:
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(DB_PATH.with_name("dinner.db.pre-ingredients.bak"))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()

    async with get_db() as db:
        await db.execute("BEGIN")
        await db.execute(INGREDIENTS_DDL)
        await db.executemany(
            "INSERT INTO ingredients (name, aliases, fdc_id, food_type, store_section) VALUES (?, ?, ?, ?, ?)",
            [(r["name"], json.dumps(r["aliases"]), r["fdc_id"], r["food_type"], r["store_section"])
             for r in load_seed()],
        )
        keys = await _ingredient_keys(db)
        names = await _ingredient_names(db)
        rename: dict[str, str] = {}  # old name key → canonical name, for the check-off state
        created = 0
        for row in await (await db.execute("SELECT id, ingredients FROM recipes")).fetchall():
            rows = []
            for ing in json.loads(row["ingredients"]):
                key = ingredient_key(ing.get("name", ""))
                if not key:
                    continue
                if key not in keys:
                    log.warning("ingredients migration: %r isn't in the seed list; added as our own", key)
                    created += 1
                ingredient_id = await _resolve_one(db, key, keys)
                names.setdefault(ingredient_id, key)
                rename[key] = names[ingredient_id]
                rows.append({"qty": ing.get("qty", ""), "unit": ing.get("unit", ""), "name": names[ingredient_id],
                             "ingredient_id": ingredient_id, "optional": ing.get("optional", False)})
            await db.execute("UPDATE recipes SET ingredients = ? WHERE id = ?", (json.dumps(rows), row["id"]))
        await _rekey_state(db, rename)
        await db.commit()
    if has_recipes:
        log.warning("ingredients migration done: %d recipe names mapped, %d added as our own", len(rename), created)


async def _ingredient_names(db: aiosqlite.Connection) -> dict[int, str]:
    return {row["id"]: row["name"] for row in await (await db.execute("SELECT id, name FROM ingredients")).fetchall()}


async def _ingredient_keys(db: aiosqlite.Connection) -> dict[str, int]:
    rows = await (await db.execute("SELECT id, name, aliases FROM ingredients")).fetchall()
    return lookup([dict(r) for r in rows])


async def _resolve_one(db: aiosqlite.Connection, key: str, keys: dict[str, int]) -> int:
    """Ingredient id for a name's matching key (names, then aliases). A new name becomes our own
    ingredient (no fdc_id, section Other) and joins `keys`."""
    if key not in keys:
        cursor = await db.execute("INSERT INTO ingredients (name, store_section) VALUES (?, ?)", (key, OTHER_SECTION))
        keys[key] = cursor.lastrowid
    return keys[key]


async def _resolve(db: aiosqlite.Connection, ingredients: list[dict]) -> str:
    """Typed recipe ingredient rows → stored JSON, names resolved to ingredients. Blank names are dropped."""
    keys = await _ingredient_keys(db)
    names = await _ingredient_names(db)
    rows = []
    for ing in ingredients:
        key = ingredient_key(ing["name"])
        if key:
            ingredient_id = await _resolve_one(db, key, keys)
            rows.append({"qty": ing["qty"], "unit": ing["unit"], "name": names.get(ingredient_id, key),
                         "ingredient_id": ingredient_id, "optional": ing.get("optional", False)})
    return json.dumps(rows)


async def _rekey_state(db: aiosqlite.Connection, rename: dict[str, str]) -> None:
    """Move shopping check-offs (every week) from old name keys to new names; see rekey_state."""
    state = await (await db.execute("SELECT week_start, item_key, status FROM shopping_item_state")).fetchall()
    await db.execute("DELETE FROM shopping_item_state")
    await db.executemany(
        "INSERT INTO shopping_item_state (week_start, item_key, status) VALUES (?, ?, ?)",
        rekey_state([tuple(r) for r in state], rename),
    )


async def get_ingredients() -> list[dict]:
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM ingredients ORDER BY name")
        return [dict(row) | {"aliases": json.loads(row["aliases"])} for row in await cursor.fetchall()]


# --- Ingredient registry ------------------------------------------------------------------------
# Edits to the canonical list. A rename or merge rewrites the recipe rows' stored fallback name
# (so a rollback still reads them) and moves shopping check-offs to the new `name|unit` keys.


async def get_ingredient_registry() -> dict:
    """Every ingredient with `recipe_count`, plus the section and type vocabularies."""
    counts: dict[int, int] = {}
    async with get_db() as db:
        for row in await (await db.execute("SELECT ingredients FROM recipes")).fetchall():
            for i in {i.get("ingredient_id") for i in json.loads(row["ingredients"])}:
                counts[i] = counts.get(i, 0) + 1
    return {
        "ingredients": [i | {"recipe_count": counts.get(i["id"], 0)} for i in await get_ingredients()],
        "sections": STORE_SECTIONS,
        "food_types": FOOD_TYPES,
    }


async def _fetch_ingredient(db: aiosqlite.Connection, ingredient_id: int) -> dict:
    row = await (await db.execute("SELECT * FROM ingredients WHERE id = ?", (ingredient_id,))).fetchone()
    if row is None:
        raise RegistryError(404, "Ingredient not found.")
    return dict(row) | {"aliases": json.loads(row["aliases"])}


async def _repoint_recipes(db: aiosqlite.Connection, old_id: int, new_id: int, name: str) -> None:
    """Recipe rows on `old_id` → `new_id`, stored name refreshed. Same id = a rename."""
    for row in await (await db.execute("SELECT id, ingredients FROM recipes")).fetchall():
        rows = json.loads(row["ingredients"])
        if any(i.get("ingredient_id") == old_id for i in rows):
            rows = [i | {"ingredient_id": new_id, "name": name} if i.get("ingredient_id") == old_id else i for i in rows]
            await db.execute("UPDATE recipes SET ingredients = ? WHERE id = ?", (json.dumps(rows), row["id"]))


async def update_ingredient(ingredient_id: int, name: str | None = None, aliases: list[str] | None = None,
                            store_section: str | None = None, food_type: str | None = None,
                            set_type: bool = False) -> None:
    """Change any of name, aliases, section, type (`set_type`; None = no type). A rename keeps
    the old name as an alias. A name or alias that's another ingredient's is refused: merge instead."""
    async with get_db() as db:
        ing = await _fetch_ingredient(db, ingredient_id)
        if store_section is not None and store_section not in STORE_SECTIONS:
            raise RegistryError(422, f"“{store_section}” isn't a store section.")
        if set_type and food_type is not None and food_type not in FOOD_TYPES:
            raise RegistryError(422, f"“{food_type}” isn't a food type.")
        new_name = ing["name"] if name is None else ingredient_key(name)
        if not new_name:
            raise RegistryError(422, "Name is required.")
        new_aliases = ing["aliases"] if aliases is None else [ingredient_key(a) for a in aliases]
        if new_name != ing["name"]:
            new_aliases = [*new_aliases, ing["name"]]
        new_aliases = [a for a in dict.fromkeys(new_aliases) if a and a != new_name]

        others = await (await db.execute("SELECT id, name, aliases FROM ingredients WHERE id != ?",
                                         (ingredient_id,))).fetchall()
        taken = lookup([dict(r) for r in others])
        other_names = {r["id"]: r["name"] for r in others}
        for n in [new_name, *new_aliases]:
            if n in taken:
                raise RegistryError(409, f"“{n}” is already {other_names[taken[n]]}. Merge instead.")

        await db.execute(
            "UPDATE ingredients SET name = ?, aliases = ?, store_section = ?, food_type = ? WHERE id = ?",
            (new_name, json.dumps(new_aliases), store_section or ing["store_section"],
             food_type if set_type else ing["food_type"], ingredient_id),
        )
        if new_name != ing["name"]:
            await _repoint_recipes(db, ingredient_id, ingredient_id, new_name)
            await _rekey_state(db, {ing["name"]: new_name})
        await db.commit()


async def merge_ingredient(ingredient_id: int, into_id: int) -> None:
    """Fold one ingredient into another: recipes and check-offs move over, its name and aliases
    become the target's aliases, and it's deleted. The target keeps its section, type and FDC id."""
    if ingredient_id == into_id:
        raise RegistryError(422, "Can't merge an ingredient into itself.")
    async with get_db() as db:
        src = await _fetch_ingredient(db, ingredient_id)
        dst = await _fetch_ingredient(db, into_id)
        aliases = [a for a in dict.fromkeys([*dst["aliases"], src["name"], *src["aliases"]]) if a != dst["name"]]
        await db.execute("DELETE FROM ingredients WHERE id = ?", (ingredient_id,))
        await db.execute("UPDATE ingredients SET aliases = ? WHERE id = ?", (json.dumps(aliases), into_id))
        await _repoint_recipes(db, ingredient_id, into_id, dst["name"])
        await _rekey_state(db, {src["name"]: dst["name"]})
        await db.commit()


async def delete_ingredient(ingredient_id: int) -> None:
    """Only an ingredient no recipe uses; one in use has to be merged instead."""
    async with get_db() as db:
        ing = await _fetch_ingredient(db, ingredient_id)
        for row in await (await db.execute("SELECT ingredients FROM recipes")).fetchall():
            if any(i.get("ingredient_id") == ingredient_id for i in json.loads(row["ingredients"])):
                raise RegistryError(409, f"“{ing['name']}” is used in recipes. Merge it instead.")
        await db.execute("DELETE FROM ingredients WHERE id = ?", (ingredient_id,))
        await db.commit()


async def _category_id(db: aiosqlite.Connection, name: str) -> int:
    await db.execute("INSERT OR IGNORE INTO tag_categories (name) VALUES (?)", (name,))
    cursor = await db.execute("SELECT id FROM tag_categories WHERE name = ?", (name,))
    return (await cursor.fetchone())["id"]


async def _seed_registry(db: aiosqlite.Connection) -> None:
    """Starter tags only into an empty registry (never clobbers edits); protected rows always."""
    cursor = await db.execute("SELECT COUNT(*) FROM tags")
    if (await cursor.fetchone())[0] == 0:
        for category, names in SEED.items():
            category_id = await _category_id(db, category) if category else None
            await db.executemany(
                "INSERT OR IGNORE INTO tags (name, category_id) VALUES (?, ?)",
                [(n, category_id) for n in names],
            )
    meal_id = await _category_id(db, MEAL_CATEGORY)
    await db.executemany("INSERT OR IGNORE INTO tags (name) VALUES (?)", [(t,) for t in PROTECTED_TAGS])
    await db.execute(
        "UPDATE tags SET category_id = ? WHERE name IN (?, ?)", (meal_id, LUNCH_TAG, DINNER_TAG)
    )


def _row_to_recipe(row: aiosqlite.Row, names: dict[int, str]) -> dict:
    d = dict(row)
    # A row without an id was saved by the pre-migration code (only after a rollback); it shows its
    # stored name and gets an id the next time the recipe is saved.
    d["ingredients"] = [
        {"qty": i["qty"], "unit": i["unit"], "name": names.get(i.get("ingredient_id"), i.get("name", "")),
         "optional": i.get("optional", False), "ingredient_id": i.get("ingredient_id")}
        for i in json.loads(d["ingredients"])
    ]
    d["steps"] = json.loads(d["steps"])
    d["tags"] = json.loads(d["tags"])
    return d


async def create_recipe(
    name: str, servings: float, ingredients: list[dict], steps: list[str], tags: list[str]
) -> int:
    async with get_db() as db:
        cursor = await db.execute(
            "INSERT INTO recipes (name, servings, ingredients, steps, tags) VALUES (?, ?, ?, ?, ?)",
            (name, servings, await _resolve(db, ingredients), json.dumps(steps), json.dumps(tags)),
        )
        await db.commit()
        return cursor.lastrowid


async def get_recipes() -> list[dict]:
    async with get_db() as db:
        names = await _ingredient_names(db)
        cursor = await db.execute("SELECT * FROM recipes ORDER BY name")
        return [_row_to_recipe(row, names) for row in await cursor.fetchall()]


async def get_recipe(recipe_id: int) -> dict | None:
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,))
        row = await cursor.fetchone()
        return _row_to_recipe(row, await _ingredient_names(db)) if row else None


async def update_recipe(
    recipe_id: int, name: str, servings: float, ingredients: list[dict], steps: list[str], tags: list[str]
) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE recipes SET name = ?, servings = ?, ingredients = ?, steps = ?, tags = ? WHERE id = ?",
            (name, servings, await _resolve(db, ingredients), json.dumps(steps), json.dumps(tags), recipe_id),
        )
        await db.commit()


async def delete_recipe(recipe_id: int) -> None:
    async with get_db() as db:
        await db.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
        await db.commit()


async def suggest_ingredients(prefix: str) -> list[str]:
    """Canonical ingredient names, prefix-matched (aliases aren't offered; they resolve on save)."""
    prefix = ingredient_key(prefix)
    return [i["name"] for i in await get_ingredients() if i["name"].startswith(prefix)]


async def suggest_tags(prefix: str) -> list[dict]:
    """Registry tags first (even if unused yet, with their category), then free-form ones seen
    across recipes. Each item: {"name", "category"} — category is None when uncategorized/free-form."""
    categories = await tag_categories()
    registered = {tag_key(t) for t in categories}
    prefix = tag_key(prefix)
    registry = [
        {"name": t, "category": c}
        for t, c in sorted(categories.items(), key=lambda kv: kv[0].lower())
        if tag_key(t).startswith(prefix)
    ]
    seen = {tag_key(t): t for r in await get_recipes() for t in r["tags"]}
    others = sorted(
        (t for k, t in seen.items() if k not in registered and k.startswith(prefix)), key=str.lower
    )
    return registry + [{"name": t, "category": None} for t in others]


# --- Tag registry -----------------------------------------------------------------------------
# Reads hand plain data to the route layer (planner.py stays I/O-free). Writes enforce the
# protected rows and cascade name changes into recipes.tags inside the same transaction.


async def registry_names() -> list[str]:
    """Canonical spellings of every registry tag — pass to tags.normalize_tags()."""
    return list(await tag_categories())


async def tag_categories() -> dict[str, str | None]:
    """Registry tag name → its category name (None if uncategorized)."""
    async with get_db() as db:
        cursor = await db.execute(
            """SELECT t.name, c.name AS category FROM tags t
               LEFT JOIN tag_categories c ON c.id = t.category_id ORDER BY t.id"""
        )
        return {row["name"]: row["category"] for row in await cursor.fetchall()}


async def get_registry() -> dict:
    """Editor/checklist view: categories (with their tags), uncategorized tags, and free-form
    tags in use. Tags carry `recipe_count` so the UI can confirm deletes."""
    counts: dict[str, int] = {}
    spelling: dict[str, str] = {}
    for r in await get_recipes():
        for k in {tag_key(t) for t in r["tags"]}:
            counts[k] = counts.get(k, 0) + 1
        for t in r["tags"]:
            spelling.setdefault(tag_key(t), t)
    protected_tags = {tag_key(t) for t in PROTECTED_TAGS}
    protected_cats = {tag_key(c) for c in PROTECTED_CATEGORIES}
    async with get_db() as db:
        cats = await (await db.execute("SELECT id, name FROM tag_categories ORDER BY id")).fetchall()
        tags = await (await db.execute("SELECT id, name, category_id FROM tags ORDER BY id")).fetchall()
    out_tags = [
        dict(t) | {"protected": tag_key(t["name"]) in protected_tags, "recipe_count": counts.get(tag_key(t["name"]), 0)}
        for t in tags
    ]
    registered = {tag_key(t["name"]) for t in tags}
    return {
        "categories": [
            dict(c)
            | {
                "protected": tag_key(c["name"]) in protected_cats,
                "tags": [t for t in out_tags if t["category_id"] == c["id"]],
            }
            for c in cats
        ],
        "uncategorized": [t for t in out_tags if t["category_id"] is None],
        "free_form": sorted(
            ({"name": spelling[k], "recipe_count": n} for k, n in counts.items() if k not in registered),
            key=lambda t: t["name"].lower(),
        ),
    }


async def _rewrite_recipe_tags(db: aiosqlite.Connection, old: str, new: str | None) -> int:
    """Replace (or with None, strip) every spelling of `old` in recipes.tags. Returns recipes touched."""
    key = tag_key(old)
    touched = 0
    for row in await (await db.execute("SELECT id, tags FROM recipes")).fetchall():
        tags = json.loads(row["tags"])
        if not any(tag_key(t) == key for t in tags):
            continue
        rewritten = [new if tag_key(t) == key else t for t in tags]
        rewritten = list(dict.fromkeys(t for t in rewritten if t is not None))
        if rewritten != tags:
            await db.execute("UPDATE recipes SET tags = ? WHERE id = ?", (json.dumps(rewritten), row["id"]))
            touched += 1
    return touched


async def _fetch(db: aiosqlite.Connection, table: str, row_id: int) -> aiosqlite.Row:
    row = await (await db.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,))).fetchone()
    if row is None:
        raise RegistryError(404, "Tag not found." if table == "tags" else "Category not found.")
    return row


async def _check_free(db: aiosqlite.Connection, table: str, name: str, row_id: int | None = None) -> str:
    """Cleaned name, or RegistryError if empty or another row already has it (case-insensitive)."""
    name = clean_name(name)
    if not name:
        raise RegistryError(422, "Name is required.")
    row = await (await db.execute(f"SELECT id FROM {table} WHERE name = ?", (name,))).fetchone()
    if row is not None and row["id"] != row_id:
        raise RegistryError(409, f"“{name}” already exists.")
    return name


def _protected_tag(name: str) -> bool:
    return tag_key(name) in {tag_key(t) for t in PROTECTED_TAGS}


def _protected_category(name: str) -> bool:
    return tag_key(name) in {tag_key(c) for c in PROTECTED_CATEGORIES}


async def create_tag(name: str, category_id: int | None = None) -> int:
    """Add a tag. Naming a free-form tag already in use adopts it: recipes take the new spelling."""
    async with get_db() as db:
        name = await _check_free(db, "tags", name)
        if category_id is not None:
            await _fetch(db, "tag_categories", category_id)
        cursor = await db.execute("INSERT INTO tags (name, category_id) VALUES (?, ?)", (name, category_id))
        await _rewrite_recipe_tags(db, name, name)
        await db.commit()
        return cursor.lastrowid


async def update_tag(tag_id: int, name: str | None = None, category_id: int | None = None,
                     set_category: bool = False) -> None:
    """Rename (cascades to recipes) and/or move to a category (`set_category`; None = uncategorized).
    Protected tags can't be renamed or recategorized."""
    async with get_db() as db:
        tag = await _fetch(db, "tags", tag_id)
        if _protected_tag(tag["name"]):
            raise RegistryError(400, f"“{tag['name']}” is a built-in tag and can't be changed.")
        if set_category:
            if category_id is not None:
                await _fetch(db, "tag_categories", category_id)
            await db.execute("UPDATE tags SET category_id = ? WHERE id = ?", (category_id, tag_id))
        if name is not None:
            name = await _check_free(db, "tags", name, tag_id)
            await db.execute("UPDATE tags SET name = ? WHERE id = ?", (name, tag_id))
            await _rewrite_recipe_tags(db, tag["name"], name)
            await _rewrite_recipe_tags(db, name, name)  # free-form spellings of the new name merge in
        await db.commit()


async def delete_tag(tag_id: int) -> int:
    """Remove a tag from the registry and strip it from every recipe. Returns recipes touched."""
    async with get_db() as db:
        tag = await _fetch(db, "tags", tag_id)
        if _protected_tag(tag["name"]):
            raise RegistryError(400, f"“{tag['name']}” is a built-in tag and can't be deleted.")
        await db.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
        await db.execute("DELETE FROM preferred_tags WHERE tag_id = ?", (tag_id,))
        touched = await _rewrite_recipe_tags(db, tag["name"], None)
        await db.commit()
        return touched


async def create_category(name: str) -> int:
    async with get_db() as db:
        name = await _check_free(db, "tag_categories", name)
        cursor = await db.execute("INSERT INTO tag_categories (name) VALUES (?)", (name,))
        await db.commit()
        return cursor.lastrowid


async def rename_category(category_id: int, name: str) -> None:
    async with get_db() as db:
        category = await _fetch(db, "tag_categories", category_id)
        if _protected_category(category["name"]):
            raise RegistryError(400, f"“{category['name']}” is a built-in category and can't be renamed.")
        name = await _check_free(db, "tag_categories", name, category_id)
        await db.execute("UPDATE tag_categories SET name = ? WHERE id = ?", (name, category_id))
        await db.commit()


async def delete_category(category_id: int) -> None:
    """Delete a category; its tags stay, uncategorized."""
    async with get_db() as db:
        category = await _fetch(db, "tag_categories", category_id)
        if _protected_category(category["name"]):
            raise RegistryError(400, f"“{category['name']}” is a built-in category and can't be deleted.")
        await db.execute("UPDATE tags SET category_id = NULL WHERE category_id = ?", (category_id,))
        await db.execute("DELETE FROM tag_categories WHERE id = ?", (category_id,))
        await db.commit()


async def get_preferences() -> list[int]:
    """Default preference picks: selected tag ids."""
    async with get_db() as db:
        cursor = await db.execute("SELECT tag_id FROM preferred_tags ORDER BY tag_id")
        return [row["tag_id"] for row in await cursor.fetchall()]


async def set_preferences(tag_ids: list[int]) -> None:
    """Replace the defaults. Ids that aren't registry tags are dropped."""
    async with get_db() as db:
        await db.execute("DELETE FROM preferred_tags")
        await db.executemany(
            "INSERT OR IGNORE INTO preferred_tags (tag_id) SELECT id FROM tags WHERE id = ?",
            [(i,) for i in tag_ids],
        )
        await db.commit()


async def pref_groups(tag_ids: list[int]) -> dict[str, set[str]]:
    """Selected tag ids → {category: {tag names}}, the planner's `prefs`. Uncategorized tags and
    the `meal` category are ignored: meal pools are the planner's own rule, not a preference."""
    if not tag_ids:
        return {}
    async with get_db() as db:
        cursor = await db.execute(
            f"""SELECT t.name, c.name AS category FROM tags t JOIN tag_categories c ON c.id = t.category_id
                WHERE t.id IN ({",".join("?" * len(tag_ids))})""",
            tag_ids,
        )
        groups: dict[str, set[str]] = {}
        for row in await cursor.fetchall():
            if not _protected_category(row["category"]):
                groups.setdefault(row["category"], set()).add(row["name"])
        return groups


async def save_plan(week_start: str, slots: list[dict]) -> int:
    async with get_db() as db:
        cursor = await db.execute("INSERT INTO meal_plans (week_start) VALUES (?)", (week_start,))
        plan_id = cursor.lastrowid
        await db.executemany(
            """INSERT INTO meal_plan_slots
               (plan_id, day, meal, servings, recipe_id, source, source_day, batch_servings, flagged)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (plan_id, s["day"], s["meal"], s["servings"], s["recipe_id"], s["source"],
                 s["source_day"], s["batch_servings"], int(s["flagged"]))
                for s in slots
            ],
        )
        await db.commit()
        return plan_id


async def get_plans(week_start: str | None = None) -> list[dict]:
    """Saved plans, newest first — optionally just the ones for one week."""
    query = "SELECT * FROM meal_plans"
    params: tuple = ()
    if week_start:
        query += " WHERE week_start = ?"
        params = (week_start,)
    async with get_db() as db:
        cursor = await db.execute(query + " ORDER BY id DESC", params)
        return [dict(row) for row in await cursor.fetchall()]


async def get_plan(plan_id: int) -> dict | None:
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM meal_plans WHERE id = ?", (plan_id,))
        plan = await cursor.fetchone()
        if plan is None:
            return None
        cursor = await db.execute(
            "SELECT * FROM meal_plan_slots WHERE plan_id = ? ORDER BY meal DESC, day", (plan_id,)
        )
        slots = [dict(row) | {"flagged": bool(row["flagged"])} for row in await cursor.fetchall()]
        for s in slots:
            del s["plan_id"]
        return dict(plan) | {"slots": slots}


async def get_staples() -> list[dict]:
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM staples ORDER BY name COLLATE NOCASE, id")
        return [dict(row) for row in await cursor.fetchall()]


async def get_staple(staple_id: int) -> dict | None:
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM staples WHERE id = ?", (staple_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def create_staple(name: str, quantity: str | None, unit: str | None) -> int:
    async with get_db() as db:
        cursor = await db.execute(
            "INSERT INTO staples (name, quantity, unit) VALUES (?, ?, ?)", (name, quantity, unit)
        )
        await db.commit()
        return cursor.lastrowid


async def update_staple(staple_id: int, name: str, quantity: str | None, unit: str | None) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE staples SET name = ?, quantity = ?, unit = ? WHERE id = ?", (name, quantity, unit, staple_id)
        )
        await db.commit()


async def delete_staple(staple_id: int) -> None:
    async with get_db() as db:
        await db.execute("DELETE FROM staples WHERE id = ?", (staple_id,))
        await db.commit()


async def get_shopping_state(week_start: str) -> dict[str, str]:
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT item_key, status FROM shopping_item_state WHERE week_start = ?", (week_start,)
        )
        return {row["item_key"]: row["status"] for row in await cursor.fetchall()}


async def set_shopping_state(week_start: str, item_key: str, status: str | None) -> None:
    async with get_db() as db:
        if status is None:
            await db.execute(
                "DELETE FROM shopping_item_state WHERE week_start = ? AND item_key = ?", (week_start, item_key)
            )
        else:
            await db.execute(
                """INSERT INTO shopping_item_state (week_start, item_key, status) VALUES (?, ?, ?)
                   ON CONFLICT (week_start, item_key) DO UPDATE SET status = excluded.status""",
                (week_start, item_key, status),
            )
        await db.commit()
