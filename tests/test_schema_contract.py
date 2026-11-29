"""Unit tests for the offline-parsing side of scripts/check_schema_contract.py.

No test here touches the network or a production database.
"""
import contextlib
import importlib.util
import io
import pathlib
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check_schema_contract.py"
spec = importlib.util.spec_from_file_location("check_schema_contract", SCRIPT)
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)

SCHEMA = {
    "orders": {"id", "restaurant_id", "telegram_user_id", "customer_contact", "order_channel", "total_amount", "created_at"},
    "order_items": {"id", "order_id", "menu_item_id", "quantity", "unit_price", "subtotal"},
    "menu_items": {"id", "name", "price", "is_available"},
    "modifier_groups": {"id", "menu_item_id", "is_active"},
    "modifier_options": {"id", "group_id", "restaurant_hint"},
    "payments": {"id", "order_id", "restaurant_id", "status"},
    "restaurants": {"id", "name", "manager_telegram_id"},
}


class SchemaContractParsingTests(unittest.TestCase):
    def test_openapi_definitions_become_table_columns(self):
        document = {"definitions": {
            "orders": {"type": "object", "properties": {"id": {}, "restaurant_id": {}}},
            "not_a_table": {"type": "object"},
        }}
        self.assertEqual(contract.schema_from_openapi(document), {
            "orders": {"id", "restaurant_id"},
        })

    def test_select_splits_top_level_columns_and_known_embeds(self):
        pairs = contract.parse_select(
            "id, restaurant_id, order_items(quantity, menu_items(name)), *, alias:id",
            "orders", SCHEMA,
        )
        self.assertIn(("orders", "id"), pairs)
        self.assertIn(("orders", "restaurant_id"), pairs)
        self.assertNotIn(("orders", "order_items"), pairs)  # relationship, not a column
        self.assertIn(("order_items", "quantity"), pairs)
        self.assertNotIn(("order_items", "menu_items"), pairs)
        self.assertIn(("menu_items", "name"), pairs)
        self.assertNotIn(("orders", "*"), pairs)
        self.assertNotIn(("orders", "alias:id"), pairs)

    def test_exact_bug_order_items_restaurant_id_is_reported(self):
        source = '''
async def find(db, restaurant_id):
    q = db.table("order_items").select("menu_item_id, quantity, menu_items(name)")
    q = q.eq("order_id", order_id).eq("restaurant_id", restaurant_id)
    return q.execute().data or []
'''
        mismatches = contract.find_mismatches({"main.py": source}, SCHEMA)
        self.assertEqual(len(mismatches), 1)
        self.assertIn("main.py:4", mismatches[0])
        self.assertIn("table=order_items", mismatches[0])
        self.assertIn("column=restaurant_id", mismatches[0])

    def test_clean_query_with_dotted_embed_filter_has_no_mismatch(self):
        source = '''
async def clean(db, restaurant_id):
    q = db.table("orders").select("id, order_items(quantity, menu_items(name))")
    q = q.eq("restaurant_id", restaurant_id).order("created_at DESC")
    return q.execute()
async def modifiers(db, restaurant_id):
    return db.table("modifier_options").select(
        "id, modifier_groups!inner(menu_item_id)"
    ).eq("modifier_groups.menu_items.restaurant_id", restaurant_id).execute()
'''
        self.assertEqual(contract.find_mismatches({"bot.py": source}, SCHEMA), [])
        self.assertEqual(contract.find_mismatches({"main.py": source}, SCHEMA), [])

    def test_write_keys_and_filter_methods_are_collected(self):
        source = '''
def write(db):
    db.table("payments").insert({"order_id": "x", "bogus_col": 1}).execute()
    db.table("payments").update({"status": "ok"}).eq("status", "pending").execute()
    db.table("orders").upsert({"id": "x"}).neq("restaurant_id", None).execute()
    db.table("orders").select("id").in_("id", []).gte("total_amount", 0).lte("total_amount", 9).is_("x", None).like("customer_contact", "a%")
'''
        mismatches = contract.find_mismatches({"main.py": source}, SCHEMA)
        self.assertEqual(len(mismatches), 2)
        self.assertTrue(any("column=bogus_col" in item for item in mismatches))
        self.assertTrue(any("column=x" in item for item in mismatches))

    def test_main_prints_mismatch_and_returns_one(self):
        with mock.patch.object(contract, "fetch_schema", return_value=SCHEMA), \
             mock.patch.object(contract, "SCAN_FILES", ("main.py",)):
            with tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / "main.py").write_text(
                    'q = db.table("orders").select("id").eq("restaurant_id", rid)\n',
                    encoding="utf-8",
                )
                with mock.patch.object(contract, "ROOT", root):
                    with contextlib.redirect_stdout(io.StringIO()) as clean:
                        clean_code = contract.main()
                    self.assertEqual(clean_code, 0)
                    self.assertEqual(clean.getvalue().strip(), "OK")

                    (root / "main.py").write_text(
                        'q = db.table("order_items").select("id").eq("restaurant_id", rid)\n',
                        encoding="utf-8",
                    )
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        bad_code = contract.main()
            self.assertEqual(bad_code, 1)
            self.assertIn("table=order_items", output.getvalue())
            self.assertIn("column=restaurant_id", output.getvalue())


if __name__ == "__main__":
    unittest.main()
