# Day 13 — Web UI Explained

This document walks through the small Flask web UI and B+ tree export in
simple words: what each part does, and **why** it was designed that way.

All previous tests still pass. New coverage lives in `tests/test_web.py`.
Flask is listed in `requirements.txt`.

---

## What problem does this solve?

Until now you could only talk to pagedb through the CLI shell. That is fine
for typing SQL, but it is hard to *see* the B+ tree grow, split, and link
its leaves.

We wanted a beginner-friendly page that:

1. Runs the same SQL the CLI runs (`CREATE`, `INSERT`, `SELECT`, `EXPLAIN`,
   `BEGIN` / `COMMIT` / `ROLLBACK`, …).
2. Shows query results in a table.
3. Draws the selected table’s B+ tree as an SVG (internal nodes on top,
   leaves in a row, leaf next-pointers as arrows).

…without adding a frontend build step, a CDN, or any new storage format.

---

## End-to-end path

```text
Browser (index.html)
   │
   ├─ POST /api/execute  {sql}  ──►  Database.execute()
   │                                    │
   │                                    ├─ SELECT  → columns + rows
   │                                    ├─ EXPLAIN → plan lines (message)
   │                                    └─ other   → message / error
   │
   ├─ GET  /api/tables          ──►  sorted table names
   │
   └─ GET  /api/tree/<table>    ──►  Database.export_tree()
                                         │
                                         └─ BPlusTree.export_structure()
                                              (read-only BFS over pages)
```

**Why reuse `Database.execute`?** The web UI must behave exactly like the
CLI. One code path means one set of bugs to fix, and transactions work the
same way in both places.

---

## 1. Tests first — `tests/test_web.py`

We wrote the tests before the implementation. They check:

| Area | What we assert |
|------|----------------|
| `export_structure` | leaf keys, root, height; no `values` field |
| Read-only export | file bytes unchanged after export |
| `export_tree` | leaf keys match inserts; unknown table → `UnknownTableError` |
| Flask client | SELECT returns rows; errors are JSON (no traceback) |
| EXPLAIN | message contains `PK_POINT_LOOKUP` |
| Tree API | JSON shape + keys match; unknown table → `{error}` |
| Transactions | `BEGIN`/`COMMIT` and `ROLLBACK` across HTTP requests |

**Why Flask’s test client?** It exercises the real routes without opening a
port or starting a background server (which would be awkward in CI).

---

## 2. `BPlusTree.export_structure()` — a plain snapshot

Added at the bottom of `btree.py`. It walks the tree with a **breadth-first
search** and builds a dict:

```text
{
  "root": 3,
  "height": 2,
  "nodes": [
    {"page": 3, "type": "internal", "keys": [10], "children": [2, 4]},
    {"page": 2, "type": "leaf", "keys": [1, 5], "next_leaf": 4},
    {"page": 4, "type": "leaf", "keys": [10, 20], "next_leaf": 0},
  ]
}
```

Design choices:

- **Read only.** Only `pager.read_page` is used. The UI must never change
  the database just by looking at it.
- **Keys only on leaves.** Values can be long TEXT blobs; the drawing only
  needs separator / leaf keys.
- **Height from BFS depth.** A single-leaf tree has height 1. That matches
  how beginners usually count “levels”.
- **Plain dicts / lists.** Easy to `jsonify` and easy for the browser JS to
  consume — no custom classes.

---

## 3. `Database.export_tree(table_name)`

A thin wrapper:

1. Look up the table’s `BPlusTree` in `self.trees`.
2. If missing → raise `UnknownTableError` (same family as SQL errors).
3. Otherwise return `tree.export_structure()`.

**Why not put HTTP logic here?** The Database layer stays usable from the
CLI, benchmarks, and tests. The web module is the only place that knows
about Flask.

---

## 4. Flask app — `pagedb_core/web.py`

### One shared `Database` + a lock

```text
process
  └── Database (one file, one catalog, one open transaction)
        ▲
        │  threading.Lock — only one request at a time
        │
   /api/execute   /api/tables   /api/tree/<name>
```

**Why one Database?** So `BEGIN` on one request and `COMMIT` on the next
still work — just like typing in the CLI shell.

**Why a lock?** The engine is single-threaded by design (see README
limitations). The lock makes that rule explicit under concurrent browser
tabs instead of corrupting the pager cache by accident.

### Routes

| Route | Job |
|-------|-----|
| `GET /` | Serve `static/index.html` |
| `POST /api/execute` | Run SQL; return rows, message, or `{error}` |
| `GET /api/tables` | Sorted table names |
| `GET /api/tree/<table>` | Tree JSON or `{error}` |

Errors catch `PageDBError` (and a broad `Exception` fallback) and return
`{"error": "..."}`. The response is never a Python traceback — beginners
should see a clear message, not a stack dump in the browser.

