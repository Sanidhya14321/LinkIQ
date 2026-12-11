"""More source kinds (F28): files, file URLs, Google Sheets and SQLite database files.

  * A file (CSV, Excel .xlsx, a JSON array of records) or a public URL to one becomes a dataset table through the same
    import as a CSV upload (`datasets.import_csv`), so personal-data detection, column types, search, ask, export and
    the generated MCP tools work unchanged. A URL import can be refreshed in place.
  * A Google Sheet shared as "anyone with the link" is read through its CSV export URL.
  * A SQLite database file (uploaded, or from a URL) is a read-only database workspace: plans compile in query.py with
    a SQLite dialect. LinkIQ stores the file itself and never opens a path a person typed.

Every URL is fetched through `systems.Http`: `check_url` before each request and again before each redirect hop
(at most 5), never a credential in the URL, size-capped.
"""
from __future__ import annotations

import base64
import binascii
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from .auth import Denied, require
from .systems import Http, display_url

MAX_FILE_BYTES = int(os.environ.get("LINKIQ_FILE_MAX_BYTES", str(20 * 1024 * 1024)))
MAX_SQLITE_BYTES = int(os.environ.get("LINKIQ_SQLITE_MAX_BYTES", str(200 * 1024 * 1024)))
MAX_RECORDS = 200000
# An .xlsx is a zip: a few hundred KB can unpack to gigabytes of XML (openpyxl keeps shared strings in memory). The
# sizes a zip declares are enforced by zipfile while reading, so checking them first bounds the work.
MAX_XLSX_UNPACKED = int(os.environ.get("LINKIQ_XLSX_MAX_UNPACKED", str(5 * MAX_FILE_BYTES)))
FORMATS = ("csv", "xlsx", "json")
SHEET = re.compile(r"^https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,})")
SQLITE_MAGIC = b"SQLite format 3\x00"


# --- reading files ------------------------------------------------------------------------------------------------
def sheets_url(url: str) -> str | None:
    """The CSV export URL of a Google Sheet share link (the tab in `#gid=` or `?gid=`), or None if it isn't one."""
    m = SHEET.match(url.strip())
    if not m:
        return None
    parts = urlsplit(url.strip())
    gid = (parse_qs(parts.query).get("gid") or parse_qs(parts.fragment).get("gid") or ["0"])[0]
    require(re.fullmatch(r"\d{1,12}", gid), 422, "invalid_url", "That Google Sheet link has an unusual tab id (gid).")
    return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv&gid={gid}"


def detect(data: bytes, hint: str = "") -> str:
    """csv | xlsx | json | sqlite, from the bytes first and the file name or content type second."""
    if data.startswith(SQLITE_MAGIC):
        return "sqlite"
    if data[:4] == b"PK\x03\x04":
        return "xlsx"
    head = data[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:1] in (b"[", b"{"):
        return "json"
    hint = hint.lower()
    return "xlsx" if hint.endswith(".xlsx") or "spreadsheetml" in hint else "csv"


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, default=str)
    return str(v)


def _csv(header: list[str], rows) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([_cell(v) for v in r])
    return buf.getvalue()


def xlsx_csv(data: bytes, sheet: str | None = None) -> tuple[str, dict]:
    """One worksheet as CSV: the named sheet, else the first one with data. Formulas are read as their saved values."""
    import zipfile

    import openpyxl
    try:
        unpacked = sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(data)).infolist())
    except (zipfile.BadZipFile, ValueError, OSError):
        raise Denied(422, "invalid_file", "That isn't an Excel workbook LinkIQ can read (BadZipFile).") from None
    require(unpacked <= MAX_XLSX_UNPACKED, 413, "too_large",
            f"That workbook unpacks to more than {MAX_XLSX_UNPACKED // (1024 * 1024)} MB. Save the sheet as CSV and import that.")
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # zip, XML or format errors: all mean "not a workbook we can read"
        raise Denied(422, "invalid_file", f"That isn't an Excel workbook LinkIQ can read ({type(exc).__name__}).") from None
    try:
        names = book.sheetnames
        require(not sheet or sheet in names, 422, "no_sheet", f"The workbook has no sheet {sheet!r}. Sheets: {', '.join(names)}.")
        for name in ([sheet] if sheet else names):
            rows = []
            for r in book[name].iter_rows(values_only=True):
                if any(v is not None and str(v).strip() for v in r):
                    rows.append(list(r))
                    require(len(rows) <= MAX_RECORDS + 1, 413, "too_large", f"Sheets up to {MAX_RECORDS:,} rows.")
            if len(rows) >= 2:
                width = max(i + 1 for r in rows for i, v in enumerate(r) if v is not None and str(v).strip())
                header = [_cell(v).strip() or f"column_{i + 1}" for i, v in enumerate((rows[0] + [None] * width)[:width])]
                return _csv(header, [(r + [None] * width)[:width] for r in rows[1:]]), {"sheet": name, "sheets": names}
    finally:
        book.close()
    raise Denied(422, "empty_file", "No sheet has a header row and at least one data row.")


def _flat(rec: dict, prefix: str = "", depth: int = 0) -> dict:
    out = {}
    for k, v in rec.items():
        if isinstance(v, dict) and depth < 1:
            out.update(_flat(v, f"{prefix}{k}.", depth + 1))
        else:
            out[f"{prefix}{k}"] = v
    return out


