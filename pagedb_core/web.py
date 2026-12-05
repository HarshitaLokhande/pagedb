"""
web.py — small Flask UI on top of the pagedb engine.

Run:
    python -m pagedb_core.web mydb.db

Opens http://127.0.0.1:5000/ with a SQL box, results table, and an SVG
drawing of the selected table's B+ tree.

Design notes
------------
- One shared Database object for the whole process (so BEGIN / COMMIT /
  ROLLBACK span multiple HTTP requests, just like a shell session).
- A threading.Lock serializes every request that touches the database.
  The engine is single-threaded; the lock makes that explicit.
- Errors become {"error": "..."} JSON — never a Python traceback.
"""

from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from flask import Flask, jsonify, request, send_from_directory

from pagedb_core.cli import format_result
from pagedb_core.database import Database
from pagedb_core.errors import DatabaseLockedError, PageDBError
from pagedb_core.executor import TableInfo

# Folder that holds index.html (next to this file).
_STATIC_DIR = Path(__file__).resolve().parent / "static"

# Enough rows that a fresh leaf must split — the SVG then shows
# an internal root plus linked leaves.
_SAMPLE_ROW_COUNT = 300
_DEMO_TABLE = "demo"
_DEMO_CREATE_SQL = "CREATE TABLE demo (id INT, name TEXT)"


