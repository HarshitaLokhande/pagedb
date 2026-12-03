# Day 5 — CLI Shell, Benchmarks, and README Explained

This document walks through the Day 5 work in simple words: the interactive
SQL shell, the benchmark script, the README, and **why** each design choice
was made.

Nothing in the storage engine (pager, B+ tree, SQL executor, WAL) was changed
on purpose. Day 5 is a thin layer *on top* of `Database.execute()`, plus
docs and timing numbers. All existing tests still pass.

---

## What problem does a CLI solve?

Until now you could only talk to pagedb from Python tests:

```python
db = Database("demo.db")
db.execute("SELECT * FROM users")
```

A shell lets a beginner type SQL the way they would in SQLite:

```text
pagedb> SELECT * FROM users;
```

That makes demos, debugging, and resume screenshots much easier. The CLI does
**not** invent new SQL — it only reads text, calls the same `Database` API,
and prints the result nicely.

```text
you type SQL
     │
     ▼
  cli.py  ──►  Database.execute(sql)  ──►  table / "OK" / error message
```

---

## Big design choices (and why)

### 1. Thin shell over `Database`, not a second engine

`cli.py` never opens pages or walks the B+ tree itself. Every statement goes
through `Database.execute()`.

**Why?** One code path means the shell cannot drift from the tests. If SELECT
works in `test_database.py`, it works at the prompt. Fixing a bug in the
executor fixes both.

### 2. Pure helper functions for the parts we test

The interactive `while True: input()` loop is awkward to unit-test (it waits
for a human). So the interesting logic is split into plain functions:

| Function | Job |
|----------|-----|
| `format_select_table` | Align columns into an ASCII table + row count |
| `format_result` | Turn any `execute()` dict into printable text |
| `handle_dot_command` | `.help` / `.tables` / `.exit` |
| `append_sql_line` | Collect lines until a `;` appears |
| `run_statement` | Call `execute`, catch errors, return a string |
| `repl` | The interactive loop (uses the helpers above) |

**Why?** `tests/test_cli.py` can check formatting and error handling without
hanging on stdin. The prompt loop stays small and boring.

### 3. Dot-commands like SQLite

`.help`, `.tables`, and `.exit` do not need a semicolon and are not SQL.

**Why?** Beginners already know this pattern from `sqlite3`. It also keeps
“shell features” out of the SQL parser — the parser stays about CREATE /
INSERT / SELECT only.

### 4. Errors become messages, never a crash

`run_statement` catches `PageDBError` (and a fallback `Exception`) and returns
`Error: ...` text.

**Why?** In a REPL, one bad query should not kill the whole process. You fix
the SQL and try again. Tests assert that unknown tables / bad syntax return
strings instead of raising.

### 5. Statements end with `;`, and may span lines

`append_sql_line` keeps a buffer until it sees a semicolon.

**Why?** Real SQL is often multi-line. Requiring `;` also avoids running a
half-typed `CREATE TABLE` when the user presses Enter too early. Leftover text
after the first `;` is ignored on purpose — one statement per go keeps the
beginner mental model simple.

### 6. Aligned ASCII tables for SELECT

Column widths are the max of the header and every cell. A separator line uses
`-+-`, then a `1 row` / `N rows` footer.

**Why?** A raw Python list is hard to read. An aligned table looks like a
tiny database client and makes demos clear. We avoid heavy dependencies
(no Rich, no PrettyTable) so `pip install` stays unnecessary.

---

## Section-by-section: `pagedb_core/cli.py`

### Module docstring and constants

The top of the file documents how to launch the shell:

```text
python -m pagedb_core.cli mydb.db
```

`PROMPT` (`pagedb> `) is the normal prompt. `CONTINUE_PROMPT` (`   ...> `)
shows when a statement is unfinished (no `;` yet). `HELP_TEXT` is the body of
`.help`.

**Why `python -m`?** It runs the package module without installing a console
script. The database path is a normal CLI argument so each project can use its
own file (`mydb.db`, `demo.db`, …).

### `format_select_table(columns, rows)`

1. Convert every cell to a string.
2. Compute each column’s width.
3. Build header, separator, data lines.
4. Append a row-count line (`1 row` vs `2 rows` — grammar matters for polish).

**Why left-align with spaces?** It is easy to implement and readable for both
numbers and names. Fancy right-align for integers can come later if needed.

### `format_result(result)`

`Database.execute()` returns different dict shapes:

- SELECT → `{"columns": [...], "rows": [...]}`
- CREATE → `{"ok": True, "action": "create_table", "table": "..."}`
- INSERT → `{"ok": True, "action": "insert", "table": "..."}`

This function picks the right human sentence or table.

**Why not print the dict?** Dicts are for programs. Humans want
`Created table users.` or a grid of values.

### `handle_dot_command(command, db)`

Returns `(should_exit, message)`:

- `.exit` → `(True, "Bye.")`
- `.help` → help text
- `.tables` → sorted table names, or `(no tables)`
- anything else → a clear unknown-command error

**Why return a flag instead of calling `sys.exit`?** The REPL decides when to
`break`. That keeps the function easy to test and avoids exiting during unit
tests.

### `append_sql_line(buffer, line)`

Blank lines are ignored while the buffer is empty. Otherwise the line is
appended. When `;` appears, everything through that semicolon is returned as
one complete statement and the buffer resets.

**Why strip only for the “is it blank?” check but keep newlines in the
buffer?** Preserving newlines makes multi-line SQL readable if we ever log it;
the tokenizer already treats whitespace as separators.

### `run_statement(db, sql)`

