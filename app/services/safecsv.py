"""CSV exports that are safe to open in Excel.

Names, notes and reasons are typed at the desk by anyone with a tech session. A cell that starts with
= + - @ (or a tab / carriage return) is run as a formula by Excel and LibreOffice, so
'=HYPERLINK("http://...")' in a person's name would act when an admin opens the export
(CSV injection, OWASP). Such cells get a leading apostrophe. Plain phone numbers ('+44 7700 900123')
and negative numbers cannot carry a formula and are left as they are.
"""
from __future__ import annotations

import csv
import re
from typing import Any, Iterable

_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
_HARMLESS = re.compile(r"^[+-][\d\s().\-/]*$")


def cell(v: Any) -> Any:
    if not isinstance(v, str) or not v.startswith(_TRIGGERS) or _HARMLESS.match(v):
        return v
    return "'" + v


class _Writer:
    def __init__(self, f):
        self._w = csv.writer(f)

    def writerow(self, row: Iterable[Any]) -> Any:
        return self._w.writerow([cell(v) for v in row])

    def writerows(self, rows: Iterable[Iterable[Any]]) -> None:
        for r in rows:
            self.writerow(r)


def writer(f) -> _Writer:
    return _Writer(f)


def disposition(filename: str) -> str:
    """Content-Disposition for a download whose name may hold any characters (a person's name):
    an ASCII fallback plus the UTF-8 name (RFC 6266 / 5987)."""
    from urllib.parse import quote
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]+', "_", filename).strip() or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
