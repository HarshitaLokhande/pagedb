"""
Tests for the Flask web UI and B+ tree structure export.

Uses Flask's test client — we never start a real HTTP server here.
"""

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from pagedb_core.btree import BPlusTree
from pagedb_core.database import Database
from pagedb_core.errors import UnknownTableError
from pagedb_core.pager import Pager
from pagedb_core.web import create_app, main as web_main


class TestExportStructure(unittest.TestCase):
    """BPlusTree.export_structure() is read-only and returns plain data."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)
        wal = self.path + "-wal"
        if os.path.exists(wal):
            os.remove(wal)

    def test_export_structure_single_leaf(self):
        pager = Pager(self.path)
        try:
            tree = BPlusTree(pager)
            tree.insert(10, b"ten")
            tree.insert(20, b"twenty")
            tree.insert(5, b"five")

            data = tree.export_structure()

            self.assertEqual(data["root"], tree.root)
            self.assertEqual(data["height"], 1)
            self.assertEqual(len(data["nodes"]), 1)

            node = data["nodes"][0]
            self.assertEqual(node["page"], tree.root)
            self.assertEqual(node["type"], "leaf")
            self.assertEqual(node["keys"], [5, 10, 20])
            self.assertEqual(node["next_leaf"], 0)
            # Leaves export keys only — no values field.
            self.assertNotIn("values", node)
            self.assertNotIn("children", node)
        finally:
            pager.close()

    def test_export_structure_does_not_change_file(self):
        pager = Pager(self.path)
        try:
            tree = BPlusTree(pager)
            for k in range(50):
                tree.insert(k, f"v{k}".encode())
            pager.commit()
        finally:
            pager.close()

        before = open(self.path, "rb").read()

        pager = Pager(self.path)
        try:
            tree = BPlusTree(pager)
            data = tree.export_structure()
            self.assertGreaterEqual(len(data["nodes"]), 1)
            self.assertIn("root", data)
            self.assertIn("height", data)
        finally:
            pager.close()

        after = open(self.path, "rb").read()
        self.assertEqual(before, after)


class TestDatabaseExportTree(unittest.TestCase):
    """Database.export_tree(table_name) wraps the B+ tree export."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self):
        for name in (self.path, self.path + "-wal"):
            if os.path.exists(name):
                os.remove(name)

    def test_export_tree_matches_inserted_keys(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, label TEXT)")
            for i in (3, 1, 2, 5, 4):
                db.execute(f"INSERT INTO items VALUES ({i}, 'n{i}')")

            data = db.export_tree("items")
            self.assertEqual(data["root"], db.trees["items"].root)

            leaf_keys = []
            for node in data["nodes"]:
                if node["type"] == "leaf":
                    leaf_keys.extend(node["keys"])
            self.assertEqual(sorted(leaf_keys), [1, 2, 3, 4, 5])
        finally:
            db.close()

    def test_export_tree_unknown_table(self):
        db = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError) as ctx:
                db.export_tree("nope")
            self.assertIn("nope", str(ctx.exception).lower())
        finally:
            db.close()