Strips a trailing `;` (the parser does not need it), calls `db.execute`, and
formats the result. On failure, returns `Error: ...`.

**Why strip the semicolon here?** Day 3’s tokenizer/parser expect SQL *without*
a required trailing `;`. The shell uses `;` only as an “end of input” marker
for humans.

### `repl(db, input_func, output_func)`

The loop:

1. Choose the normal or continuation prompt.
2. Read a line (`EOFError` → quit; `Ctrl+C` → clear buffer and continue).
3. If the buffer is empty and the line starts with `.`, run a dot-command.
4. Otherwise feed the line into `append_sql_line`.
5. When a full statement exists, print `run_statement(...)`.

`input_func` / `output_func` default to `input` / `print` but can be swapped
in tests later if you want to drive the full loop without a keyboard.

**Why clear the buffer on KeyboardInterrupt?** That matches how people expect
a shell to behave: “cancel what I was typing.”

### `main(argv)`

`argparse` takes the database path, opens `Database`, runs `repl`, and always
`close()`s in a `finally` block.

**Why always close?** Closing flushes the pager cleanly. Even after an
unexpected error in the REPL setup, we do not leave the file handle dangling.

---

## Section-by-section: `tests/test_cli.py`

Tests follow the same style as the rest of the suite (`unittest` + temp files).

| Class | What it proves |
|-------|----------------|
| `TestFormatSelectTable` | Empty result, alignment, `1 row` wording |
| `TestFormatResult` | SELECT / CREATE / INSERT messages |
| `TestDotCommands` | `.help`, empty/full `.tables`, `.exit`, unknown |
| `TestAppendSqlLine` | One-line SQL, multi-line until `;`, blank lines |
| `TestRunStatement` | Happy path create/insert/select; errors are strings |

**Why no interactive test?** A test that calls real `input()` will hang forever
waiting for a human. The user asked for tests of the *non-interactive* parts
exactly for that reason. If a future test ever stalls on stdin, add a timeout
and stop that test — do not leave an infinite prompt in CI.

---

## Section-by-section: `benchmarks/bench.py`

### What we measure

1. **Bulk insert** — 100,000 rows, report inserts/sec.
2. **PK lookup** — 1,000 times `WHERE id = n` (B+ tree search).
3. **Full scan** — 1,000 times `WHERE score = n` (non-key column → leaf walk).
4. **Range query** — one `WHERE id >= low AND id <= high`.

Results print as a table and are saved to `benchmarks/results.md`.

### Design choices

**Fresh `benchmarks/bench.db` every run.** Old data would skew timings and
hide bugs. The file (and `*-wal`) are gitignored so large binaries never get
committed; `results.md` *is* kept so the README can quote numbers.

**One SQL INSERT per row, with a real WAL commit.** This is slower than a
batch API, but it measures the engine you actually have. Cheating with
`use_wal=False` would look fast and teach the wrong lesson.

**Deterministic random keys (`random.Random(42)`).** Re-runs are comparable.
We still touch many different pages instead of always hitting id `1`.

**Compare PK vs non-key on purpose.** The huge gap (thousands of lookups/sec
vs a handful) is the teaching point: indexes matter. The full-scan path is
exactly the slow path in `executor.py`.

**`flush=True` on progress prints.** When stdout is redirected, Python may
block-buffer. Flushing makes “Inserting…” appear immediately so a long run
does not look hung.

### How to read the real numbers

From the run recorded in `benchmarks/results.md`:

| Benchmark | Result | Takeaway |
|-----------|--------|----------|
| Bulk insert | ~385 inserts/sec | Dominated by per-statement WAL `fsync` |
| PK lookup | ~2,356 lookups/sec | Tree search touches few pages |
| Full scan | ~3.8 lookups/sec | Each query visits ~100k leaves |
| Range query | sub-millisecond for 100 keys | Leaf chain walk is cheap for small ranges |

Your machine will differ; re-run `python benchmarks/bench.py` to refresh.

---

## README.md

The README is the front door for humans (and resume reviewers). It includes:

1. **What it is** — educational engine, not a SQLite clone.
2. **ASCII architecture diagram** — CLI → Database → B+ tree / catalog →
   Pager ↔ WAL → file.
3. **How to run the CLI** and a short example session.
4. **How to run tests and benchmarks**.
5. **Real benchmark numbers** pasted from the local run.
6. **Limitations and tradeoffs** — integer keys, 100-byte values, no delete /
   merge, one table per tree, single-threaded, recovery tested by simulation.
7. **Author / Resume placeholders** left empty for you to fill in.

**Why list limitations openly?** Reviewers trust a project that knows what it
does *not* do. Each limitation maps to a conscious teaching tradeoff from
earlier days.

---

## Files touched on Day 5

```text
tests/test_cli.py              # new — non-interactive CLI tests
pagedb_core/cli.py             # new — shell + helpers
benchmarks/bench.py            # new — timing harness
benchmarks/results.md          # generated by the bench run
.gitignore                     # ignore bench.db / WAL files
README.md                      # project overview + numbers
docs/day5_cli_benchmark_explanation.md  # this file
```

No changes to pager, btree, WAL, parser, or executor were required.

---

## Suggested mental checklist

When you open the shell and type SQL, ask:

1. Did the line start with `.`? → meta-command, not SQL.
2. Did I type `;` yet? → if not, the buffer is still collecting lines.
3. Is this a SELECT? → expect a table + row count.
4. Did something fail? → read `Error: ...` and keep the shell open.
5. Why is a filter slow? → is the column the primary key or not?

That is the whole Day 5 story: make the engine *usable*, *measurable*, and
*explainable* without changing the storage core.