SELECT responses keep `columns` + `rows`. Everything else (including
`EXPLAIN`) becomes a `message` string via the same `format_result` helper
the CLI uses, so wording stays consistent.

### Binding to `127.0.0.1`

`app.run(host="127.0.0.1", ...)` refuses LAN/WAN connections. This is a
learning tool on your laptop, not a multi-user server.

Run with:

```bash
python -m pagedb_core.web mydb.db
```

---

## 5. The page — `pagedb_core/static/index.html`

One file: HTML + CSS + JS. No CDN, no build step, works offline.

### UI pieces

1. **SQL textarea + Run** — also `Ctrl+Enter` / `Cmd+Enter`.
2. **Messages / EXPLAIN** — status text, plan lines, or errors.
3. **Results table** — filled only for SELECT.
4. **Table dropdown** — refreshed after every statement.
5. **SVG tree** — redrawn after every statement (and when the dropdown
   changes).

### How the SVG is laid out

```text
        [ internal p3 ]          ← parents on top
         /           \
   [ leaf p2 ] ---> [ leaf p4 ]  ← leaves in one row + next-leaf arrows
```

Steps the JS takes:

1. Split nodes into internal vs leaf.
2. Order leaves by following `next_leaf` from the leftmost leaf.
3. BFS from the root to assign depths to internal nodes.
4. Center each row; draw parent→child lines, then leaf-link curves with an
   arrow marker.
5. Label each box with `p<page> · leaf|internal` and a truncated key list
   (`1, 2, 3, ... , 98, 99` when there are many keys).

**Why SVG instead of a canvas library?** SVG is built into every browser,
needs no dependency, and scales cleanly when you scroll a wide tree.

**Node boxes and text.** Each box is sized from its page label and truncated
key string (font can shrink down to 8px, then the text ends in `...`). A
clip path keeps glyphs inside the rectangle, and row placement uses each
node’s real width plus a gap so boxes never overlap.

**200-node limit.** Drawing thousands of boxes would freeze the tab. Above
200 nodes we show “too large to draw” and skip the SVG. The API still
returns the full structure if you want to inspect it another way.

### Theme and layout

Every color is a CSS variable (`--page-bg-start`, `--card-bg`, `--text`,
`--accent`, node fills/borders, `--success` / `--error`, and so on). Five
`[data-theme="…"]` blocks redefine those variables: **Lavender** (default
look), **Ocean**, **Sunset**, **Forest**, and **Midnight** (dark). A small
Theme dropdown in the header sets `data-theme` on `<html>`; cards and buttons
transition colors in 0.2s. The choice is stored in `localStorage` (try/catch
so blocked storage still works); with no saved choice, `prefers-color-scheme`
picks Midnight or Lavender. Tree strokes and arrow tips also use variables,
so switching themes recolors the drawing without redrawing. Layout stays a
centered `.page` shell (`max-width: 1100px`, `margin: 0 auto`, 16px side
padding). No CDN — still one offline HTML/CSS/JS file.

### Responsive layout

The page is plain CSS and works from ~360px phone width up to wide desktop:

- A `viewport` meta tag is set; `html`/`body` hide sideways page scroll.
- Below 900px, Messages and Results stack vertically; at 900px+ they sit
  side by side under the full-width SQL panel.
- The SQL row, Run button, table dropdown, and sample button wrap; buttons
  and the select stay at least 40px tall for touch.
- The B+ tree SVG uses a `viewBox` with `width: 100%` and a content
  `min-width`, so the tree panel scrolls horizontally inside `#tree-svg-wrap`
  when the drawing is wider than the screen.
- The results table scrolls horizontally inside `#results-wrap` on narrow
  screens.

---

## 6. Dependencies and docs

- `requirements.txt` — runtime deps (`Flask`).
- `requirements-dev.txt` — still just pytest helpers.
- README — architecture diagram now includes the web UI; a **Web UI**
  section documents install + run steps.

---

## What we deliberately did *not* do

- No WebSockets / live push — a refresh after each Run is enough.
- No multi-user auth or remote binding — localhost only.
- No React/Vue build — one static file keeps the project teachable.
- No writing inside `export_structure` — looking must never mutate.

---

## How to try it yourself

```bash
pip install -r requirements.txt
python -m pagedb_core.web demo.db
```

Then in the browser:

```sql
CREATE TABLE users (id INT, name TEXT);
INSERT INTO users VALUES (1, 'Alice');
INSERT INTO users VALUES (2, 'Bob');
EXPLAIN SELECT * FROM users WHERE id = 1;
SELECT * FROM users;
```

Watch the table dropdown and the SVG update after each Run. Try enough
inserts to force a leaf split — you should see an internal root appear
above two linked leaves.