def json_csv(data: bytes) -> tuple[str, dict]:
    """A JSON array of records (or an object holding one, like {"data": [...]}) as CSV. Nested objects become
    `parent.child` columns; lists stay JSON text."""
    try:
        doc = json.loads(_text(data))
    except ValueError:
        raise Denied(422, "invalid_file", "That isn't valid JSON.") from None
    path = ""
    if isinstance(doc, dict):
        key = next((k for k, v in doc.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)), None)
        require(key is not None, 422, "invalid_file", "The JSON needs an array of records, like [{\"name\": ..., \"value\": ...}].")
        doc, path = doc[key], key
    require(isinstance(doc, list) and doc and all(isinstance(x, dict) for x in doc), 422, "invalid_file",
            "The JSON needs an array of records, like [{\"name\": ..., \"value\": ...}].")
    require(len(doc) <= MAX_RECORDS, 413, "too_large", f"JSON files up to {MAX_RECORDS:,} records.")
    rows = [_flat(x) for x in doc]
    header = list(dict.fromkeys(k for r in rows for k in r))[:500]
    return _csv(header, ([r.get(c) for c in header] for r in rows)), {"records": len(rows), "path": path or None}


def to_csv(data: bytes, fmt: str, sheet: str | None = None) -> tuple[str, dict]:
    require(fmt in FORMATS, 422, "invalid_format", "Import a CSV, Excel (.xlsx) or JSON file.")
    if fmt == "xlsx":
        return xlsx_csv(data, sheet)
    if fmt == "json":
        return json_csv(data)
    return _text(data), {}


def decode(content_b64: str, limit: int) -> bytes:
    require(isinstance(content_b64, str) and content_b64, 422, "no_file", "Choose a file.")
    require(len(content_b64) <= limit * 4 // 3 + 8, 413, "too_large", f"Files up to {limit // (1024 * 1024)} MB.")
    try:
        return base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError):
        raise Denied(422, "invalid_file", "The file didn't arrive intact (bad base64).") from None


def fetch(http: Http, url: str, limit: int) -> tuple[str, str, bytes]:
    """(final URL, content type, body) of a public file URL. Redirects are followed by hand, at most 5, and every hop
    is checked like the first (`check_url`: no private, link-local or metadata addresses; https unless allowed)."""
    seen = []
    for _ in range(6):
        reply = http.request("GET", url, limit=limit, redirect=True, headers={"Accept": "*/*"})
        if 300 <= reply.status < 400:
            seen.append(url)
            url = urljoin(url, reply.headers["location"])
            require(len(seen) <= 5, 502, "redirect", "The file URL redirects too many times.")
            continue
        return url, reply.type, reply.body
    raise Denied(502, "redirect", "The file URL redirects too many times.")


# --- SQLite files ---------------------------------------------------------------------------------------------------
class Files:
    """SQLite files LinkIQ keeps in its state folder (`files/`). A workspace's URL is `sqlite:///<that path>`."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir).resolve() / "files"

    def store(self, data: bytes, replace: str | None = None) -> tuple[str, dict]:
        """(sqlite URL, facts) for a validated copy of the file. `replace`: an existing stored path to overwrite
        atomically (refresh)."""
        require(len(data) <= MAX_SQLITE_BYTES, 413, "too_large", f"SQLite files up to {MAX_SQLITE_BYTES // (1024 * 1024)} MB.")
        require(data.startswith(SQLITE_MAGIC) and len(data) >= 512, 422, "invalid_file", "That isn't a SQLite database file.")
        data = bytearray(data)
        if data[18] == 2 or data[19] == 2:  # WAL mode: read it as a plain rollback-journal file (no -wal/-shm needed)
            data[18] = data[19] = 1
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        path = Path(replace) if replace else self.dir / f"{uuid.uuid4().hex}.sqlite"
        require(path.resolve().parent == self.dir, 403, "invalid_file", "That isn't a file LinkIQ stored.")
        tmp = self.dir / f".{uuid.uuid4().hex}.tmp"
        tmp.write_bytes(bytes(data))
        os.chmod(tmp, 0o600)
        try:
            conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            try:
                conn.execute("PRAGMA trusted_schema = OFF")
                ok = conn.execute("PRAGMA quick_check").fetchone()[0]
                tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            tmp.unlink(missing_ok=True)
            raise Denied(422, "invalid_file", f"SQLite can't read that file ({str(exc)[:120]}).") from None
        if ok != "ok" or not tables:
            tmp.unlink(missing_ok=True)
            require(False, 422, "invalid_file", "That SQLite file is damaged." if ok != "ok" else "That SQLite file has no tables.")
        os.replace(tmp, path)
        return f"sqlite://{path}", {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()[:16], "tables": tables,
                                     "stored": time.time()}

    def remove(self, url: str) -> None:
        path = Path(str(url)[len("sqlite://"):])
        if path.resolve().parent == self.dir:
            path.unlink(missing_ok=True)


def source_of(url: str, final: str, fmt: str, info: dict, encrypt) -> dict:
    """What a URL import remembers: the address to show (no query string) and the full one encrypted, for refresh."""
    sheet = SHEET.match(url)
    shown = f"https://docs.google.com/spreadsheets/d/{sheet.group(1)[:6]}…" if sheet else display_url(url)  # the id is the key
    host = urlsplit(final)
    return {"type": "sheet" if sheet else "url", "url": shown, "fetched_from": f"{host.scheme}://{host.hostname}",
            "format": fmt, "secret": encrypt(url), "fetched": time.time(), **{k: v for k, v in info.items() if k in ("sheet", "records")}}
