# Serena vs Stock Tool Selection

**Rule of thumb: Serena for symbols, grep for strings.** Pick the tool that matches what you're looking for, not the one you reach for by habit.

Based on a benchmark run in this codebase (4 tasks × 2 methods each):

## Use Serena when the target is a code symbol

Class, method, function, attribute — anything the Python LSP can resolve.

- `find_symbol` with `depth=1` — list all methods of a class in one call (returns typed JSON with line ranges)
- `find_referencing_symbols` — find callers of a method, with **enclosing-symbol context** (which test? which function?) and code snippets
- `get_symbols_overview` — structural map of a file without reading the body
- `replace_symbol_body` / `insert_*_symbol` — edit whole symbols

**Why it wins here:**
- One semantic call replaces grep + multiple Reads
- No false positives from docstrings, comments, or commented-out code
- Returns enclosing-symbol context (`TestX/test_y`) that grep can't give without follow-up Reads
- Returns line ranges (start + end), so you know symbol size before reading

## Use grep/Glob/Read when the target is a string

Env vars, SQL fragments, log messages, config keys, literal constants, file-name globs.

- `IPK_*` env var usage → grep, one call
- SQL string fragments → grep
- Finding files by name → glob

**Why Serena loses here:** the symbol-find → reference-find chain takes 2 calls to do what `grep -rn` does in 1, and LSP can't trace dynamic attribute access (`self._config.foo`) reliably across modules in Python.

## Concrete decision tree

| Question | Tool |
| -------- | ---- |
| "What methods does class X have?" | `find_symbol X depth=1` |
| "Who calls method X.y?" | `find_symbol` then `find_referencing_symbols` |
| "What's the structure of file F?" | `get_symbols_overview F` |
| "Where is constant/env/string `X` used?" | `grep -rn X` |
| "Find all files matching `**/*_cache.py`" | `glob` |
| "Rename method X across the codebase" | `find_referencing_symbols` + `replace_symbol_body` |
| "Fix a typo in a log message" | `grep` + `Edit` |

## Anti-patterns

- **Don't `Read` a 1000-line file for discovery.** Use `get_symbols_overview` first, then `find_symbol include_body=True` on the specific method you need.
- **Don't use Serena to find a string constant.** It's 2 calls and may miss dynamic accesses.
- **Don't grep for callers when you have a method name.** `find_referencing_symbols` gives you the enclosing function/test for free.

## When in doubt

If the thing you're looking for has a Python identifier the LSP would index → Serena.
If it's a quoted string, env var, or filename → grep/glob.
