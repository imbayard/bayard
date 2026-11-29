"""Canonical ingredients + the one-time migration. Run: python -m unittest backend.dinner.test_ingredients

Temp dinner.db per test — never the real data/dinner.db.
"""

import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import ingredients, routes, store
from fastapi.testclient import TestClient

from .test_tags import TempDB, run


def old_ing(name: str, qty: str = "", unit: str = "", optional: bool = False) -> dict:
    return {"qty": qty, "unit": unit, "name": name, "optional": optional}


class Migration(unittest.TestCase):
    """A pre-ingredients database (free-text names in recipe JSON) goes through create_table()."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "dinner.db"
        patcher = mock.patch.object(store, "DB_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db = sqlite3.connect(self.path)
        db.execute("""CREATE TABLE recipes (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                      servings REAL NOT NULL, ingredients TEXT NOT NULL DEFAULT '[]',
                      steps TEXT NOT NULL DEFAULT '[]', tags TEXT NOT NULL DEFAULT '[]',
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE shopping_item_state (week_start TEXT NOT NULL, item_key TEXT NOT NULL,
                      status TEXT NOT NULL, PRIMARY KEY (week_start, item_key))""")
        db.execute("INSERT INTO recipes (name, servings, ingredients) VALUES (?, ?, ?)", ("Quesadilla", 2, json.dumps([
            old_ing("Chicken", "1", "lb"), old_ing("Pepper", "1"), old_ing("  Shredded   cheese ", "1", "bag"),
            old_ing("Dragon fruit", "2"), old_ing(""), old_ing("Avocado", optional=True),
        ])))
        db.executemany("INSERT INTO shopping_item_state VALUES (?, ?, ?)", [
            ("2026-11-15", "chicken|lb", "checked"),
            ("2026-11-15", "pepper|", "removed"),
            ("2026-11-15", "staple:3", "checked"),
        ])
        db.commit()
        db.close()

    def test_recipes_point_at_canonical_ingredients(self):
        run(store.create_table())
        recipe = run(store.get_recipes())[0]
        self.assertEqual(
            [(i["name"], i["qty"], i["unit"], i["optional"]) for i in recipe["ingredients"]],
            [("chicken breast", "1", "lb", False), ("bell pepper", "1", "", False),
             ("shredded mexican cheese", "1", "bag", False), ("dragon fruit", "2", "", False),
             ("avocado", "", "", True)],  # the blank row is dropped
        )
        # Stored rows keep the canonical name too, so the pre-migration code can still read them.
        raw = json.loads(sqlite3.connect(self.path).execute("SELECT ingredients FROM recipes").fetchone()[0])
        self.assertTrue(all(isinstance(i["ingredient_id"], int) for i in raw))
        self.assertEqual([i["name"] for i in raw][:2], ["chicken breast", "bell pepper"])

    def test_unknown_names_become_our_own(self):
        run(store.create_table())
        by_name = {i["name"]: i for i in run(store.get_ingredients())}
        self.assertEqual(len(by_name), len(ingredients.load_seed()) + 1)
        own = by_name["dragon fruit"]
        self.assertEqual((own["fdc_id"], own["food_type"], own["store_section"]), (None, None, "Other"))
        self.assertEqual(by_name["chicken breast"]["fdc_id"], 171077)

    def test_check_off_state_follows_the_rename(self):
        run(store.create_table())
        self.assertEqual(run(store.get_shopping_state("2026-11-15")),
                         {"chicken breast|lb": "checked", "bell pepper|": "removed", "staple:3": "checked"})

    def test_backup_taken_and_rerun_is_a_no_op(self):
        run(store.create_table())
        backup = self.path.with_name("dinner.db.pre-ingredients.bak")
        old = json.loads(sqlite3.connect(backup).execute("SELECT ingredients FROM recipes").fetchone()[0])
        self.assertEqual(old[0]["name"], "Chicken")
        before = run(store.get_recipes())
        run(store.create_table())
        self.assertEqual(run(store.get_recipes()), before)

    def test_failure_leaves_the_database_untouched(self):
        with mock.patch.object(store, "rekey_state", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                run(store.create_table())
        db = sqlite3.connect(self.path)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'ingredients'").fetchone())
        self.assertEqual(json.loads(db.execute("SELECT ingredients FROM recipes").fetchone()[0])[0]["name"], "Chicken")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM shopping_item_state").fetchone()[0], 3)
        db.close()
        run(store.create_table())  # and a clean retry still works
        self.assertEqual(run(store.get_recipes())[0]["ingredients"][0]["name"], "chicken breast")


class Writes(TempDB):
    def test_saving_resolves_names_and_aliases(self):
        recipe_id = run(store.create_recipe("Bowl", 2, [old_ing("Rice", "1", "cup"), old_ing("Jasmine rice"),
                                                       old_ing("Tumeric"), old_ing("Yuzu kosho")], [], []))
        names = [i["name"] for i in run(store.get_recipe(recipe_id))["ingredients"]]
        self.assertEqual(names, ["jasmine rice", "jasmine rice", "turmeric", "yuzu kosho"])
        run(store.update_recipe(recipe_id, "Bowl", 2, [old_ing("yuzu  KOSHO")], [], []))
        self.assertEqual(sum(1 for i in run(store.get_ingredients()) if i["name"] == "yuzu kosho"), 1)

    def test_reads_go_by_id_not_the_stored_name(self):
        recipe_id = run(store.create_recipe("Bowl", 2, [old_ing("Rice")], [], []))
        async def rename():
            async with store.get_db() as db:
                await db.execute("UPDATE ingredients SET name = 'basmati rice' WHERE name = 'jasmine rice'")
                await db.commit()
        run(rename())
        self.assertEqual(run(store.get_recipe(recipe_id))["ingredients"][0]["name"], "basmati rice")

    def test_rows_saved_by_the_old_code_still_read(self):
        recipe_id = run(store.create_recipe("Bowl", 2, [], [], []))
        async def old_save():
            async with store.get_db() as db:
                await db.execute("UPDATE recipes SET ingredients = ? WHERE id = ?",
                                 (json.dumps([old_ing("Rice", "1", "cup")]), recipe_id))
                await db.commit()
        run(old_save())
        self.assertEqual(run(store.get_recipe(recipe_id))["ingredients"][0]["name"], "Rice")
        recipe = run(store.get_recipe(recipe_id))
        run(store.update_recipe(recipe_id, "Bowl", 2, recipe["ingredients"], [], []))  # re-save links it
        self.assertEqual(run(store.get_recipe(recipe_id))["ingredients"][0]["name"], "jasmine rice")

    def test_suggestions_are_canonical_names(self):
        self.assertEqual(run(store.suggest_ingredients("Froz")),
                         ["frozen bell peppers", "frozen corn", "frozen gnocchi"])

    def test_shopping_list_lines_carry_section_and_type(self):
        recipe_id = run(store.create_recipe("Tacos", 2, [old_ing("tortilla", "4"), old_ing("yuzu kosho")], [], []))
        run(store.save_plan("2026-11-22", [{"day": 0, "meal": "dinner", "servings": 2, "recipe_id": recipe_id,
                                           "source": "manual", "source_day": None, "batch_servings": None,
                                           "flagged": False}]))
        listed = run(routes.shopping_list(datetime.date(2026, 11, 22)))
        self.assertEqual(listed["sections"], ingredients.STORE_SECTIONS)
        lines = {i["name"]: (i["store_section"], i["food_type"]) for i in listed["items"]}
        self.assertEqual(lines, {"flour tortilla": ("Bakery", "Baked Products"), "yuzu kosho": ("Other", None)})


class Registry(TempDB):
    """Ingredient editor writes: rename, aliases, section/type, merge, delete."""

    WEEK = "2026-11-22"

    def ing(self, name: str) -> dict:
        return next(i for i in run(store.get_ingredient_registry())["ingredients"] if i["name"] == name)

    def assertStatus(self, status, coro):
        with self.assertRaises(store.RegistryError) as cm:
            run(coro)
        self.assertEqual(cm.exception.status, status)

    def stored_names(self, recipe_id: int) -> list[str]:
        async def read():
            async with store.get_db() as db:
                row = await (await db.execute("SELECT ingredients FROM recipes WHERE id = ?", (recipe_id,))).fetchone()
                return [i["name"] for i in json.loads(row["ingredients"])]
        return run(read())

    def test_rename_follows_recipes_and_check_offs(self):
        recipe_id = run(store.create_recipe("Bowl", 2, [old_ing("yuzu kosho", "1", "tsp")], [], []))
        run(store.set_shopping_state(self.WEEK, "yuzu kosho|tsp", "checked"))
        run(store.update_ingredient(self.ing("yuzu kosho")["id"], name="Yuzu  Paste"))
        self.assertEqual(run(store.get_recipe(recipe_id))["ingredients"][0]["name"], "yuzu paste")
        self.assertEqual(self.stored_names(recipe_id), ["yuzu paste"])  # rollback fallback kept current
        self.assertEqual(run(store.get_shopping_state(self.WEEK)), {"yuzu paste|tsp": "checked"})
        self.assertEqual(self.ing("yuzu paste")["aliases"], ["yuzu kosho"])  # old name still resolves
        run(store.create_recipe("Soup", 2, [old_ing("yuzu kosho")], [], []))
        self.assertEqual(self.ing("yuzu paste")["recipe_count"], 2)

    def test_names_and_aliases_owned_elsewhere_are_refused(self):
        rice = self.ing("jasmine rice")["id"]
        self.assertStatus(409, store.update_ingredient(rice, name="Turmeric"))
        self.assertStatus(409, store.update_ingredient(rice, aliases=["rice", "tumeric"]))  # turmeric's alias
        self.assertStatus(422, store.update_ingredient(rice, name="  "))
        self.assertStatus(404, store.update_ingredient(99999, name="x"))

    def test_section_and_type(self):
        run(store.create_recipe("Bowl", 2, [old_ing("yuzu kosho")], [], []))
        yid = self.ing("yuzu kosho")["id"]
        run(store.update_ingredient(yid, store_section="Sauces & Condiments", food_type="Spices and Herbs", set_type=True))
        self.assertEqual((self.ing("yuzu kosho")["store_section"], self.ing("yuzu kosho")["food_type"]),
                         ("Sauces & Condiments", "Spices and Herbs"))
        run(store.update_ingredient(yid, food_type=None, set_type=True))
        self.assertIsNone(self.ing("yuzu kosho")["food_type"])
        self.assertStatus(422, store.update_ingredient(yid, store_section="Aisle 9"))
        self.assertStatus(422, store.update_ingredient(yid, food_type="Stuff", set_type=True))

    def test_merge(self):
        a = run(store.create_recipe("Bowl", 2, [old_ing("chicken thighs", "1", "lb"), old_ing("rice")], [], []))
        b = run(store.create_recipe("Wrap", 2, [old_ing("chicken thighs", "1", "lb"), old_ing("chicken breast", "1", "lb")], [], []))
        run(store.set_shopping_state(self.WEEK, "chicken thighs|lb", "checked"))
        run(store.set_shopping_state(self.WEEK, "chicken breast|lb", "removed"))
        src, dst = self.ing("chicken thighs")["id"], self.ing("chicken breast")
        run(store.merge_ingredient(src, dst["id"]))
        self.assertEqual([i["name"] for i in run(store.get_recipe(a))["ingredients"]], ["chicken breast", "jasmine rice"])
        self.assertEqual(self.stored_names(b), ["chicken breast", "chicken breast"])  # both rows kept
        self.assertEqual(run(store.get_shopping_state(self.WEEK)), {"chicken breast|lb": "checked"})  # checked wins
        merged = self.ing("chicken breast")
        self.assertEqual(merged["aliases"], [*dst["aliases"], "chicken thighs"])
        self.assertEqual((merged["store_section"], merged["fdc_id"]), (dst["store_section"], dst["fdc_id"]))
        self.assertFalse(any(i["id"] == src for i in run(store.get_ingredients())))
        self.assertStatus(422, store.merge_ingredient(dst["id"], dst["id"]))

    def test_delete_only_unused(self):
        run(store.create_recipe("Bowl", 2, [old_ing("yuzu kosho")], [], []))
        self.assertStatus(409, store.delete_ingredient(self.ing("yuzu kosho")["id"]))
        run(store.delete_ingredient(self.ing("avocado")["id"]))
        self.assertFalse(any(i["name"] == "avocado" for i in run(store.get_ingredients())))

    def test_routes_answer_with_the_registry(self):
        client = TestClient(_app())
        yid = client.get("/dinner/ingredient-registry").json()["ingredients"][0]["id"]
        res = client.patch(f"/dinner/ingredient-registry/{yid}", json={"store_section": "Frozen"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(next(i for i in res.json()["ingredients"] if i["id"] == yid)["store_section"], "Frozen")
        self.assertEqual(client.patch(f"/dinner/ingredient-registry/{yid}", json={"store_section": "x"}).status_code, 422)
        self.assertIn("food_types", res.json())


def _app():
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(routes.router)
    return app


class Seed(unittest.TestCase):
    def test_seed_is_consistent(self):
        rows = ingredients.load_seed()
        keys = [n for r in rows for n in [r["name"], *r["aliases"]]]
        self.assertEqual(len(keys), len(set(keys)), "a name or alias appears twice")
        self.assertTrue({r["store_section"] for r in rows} <= set(ingredients.STORE_SECTIONS))
        self.assertTrue(all(r["food_type"] for r in rows), "every seed row has a food type")


if __name__ == "__main__":
    unittest.main()
