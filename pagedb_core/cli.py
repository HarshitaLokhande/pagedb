"""
cli.py — simple interactive SQL shell for pagedb.

Run:
    python -m pagedb_core.cli mydb.db

Type SQL statements ending with a semicolon.  Dot-commands (.help, .tables,
.exit) work without a trailing semicolon, like SQLite's shell.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Optional

from pagedb_core.database import Database
from pagedb_core.errors import DatabaseLockedError, PageDBError

PROMPT = "pagedb> "
CONTINUE_PROMPT = "   ...> "

HELP_TEXT = """\
pagedb commands:
  .help     Show this help
  .tables   List tables in the open database
  .exit     Close the database and leave the shell

SQL tip:
  End every statement with a semicolon (;).
  You can split a statement across several lines.

Transactions:
  BEGIN; ... COMMIT;   group many changes into one durable unit
  BEGIN; ... ROLLBACK; undo everything since BEGIN
"""


# ---------------------------------------------------------------------------
# Formatting helpers (unit-tested without the interactive loop)
# ---------------------------------------------------------------------------

def _format_cell(cell: Any) -> str:
    if cell is None:
        return "NULL"
    if cell is True:
        return "TRUE"
    if cell is False:
        return "FALSE"
    return str(cell)


def format_select_table(columns: list[str], rows: list[tuple]) -> str:
    """
    Render SELECT output as a simple aligned ASCII table plus a row count.

    Example:
        id | name
        ---+-----
         1 | Alice
        1 row
    """
    str_rows = [[_format_cell(cell) for cell in row] for row in rows]
    widths = [len(col) for col in columns]
    for row in str_rows:
        for i, cell in enumerate(row):
            if len(cell) > widths[i]:
                widths[i] = len(cell)

    def fmt_row(cells: list[str]) -> str:
        return " | ".join(
            cell.ljust(widths[i]) for i, cell in enumerate(cells)
        )

    header = fmt_row(columns)
    separator = "-+-".join("-" * w for w in widths)

    lines = [header, separator]
    for row in str_rows:
        lines.append(fmt_row(row))

    n = len(rows)
    if n == 1:
        lines.append("1 row")
    else:
        lines.append(f"{n} rows")

    return "\n".join(lines)


def format_result(result: dict[str, Any]) -> str:
    """Turn a Database.execute() return value into printable text."""
    if "columns" in result and "rows" in result:
        return format_select_table(result["columns"], result["rows"])

    action = result.get("action")
    table = result.get("table", "")
    if action == "explain":
        # Planner lines already formatted: Plan / Condition / Estimated rows.
        lines = result.get("lines") or []
        return "\n".join(str(line) for line in lines)
    if action == "create_table":
        return f"Created table {table}."
    if action == "drop_table":
        return f"Dropped table {table}."
    if action == "alter_table":
        col = result.get("column", "")
        return f"Altered table {table}: added column {col}."
    if action == "insert":
        n = int(result.get("rowcount", 1))
        unit = "row" if n == 1 else "rows"
        return f"Inserted {n} {unit} into {table}."
    if action == "delete":
        n = int(result.get("rowcount", 0))
        return f"{n} row deleted" if n == 1 else f"{n} rows deleted"
    if action == "update":
        n = int(result.get("rowcount", 0))
        return f"{n} row updated" if n == 1 else f"{n} rows updated"
    if action == "begin":
        return "Transaction started."
    if action == "commit":
        return "Transaction committed."
    if action == "rollback":
        return "Transaction rolled back."
    if result.get("ok"):
        return "OK."
    return str(result)


def handle_dot_command(command: str, db: Database) -> tuple[bool, str]:
    """
    Handle a meta-command that starts with '.'.

    Returns (should_exit, message).
    """
    cmd = command.strip().lower()

    if cmd == ".exit":
        return True, "Bye."

    if cmd == ".help":
        return False, HELP_TEXT.rstrip()

    if cmd == ".tables":
        names = sorted(db.tables.keys())
        if not names:
            return False, "(no tables)"
        return False, "\n".join(names)

    return False, f"Error: unknown command {command.strip()!r}. Try .help"


def append_sql_line(buffer: str, line: str) -> tuple[str, Optional[str]]:
    """
    Add one typed line to the SQL buffer.

    Returns (new_buffer, complete_statement_or_None).
    A statement is complete when the accumulated text contains a ';'.
    """
    stripped = line.strip()

    # Blank lines do nothing while we are waiting for the start of SQL.
    if not buffer and not stripped:
        return "", None

    if buffer:
        new_buffer = buffer + "\n" + line.rstrip("\n")
    else:
        new_buffer = line.rstrip("\n")

    if ";" in new_buffer:
        # Take everything up through the first semicolon as one statement.
        idx = new_buffer.index(";")
        complete = new_buffer[: idx + 1].strip()
        rest = new_buffer[idx + 1 :].strip()
        # We ignore leftover text after ';' for simplicity (one stmt at a time).
        _ = rest
        return "", complete

    return new_buffer, None


def run_statement(db: Database, sql: str) -> str:
    """
    Execute one SQL string and return display text.

    SQL / engine errors become clear messages; they do not crash the shell.
    """
    try:
        # Database.execute expects SQL without requiring the trailing ';',
        # but the parser is fine with either — strip trailing whitespace/';.
        cleaned = sql.strip()
        if cleaned.endswith(";"):
            cleaned = cleaned[:-1].strip()
        result = db.execute(cleaned)
        return format_result(result)
    except PageDBError as exc:
        return f"Error: {exc}"
    except Exception as exc:  # noqa: BLE001 — shell must stay alive
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# Interactive loop
# ---------------------------------------------------------------------------

def repl(db: Database, input_func=input, output_func=print) -> None:
    """Read-eval-print loop.  input_func / output_func are hooks for tests."""
    output_func("pagedb shell. Type .help for commands, .exit to quit.")
    buffer = ""

    while True:
        try:
            prompt = PROMPT if not buffer else CONTINUE_PROMPT
            line = input_func(prompt)
        except EOFError:
            output_func("")
            break
        except KeyboardInterrupt:
            output_func("")
            buffer = ""
            continue

        stripped = line.strip()

        # Dot-commands only when we are not mid-statement.
        if not buffer and stripped.startswith("."):
            should_exit, message = handle_dot_command(stripped, db)
            if message:
                output_func(message)
            if should_exit:
                break
            continue

        buffer, complete = append_sql_line(buffer, line)
        if complete is None:
            continue

        output_func(run_statement(db, complete))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pagedb_core.cli",
        description="Interactive SQL shell for the pagedb educational engine.",
    )
    parser.add_argument(
        "database",
        help="Path to the database file (created if it does not exist)",
    )
    args = parser.parse_args(argv)

    try:
        db = Database(args.database)
    except DatabaseLockedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        repl(db)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