class TestWebAPI(unittest.TestCase):
    """Flask routes via the test client."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)
        self.app = create_app(self.db)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.db.close()
        for name in (self.path, self.path + "-wal"):
            if os.path.exists(name):
                os.remove(name)

    def test_index_serves_html(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"textarea", resp.data.lower())
        self.assertIn(b"sql", resp.data.lower())
        self.assertIn(b"Load sample data", resp.data)

    def test_execute_returns_rows(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE users (id INT, name TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO users VALUES (1, 'Alice')"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO users VALUES (2, 'Bob')"},
        )

        resp = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM users"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertEqual(data["columns"], ["id", "name"])
        # JSON turns tuples into lists.
        self.assertEqual(data["rows"], [[1, "Alice"], [2, "Bob"]])
        self.assertNotIn("error", data)

    def test_execute_error_returns_json_not_traceback(self):
        resp = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM missing"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertIn("error", data)
        err = data["error"]
        self.assertIsInstance(err, str)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("File \"", err)
        # Body must not look like a raw Python stack dump.
        self.assertNotIn(b"Traceback", resp.data)

    def test_execute_explain_works(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE users (id INT, name TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO users VALUES (1, 'A')"},
        )

        resp = self.client.post(
            "/api/execute",
            json={"sql": "EXPLAIN SELECT * FROM users WHERE id = 1"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertNotIn("error", data)
        # Message should carry the plan text / lines.
        self.assertIn("message", data)
        message = data["message"]
        self.assertIn("PK_POINT_LOOKUP", message)
        self.assertIn("users", message)

    def test_tables_endpoint(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE alpha (id INT, x TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE beta (id INT, y TEXT)"},
        )

        resp = self.client.get("/api/tables")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(sorted(data["tables"]), ["alpha", "beta"])

    def test_tree_endpoint_matches_keys(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE nums (id INT, note TEXT)"},
        )
        for k in (7, 2, 5, 1, 9):
            self.client.post(
                "/api/execute",
                json={"sql": f"INSERT INTO nums VALUES ({k}, 'x')"},
            )

        resp = self.client.get("/api/tree/nums")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertNotIn("error", data)
        self.assertIn("root", data)
        self.assertIn("height", data)
        self.assertIn("nodes", data)

        leaf_keys = []
        for node in data["nodes"]:
            self.assertIn("page", node)
            self.assertIn(node["type"], ("leaf", "internal"))
            self.assertIn("keys", node)
            if node["type"] == "leaf":
                leaf_keys.extend(node["keys"])
                self.assertIn("next_leaf", node)
            else:
                self.assertIn("children", node)

        self.assertEqual(sorted(leaf_keys), [1, 2, 5, 7, 9])

    def test_tree_unknown_table_error(self):
        resp = self.client.get("/api/tree/ghost")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("error", data)
        self.assertNotIn("Traceback", data["error"])

    def test_begin_commit_via_api(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE t (id INT, name TEXT)"},
        )
        self.client.post("/api/execute", json={"sql": "BEGIN"})
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO t VALUES (1, 'in-txn')"},
        )
        self.client.post("/api/execute", json={"sql": "COMMIT"})

        resp = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM t"},
        )
        data = resp.get_json()
        self.assertEqual(data["rows"], [[1, "in-txn"]])

    def test_rollback_via_api(self):
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE t (id INT, name TEXT)"},
        )
        self.client.post("/api/execute", json={"sql": "BEGIN"})
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO t VALUES (1, 'gone')"},
        )
        self.client.post("/api/execute", json={"sql": "ROLLBACK"})

        resp = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM t"},
        )
        data = resp.get_json()
        self.assertEqual(data["rows"], [])

    def test_sample_data_creates_demo_and_splits_tree(self):
        """Load sample data on an empty DB: creates demo, 300 rows, tree splits."""
        # No tables yet — button path sends empty table name.
        resp = self.client.post("/api/sample-data", json={"table": ""})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertNotIn("error", data)
        self.assertEqual(data["table"], "demo")
        self.assertEqual(data["inserted"], 300)
        self.assertTrue(data["created"])

        tables = self.client.get("/api/tables").get_json()
        self.assertEqual(tables["tables"], ["demo"])

        select = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM demo"},
        ).get_json()
        self.assertEqual(len(select["rows"]), 300)

        tree = self.client.get("/api/tree/demo").get_json()
        self.assertNotIn("error", tree)
        # 300 keys force at least one leaf split → height ≥ 2, multiple nodes.
        self.assertGreaterEqual(tree["height"], 2)
        self.assertGreater(len(tree["nodes"]), 1)
        leaf_keys = []
        for node in tree["nodes"]:
            if node["type"] == "leaf":
                leaf_keys.extend(node["keys"])
        self.assertEqual(sorted(leaf_keys), list(range(1, 301)))

    def test_reset_empties_tables_and_indexes(self):
        """POST /api/reset drops every table and index via normal DROP paths."""
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE users (id INT, name TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE orders (id INT, qty INT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO users VALUES (1, 'A')"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE INDEX idx_name ON users (name)"},
        )

        self.assertEqual(sorted(self.db.tables.keys()), ["orders", "users"])
        self.assertIn("idx_name", self.db.indexes)

        resp = self.client.post("/api/reset")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertNotIn("error", data)
        self.assertIn("message", data)

        self.assertEqual(list(self.db.tables.keys()), [])
        self.assertEqual(list(self.db.indexes.keys()), [])
        tables = self.client.get("/api/tables").get_json()
        self.assertEqual(tables["tables"], [])

    def test_reset_refused_during_transaction(self):
        """Reset must refuse with a clear error while BEGIN is open."""
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE t (id INT, name TEXT)"},
        )
        self.client.post("/api/execute", json={"sql": "BEGIN"})
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO t VALUES (1, 'x')"},
        )

        resp = self.client.post("/api/reset")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("error", data)
        self.assertRegex(data["error"].lower(), r"transaction")

        # Table and uncommitted work still exist; transaction still open.
        self.assertTrue(self.db.pager.in_transaction)
        self.assertIn("t", self.db.tables)

        self.client.post("/api/execute", json={"sql": "ROLLBACK"})
        select = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM t"},
        ).get_json()
        self.assertEqual(select["rows"], [])

    def test_database_works_after_reset(self):
        """After reset, CREATE / INSERT / SELECT still work normally."""
        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE old (id INT, v TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO old VALUES (1, 'gone')"},
        )

        resp = self.client.post("/api/reset")
        self.assertNotIn("error", resp.get_json())
        self.assertEqual(self.client.get("/api/tables").get_json()["tables"], [])

        self.client.post(
            "/api/execute",
            json={"sql": "CREATE TABLE fresh (id INT, name TEXT)"},
        )
        self.client.post(
            "/api/execute",
            json={"sql": "INSERT INTO fresh VALUES (7, 'ok')"},
        )
        select = self.client.post(
            "/api/execute",
            json={"sql": "SELECT * FROM fresh"},
        ).get_json()
        self.assertEqual(select["columns"], ["id", "name"])
        self.assertEqual(select["rows"], [[7, "ok"]])
        self.assertEqual(
            self.client.get("/api/tables").get_json()["tables"], ["fresh"]
        )


class TestWebMainLocked(unittest.TestCase):
    """Web start-up must report a locked database without a traceback."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.holder = Database(self.path)

    def tearDown(self):
        self.holder.close()
        for suffix in ("", "-wal", "-lock"):
            p = self.path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def test_main_locked_prints_friendly_error_no_traceback(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = web_main([self.path])
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertNotEqual(code, 0)
        self.assertIn("locked", combined.lower())
        self.assertIn("error:", combined.lower())
        self.assertNotIn("traceback", combined.lower())
        self.assertEqual(combined.strip().count("\n"), 0)
