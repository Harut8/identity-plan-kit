"""CSV exports that a spreadsheet reads as text, never as formulas.

Excel and Sheets run a cell that starts with ``= + - @``, and users choose some of the exported
values: ``=1+1@example.com`` is a valid email address.
"""

from __future__ import annotations

import csv
import io
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n")


def _is_number(cell: str) -> bool:
    try:
        float(cell)
    except ValueError:
        return False
    return True


def as_text(cell: str) -> str:
    """A leading ``'`` shows the cell as it is. Numbers (-1 = unlimited) stay numbers."""
    return f"'{cell}" if cell.startswith(_FORMULA_START) and not _is_number(cell) else cell


async def escape_rows(rows: AsyncIterable[Any]) -> AsyncIterator[bytes]:
    """Escape every cell of a CSV stream in which each chunk is one whole row."""
    async for row in rows:
        text = row.decode() if isinstance(row, bytes) else str(row)
        out = io.StringIO(newline="")
        cells = csv.reader(io.StringIO(text, newline=""))
        csv.writer(out).writerows([as_text(cell) for cell in line] for line in cells)
        yield out.getvalue().encode()