def create_app(db: Database) -> Flask:
    """
    Build the Flask app around an already-open Database.

    Tests call this with a temporary Database; main() opens the file
    from the command line.
    """
    app = Flask(__name__)
    # One lock for every route that reads or writes the engine.
    lock = threading.Lock()

    @app.get("/")
    def index():
        """Serve the single-page UI (plain HTML/CSS/JS, no CDN)."""
        return send_from_directory(_STATIC_DIR, "index.html")

    @app.post("/api/execute")
    def api_execute():
        """
        Run one SQL statement.

        Body: {"sql": "SELECT ..."}.

        Success shapes:
          - SELECT  → {"columns": [...], "rows": [[...], ...]}
          - other   → {"message": "<human-readable text>"}
        Failure:
          - {"error": "<message>"}  (never a traceback)
        """
        body = request.get_json(silent=True) or {}
        sql = body.get("sql", "")
        if not isinstance(sql, str):
            return jsonify({"error": "sql must be a string"})

        cleaned = sql.strip()
        if cleaned.endswith(";"):
            cleaned = cleaned[:-1].strip()
        if not cleaned:
            return jsonify({"error": "Empty SQL"})

        with lock:
            try:
                result = db.execute(cleaned)
            except PageDBError as exc:
                return jsonify({"error": str(exc)})
            except Exception as exc:  # noqa: BLE001 — API must stay alive
                return jsonify({"error": str(exc)})

        return jsonify(_result_to_json(result))

    @app.get("/api/tables")
    def api_tables():
        """Return sorted table names: {"tables": ["a", "b", ...]}."""
        with lock:
            names = sorted(db.tables.keys())
        return jsonify({"tables": names})

    @app.get("/api/tree/<table_name>")
    def api_tree(table_name: str):
        """
        Return B+ tree structure for one table, or {"error": "..."}.
        """
        with lock:
            try:
                data = db.export_tree(table_name)
            except PageDBError as exc:
                return jsonify({"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"error": str(exc)})
        return jsonify(data)

    @app.post("/api/sample-data")
    def api_sample_data():
        """
        Insert _SAMPLE_ROW_COUNT rows in one BEGIN…COMMIT transaction.

        Body: {"table": "<name>"} — optional. Uses the named table when it
        exists; if the database has no tables yet, creates `demo` first.
        """
        body = request.get_json(silent=True) or {}
        requested = body.get("table", "")
        if requested is None:
            requested = ""
        if not isinstance(requested, str):
            return jsonify({"error": "table must be a string"})

        with lock:
            try:
                table_name, created = _load_sample_data(db, requested.strip())
            except PageDBError as exc:
                return jsonify({"error": str(exc)})
            except Exception as exc:  # noqa: BLE001 — API must stay alive
                return jsonify({"error": str(exc)})

        parts = []
        if created:
            parts.append(f"Created table {table_name}")
        parts.append(
            f"Inserted {_SAMPLE_ROW_COUNT} sample rows into {table_name}"
        )
        return jsonify(
            {
                "table": table_name,
                "inserted": _SAMPLE_ROW_COUNT,
                "created": created,
                "message": ". ".join(parts) + ".",
            }
        )

    @app.post("/api/reset")
    def api_reset():
        """
        Drop every index and table through normal DROP SQL.

        Refuses while an explicit transaction is open so BEGIN / COMMIT
        stay consistent. Uses DROP INDEX then DROP TABLE so the free list
        and WAL follow the same path as a hand-typed cleanup.
        """
        with lock:
            if db.pager.in_transaction:
                return jsonify(
                    {
                        "error": (
                            "Cannot reset while a transaction is open. "
                            "COMMIT or ROLLBACK first."
                        )
                    }
                )
            try:
                _reset_database(db)
            except PageDBError as exc:
                return jsonify({"error": str(exc)})
            except Exception as exc:  # noqa: BLE001 — API must stay alive
                return jsonify({"error": str(exc)})

        return jsonify({"message": "Database reset. All tables and data deleted."})

    return app


def _reset_database(db: Database) -> None:
    """
    Drop indexes then tables via Database.execute (normal DROP paths).

    Non-unique indexes are dropped with DROP INDEX. UNIQUE indexes that
    enforce constraints cannot use DROP INDEX; DROP TABLE frees them.
    """
    # Snapshot names first — execute mutates the catalogs.
    index_names = list(db.indexes.keys())
    for name in index_names:
        idx = db.indexes.get(name)
        if idx is None:
            continue
        if idx.is_unique:
            # UNIQUE indexes are removed with their table.
            continue
        db.execute(f"DROP INDEX {name}")

    table_names = list(db.tables.keys())
    for name in table_names:
        db.execute(f"DROP TABLE {name}")


def _next_sample_key(db: Database, table_name: str) -> int:
    """Smallest key that will not collide with existing primary keys."""
    data = db.export_tree(table_name)
    keys: list[int] = []
    for node in data["nodes"]:
        if node["type"] == "leaf":
            keys.extend(node["keys"])
    return (max(keys) + 1) if keys else 1


def _sample_insert_sql(info: TableInfo, key: int, n: int) -> str:
    """Build one INSERT that matches the table's column types."""
    values: list[str] = []
    for idx, (_col_name, col_type) in enumerate(info.columns):
        if idx == 0:
            values.append(str(key))
        elif col_type == "INT":
            values.append(str(n))
        else:
            values.append(f"'row{n}'")
    return f"INSERT INTO {info.name} VALUES ({', '.join(values)})"


def _load_sample_data(db: Database, requested: str) -> tuple[str, bool]:
    """
    Create `demo` if needed, then insert sample rows inside one transaction.

    Returns (table_name, created_table).
    """
    created = False
    started_txn = False

    try:
        if not db.tables:
            db.execute("BEGIN")
            started_txn = True
            db.execute(_DEMO_CREATE_SQL)
            table_name = _DEMO_TABLE
            created = True
        else:
            table_name = requested
            if not table_name:
                raise PageDBError("No table selected")
            if table_name not in db.tables:
                raise PageDBError(f"Unknown table: {table_name!r}")
            db.execute("BEGIN")
            started_txn = True

        info = db.tables[table_name]
        start = _next_sample_key(db, table_name)
        for i in range(_SAMPLE_ROW_COUNT):
            db.execute(_sample_insert_sql(info, start + i, i + 1))
        db.execute("COMMIT")
        started_txn = False
        return table_name, created
    except Exception:
        if started_txn:
            try:
                db.execute("ROLLBACK")
            except PageDBError:
                pass
        raise


def _result_to_json(result: dict[str, Any]) -> dict[str, Any]:
    """
    Turn a Database.execute() dict into a JSON-friendly API payload.

    SELECT keeps columns + rows (tuples become lists via jsonify).
    Everything else becomes a single "message" string — including EXPLAIN
    plan lines — so the UI has one place to show non-tabular output.
    """
    if "columns" in result and "rows" in result:
        # Convert tuples → lists so the payload is plain JSON data.
        rows = [list(row) for row in result["rows"]]
        return {"columns": list(result["columns"]), "rows": rows}

    # Reuse the CLI formatter so web messages match the shell wording.
    return {"message": format_result(result)}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pagedb_core.web",
        description="Tiny web UI for the pagedb educational engine.",
    )
    parser.add_argument(
        "database",
        help="Path to the database file (created if it does not exist)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5000,
        help="Port to listen on (default 5000)",
    )
    args = parser.parse_args(argv)

    try:
        db = Database(args.database)
    except DatabaseLockedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    app = create_app(db)
    try:
        # Bind to localhost only — this is a learning tool, not a server.
        app.run(host="127.0.0.1", port=args.port, debug=False)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
