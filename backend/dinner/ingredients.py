"""Canonical ingredient list: one row per thing you buy, which recipes point at by id.

Each ingredient has a store section (where it sits in the store, for the shopping list), a food
type (FDC's food categories, so grouping and future recipe suggestions share one vocabulary), and
optionally a USDA FoodData Central `fdc_id` (for macros later). Our own items, such as a salad
kit, have no `fdc_id`. Aliases are other spellings that resolve to the ingredient on save
("rice" → "jasmine rice").

The starting list is `ingredients_seed.csv`, hand-checked against FDC Foundation Foods
(2026-10-29) and SR Legacy (2018-04).
"""

import csv
import json
import re
from pathlib import Path

SEED_PATH = Path(__file__).with_name("ingredients_seed.csv")

# Walk order through the store; the shopping list's "By aisle" view follows it. "Other" is where
# a name typed into a recipe for the first time lands until it's given a real section.
STORE_SECTIONS = [
    "Produce",
    "Meat & Poultry",
    "Deli",
    "Bakery",
    "Dairy & Eggs",
    "Pasta & Grains",
    "Canned & Jarred",
    "Sauces & Condiments",
    "Spices",
    "Snacks & Nuts",
    "Frozen",
    "Other",
]
OTHER_SECTION = "Other"

# FDC's food categories (SR Legacy food groups; Foundation Foods uses the same names). Our own
# items pick from this list too, so By type and later recipe suggestions share one vocabulary.
FOOD_TYPES = [
    "American Indian/Alaska Native Foods",
    "Baby Foods",
    "Baked Products",
    "Beef Products",
    "Beverages",
    "Breakfast Cereals",
    "Cereal Grains and Pasta",
    "Dairy and Egg Products",
    "Fast Foods",
    "Fats and Oils",
    "Finfish and Shellfish Products",
    "Fruits and Fruit Juices",
    "Lamb, Veal, and Game Products",
    "Legumes and Legume Products",
    "Meals, Entrees, and Side Dishes",
    "Nut and Seed Products",
    "Pork Products",
    "Poultry Products",
    "Restaurant Foods",
    "Sausages and Luncheon Meats",
    "Snacks",
    "Soups, Sauces, and Gravies",
    "Spices and Herbs",
    "Sweets",
    "Vegetables and Vegetable Products",
]


def ingredient_key(name: str) -> str:
    """Matching form of a name: trimmed, lowercased, inner whitespace collapsed."""
    return re.sub(r"\s+", " ", name).strip().lower()


def load_seed(path: Path = SEED_PATH) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            rows.append({
                "name": ingredient_key(r["name"]),
                "aliases": [ingredient_key(a) for a in r["aliases"].split("|") if a.strip()],
                "fdc_id": int(r["fdc_id"]) if r["fdc_id"] else None,
                "food_type": r["food_type"] or None,
                "store_section": r["store_section"],
            })
    return rows


def lookup(rows: list[dict]) -> dict[str, int]:
    """Matching key of every name and alias → ingredient id. Rows need id, name, aliases."""
    out: dict[str, int] = {}
    for r in rows:
        aliases = r["aliases"] if isinstance(r["aliases"], list) else json.loads(r["aliases"])
        for n in [r["name"], *aliases]:
            out.setdefault(ingredient_key(n), r["id"])
    return out


def rekey_state(state: list[tuple[str, str, str]], rename: dict[str, str]) -> list[tuple[str, str, str]]:
    """Shopping check-off rows (week, "name|unit", status) with names moved to canonical ones.

    `rename` maps old name keys to canonical names. Two old keys can land on one new key (two
    spellings of one ingredient); "checked" wins over "removed" then, so nothing silently drops
    off the list.
    """
    out: dict[tuple[str, str], str] = {}
    for week, key, status in state:
        if "|" in key:  # recipe lines; "staple:<id>" keys are left alone
            name, unit = key.split("|", 1)
            key = f"{ingredient_key(rename.get(name, name))}|{unit}"
        if out.get((week, key)) != "checked":
            out[(week, key)] = status
    return [(w, k, s) for (w, k), s in out.items()]
