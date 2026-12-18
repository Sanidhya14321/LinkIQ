"""More source kinds (F28): files, file URLs, Google Sheets and SQLite database files.

  * A file (CSV, Excel .xlsx, a JSON array of records) or a public URL to one becomes a dataset table through the same
    import as a CSV upload (`datasets.import_csv`), so personal-data detection, column types, search, ask, export and
    the generated MCP tools work unchanged. A URL import can be refreshed in place.
  * A Google Sheet shared as "anyone with the link" is read through its CSV export URL.
  * An Excel workbook can be imported several sheets at once: one dataset table per chosen sheet, in one dataset.
  * A SQLite or DuckDB database file (uploaded, or from a URL), or Parquet files (stored as one DuckDB file, a table
    each), is a read-only database workspace: plans compile in query.py with a SQLite or DuckDB dialect. LinkIQ stores
    the file itself and never opens a path a person typed. A new version can be uploaded in place (refresh).

A PDF or page image (PNG, JPEG) is read by Docling on SIE (F41): each table it finds becomes a dataset table through
the same import (`<file>_<n>`), the original is kept under `files/` for refresh and never served, and a document with no
table, or no document model to read it, is refused rather than imported in part.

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
from .guard import screen, strip_controls
from .systems import Http, display_url

MAX_FILE_BYTES = int(os.environ.get("LINKIQ_FILE_MAX_BYTES", str(20 * 1024 * 1024)))
MAX_SQLITE_BYTES = int(os.environ.get("LINKIQ_SQLITE_MAX_BYTES", str(200 * 1024 * 1024)))
MAX_RECORDS = 200000
# An .xlsx is a zip: a few hundred KB can unpack to gigabytes of XML (openpyxl keeps shared strings in memory). The
# sizes a zip declares are enforced by zipfile while reading, so checking them first bounds the work.
MAX_XLSX_UNPACKED = int(os.environ.get("LINKIQ_XLSX_MAX_UNPACKED", str(5 * MAX_FILE_BYTES)))
FORMATS = ("csv", "xlsx", "json")
UNCACHED = re.compile(rb"(?:</f>|<f\b[^>]*/>)\s*(?:<v\s*/>|<v>\s*</v>)?\s*</c>")  # a formula cell with no saved value
SHEET = re.compile(r"^https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,})")
SQLITE_MAGIC = b"SQLite format 3\x00"
DUCKDB_MAGIC = b"DUCK"  # bytes 8-12 of a DuckDB file
PARQUET_MAGIC = b"PAR1"  # first and last 4 bytes of a Parquet file
MAX_PARQUET_FILES = 20
MAX_SHEETS = 20
DOC_FORMATS = ("pdf", "png", "jpeg")  # F41
DOC_MAGIC = {"pdf": b"%PDF-", "png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff"}
MAX_DOC_PAGES = int(os.environ.get("LINKIQ_DOC_MAX_PAGES", "20"))
MAX_DOC_TABLES = 50
NO_DOC_MODEL = ("Reading documents needs the document model (Docling on SIE), and it isn't answering or today's budget "
                "is used up. Nothing was imported; try again later.")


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
    """csv | xlsx | json | sqlite | duckdb | parquet | pdf | png | jpeg, from the bytes first and the file name or
    content type second."""
    found = db_kind(data) or doc_kind(data)
    if found:
        return found
    if data[:4] == b"PK\x03\x04":
        return "xlsx"
    head = data[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:1] in (b"[", b"{"):
        return "json"
    hint = hint.lower()
    return "xlsx" if hint.endswith(".xlsx") or "spreadsheetml" in hint else "csv"


def _text(data: bytes) -> str:
    head = data[:200]
    if head[:2] in (b"\xff\xfe", b"\xfe\xff") or head.count(0) > len(head) // 4:  # UTF-16 (Excel's "Unicode text")
        bom = head[:2] in (b"\xff\xfe", b"\xfe\xff")
        try:
            return data.decode("utf-16" if bom else "utf-16-le" if head[1::2].count(0) > head[::2].count(0) else "utf-16-be")
        except UnicodeDecodeError:
            raise Denied(422, "invalid_file", "That UTF-16 file is damaged. Save it as UTF-8 CSV and import that.") from None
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
    return strip_controls(buf.getvalue())


def _book(data: bytes):
    """An openpyxl workbook (read-only, saved values), after checking how much the zip unpacks to (security #2)."""
    import zipfile

    import openpyxl
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            require(sum(i.file_size for i in infos) <= MAX_XLSX_UNPACKED, 413, "too_large",
                    f"That workbook unpacks to more than {MAX_XLSX_UNPACKED // (1024 * 1024)} MB. Save the sheet as CSV and import that.")
            # Formulas a script wrote without values (openpyxl does) would load as empty columns.
            require(not any(UNCACHED.search(z.read(i)) for i in infos if re.fullmatch(r"xl/worksheets/[^/]+\.xml", i.filename)),
                    422, "formulas_unsaved", "The workbook has formulas without saved results (it was written by a script). "
                    "Open it in Excel or Sheets, save it, and import again.")
    except (zipfile.BadZipFile, ValueError, OSError, RuntimeError):
        raise Denied(422, "invalid_file", "That isn't an Excel workbook LinkIQ can read (BadZipFile).") from None
    try:
        return openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # zip, XML or format errors: all mean "not a workbook we can read"
        raise Denied(422, "invalid_file", f"That isn't an Excel workbook LinkIQ can read ({type(exc).__name__}).") from None


def _sheet(book, name: str, budget: int = MAX_RECORDS) -> tuple[list[str], list[list]] | None:
    """(header, rows) of one worksheet (blank rows skipped), or None without a header and a data row."""
    rows = []
    if not hasattr(book[name], "iter_rows"):  # a chart sheet has no cells
        return None
    for r in book[name].iter_rows(values_only=True):
        if any(v is not None and str(v).strip() for v in r):
            rows.append(list(r))
            require(len(rows) <= budget + 1, 413, "too_large", f"Sheets up to {MAX_RECORDS:,} rows in all.")
    if len(rows) < 2:
        return None
    width = max(i + 1 for r in rows for i, v in enumerate(r) if v is not None and str(v).strip())
    header = [_cell(v).strip() or f"column_{i + 1}" for i, v in enumerate((rows[0] + [None] * width)[:width])]
    return header, [(r + [None] * width)[:width] for r in rows[1:]]


def xlsx_csv(data: bytes, sheet: str | None = None) -> tuple[str, dict]:
    """One worksheet as CSV: the named sheet, else the first one with data. Formulas are read as their saved values."""
    book = _book(data)
    try:
        names = book.sheetnames
        require(not sheet or sheet in names, 422, "no_sheet", f"The workbook has no sheet {sheet!r}. Sheets: {', '.join(names)}.")
        for name in ([sheet] if sheet else names):
            found = _sheet(book, name)
            if found:
                return _csv(*found), {"sheet": name, "sheets": names}
    finally:
        book.close()
    raise Denied(422, "empty_file", "No sheet has a header row and at least one data row.")


def xlsx_sheets(data: bytes) -> list[dict]:
    """Every worksheet with its row count and first columns, so a person can choose which ones to import."""
    book = _book(data)
    try:
        out = []
        for name in book.sheetnames[:100]:
            found = _sheet(book, name)
            out.append({"sheet": name, "rows": len(found[1]) if found else 0, "columns": found[0][:12] if found else [],
                        "importable": bool(found)})
        return out
    finally:
        book.close()


def xlsx_csvs(data: bytes, sheets: list[str]) -> list[tuple[str, str, int]]:
    """[(sheet, CSV, rows)] for the chosen worksheets, read in one pass over the workbook."""
    require(isinstance(sheets, list) and 0 < len(sheets) <= MAX_SHEETS and all(isinstance(s, str) and s for s in sheets), 422,
            "no_sheet", f"Choose 1 to {MAX_SHEETS} sheets.")
    require(len(set(sheets)) == len(sheets), 422, "no_sheet", "Each sheet once.")
    book = _book(data)
    try:
        names = book.sheetnames
        missing = [s for s in sheets if s not in names]
        require(not missing, 422, "no_sheet", f"The workbook has no sheet {missing[0]!r}. Sheets: {', '.join(names)}." if missing else "")
        out, budget = [], MAX_RECORDS
        for name in sheets:
            found = _sheet(book, name, budget)
            require(found, 422, "empty_file", f"Sheet {name!r} has no header row and data row.")
            budget -= len(found[1])
            out.append((name, _csv(*found), len(found[1])))
        return out
    finally:
        book.close()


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
    except (ValueError, RecursionError):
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
    header = list(dict.fromkeys(k for r in rows for k in r))
    require(len(header) <= 500, 413, "too_large", f"JSON records up to 500 fields ({len(header):,} found).")
    return _csv(header, ([r.get(c) for c in header] for r in rows)), {"records": len(rows), "path": path or None}


def to_csv(data: bytes, fmt: str, sheet: str | None = None) -> tuple[str, dict]:
    require(fmt in FORMATS, 422, "invalid_format", "Import a CSV, Excel (.xlsx) or JSON file.")
    if fmt == "xlsx":
        return xlsx_csv(data, sheet)
    if fmt == "json":
        return json_csv(data)
    text = _text(data)
    require(not re.match(r"\s*<(?:!doctype\s+html|html)\b", text[:200], re.I), 422, "not_a_file",
            "That address answered with a web page, not a CSV file. Use the direct download link (or share a Google "
            "Sheet as \"Anyone with the link\").")
    return strip_controls(text), {}  # F36: invisible controls hide text from people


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
        try:
            reply = http.request("GET", url, limit=limit, redirect=True, raw=True, headers={"Accept": "*/*"})
        except Denied as exc:
            if exc.code != "system_unreachable":
                raise
            raise Denied(502, "unreachable", "Couldn't download the file: the server didn't answer in time or refused "
                                             "the connection.") from None
        if reply.status in (401, 403):
            raise Denied(422, "file_auth", f"The file URL needs a sign-in (HTTP {reply.status}). Use a public link "
                                           "(or share it as \"Anyone with the link\").")
        if reply.status in (404, 410):
            raise Denied(422, "not_found", f"Nothing at that file URL (HTTP {reply.status}). Check the link.")
        if reply.status >= 400 or (reply.status >= 300 and not reply.headers.get("location")):
            raise Denied(502, "file_error", f"The file URL answered HTTP {reply.status}. Try again later or check the link.")
        if 300 <= reply.status < 400:
            seen.append(url)
            url = urljoin(url, reply.headers["location"])
            require(len(seen) <= 5, 502, "redirect", "The file URL redirects too many times.")
            continue
        return url, reply.type, reply.body
    raise Denied(502, "redirect", "The file URL redirects too many times.")


# --- documents (F41): PDF, PNG, JPEG -> tables, read by Docling on SIE -------------------------------------------------
def doc_kind(data: bytes) -> str | None:
    """pdf | png | jpeg from a file's first bytes, else None."""
    return next((k for k, magic in DOC_MAGIC.items() if data.startswith(magic)), None)


def doc_format(data: bytes, fmt: str | None, hint: str = "") -> str | None:
    """pdf | png | jpeg when the bytes are one, else None. A file whose format or name says one kind and whose bytes
    say another is refused, never guessed."""
    found = doc_kind(data)
    ext = re.search(r"\.(pdf|png|jpe?g)$", str(hint or "").strip().lower())
    claimed = fmt or ({"jpg": "jpeg"}.get(ext.group(1), ext.group(1)) if ext else None)
    if claimed and (found or claimed in DOC_FORMATS) and claimed != found:
        raise Denied(422, "wrong_file_type", f"That file is marked as {claimed.upper()}, but its contents are "
                     f"{found.upper() if found else 'not a PDF, PNG or JPEG'}. Nothing was imported.")
    return found


def pdf_pages(data: bytes) -> int:
    """Pages a PDF declares (`/Type /Page` objects). shortcut: pages inside compressed object streams aren't seen (0),
    so the page count Docling reports is checked again after reading; parse the page tree if that ever costs too much."""
    return len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", data))


def read_document(sie, data: bytes, fmt: str, trace: list) -> tuple[list[dict], str, list[dict]]:
    """(tables, model, guard flags) of a PDF or page image. Tables are {"page", "index", "header", "rows"}, cells as
    text (numbers are typed later by the CSV import's rules). A PDF with no embedded text (a scan) and every image are
    read with Docling's OCR profile. Refused: too many pages, no document model, no table."""
    require(fmt in DOC_FORMATS, 422, "invalid_format", "Import a PDF, PNG or JPEG document.")
    require(len(data) <= MAX_FILE_BYTES, 413, "too_large", f"Files up to {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    declared = pdf_pages(data) if fmt == "pdf" else 1
    require(declared <= MAX_DOC_PAGES, 413, "too_many_pages",
            f"Documents up to {MAX_DOC_PAGES} pages ({declared} found). Import the pages that hold the tables.")
    model = sie.models.get("document") or ""
    require(model, 503, "document_model", NO_DOC_MODEL)
    started = time.perf_counter()
    ocr = fmt != "pdf"
    out = sie.safe(sie.document, data, fmt, ocr)
    if isinstance(out, dict) and not ocr and not str(out.get("markdown") or "").strip():  # no embedded text: a scan
        ocr = True
        out = sie.safe(sie.document, data, fmt, True)
    doc = out.get("document") if isinstance(out, dict) else None
    require(isinstance(doc, dict), 503, "document_model", NO_DOC_MODEL)
    used = model + (":ocr" if ocr and ":" not in model else "")
    pages = len(doc.get("pages") or {})
    require(pages <= MAX_DOC_PAGES, 413, "too_many_pages", f"Documents up to {MAX_DOC_PAGES} pages ({pages} found). "
            "Import the pages that hold the tables.")
    tables = []
    for t in doc.get("tables") or []:
        grid = ((t.get("data") or {}).get("grid") or []) if isinstance(t, dict) else []
        rows = [[strip_controls(str((c or {}).get("text") or "")).strip() for c in r] for r in grid if isinstance(r, list)]
        rows = [r for r in rows if any(r)]
        if len(rows) < 2:  # a header and at least one row, like any import
            continue
        prov = (t.get("prov") or [{}])[0]
        tables.append({"page": prov.get("page_no"), "index": len(tables) + 1, "header": rows[0], "rows": rows[1:]})
    require(len(tables) <= MAX_DOC_TABLES, 413, "too_large", f"Documents with up to {MAX_DOC_TABLES} tables ({len(tables)} found).")
    on = sorted({t["page"] for t in tables if t["page"]})
    trace.append({"step": "document", "how": f"{used} (SIE)", "ms": round((time.perf_counter() - started) * 1000),
                  "result": f"{len(tables)} table{'s' * (len(tables) != 1)} on {pages} page{'s' * (pages != 1)}"
                            + (f" (page {', '.join(map(str, on))})" if on else "")})
    require(tables, 422, "no_tables", f"No table was found in that document ({pages} page{'s' * (pages != 1)} read by "
            f"{used}). Only tables become data, so nothing was imported.")
    flags = []
    for t in tables:  # F36: extracted text is untrusted; marked here, and kept from models by every later screen
        _, found = screen(sie, [dict(zip(t["header"], r)) for r in t["rows"]], trace, use_model=False)
        flags += [{"table": t["index"], "page": t["page"], **f} for f in found]
    trace.append({"step": "screen", "how": "rules (F36)", "result": f"{len(flags)} extracted cell{'s' * (len(flags) != 1)} flagged"})
    return tables, used, flags


def table_csv(table: dict) -> str:
    return _csv(table["header"], table["rows"])


# --- database files: SQLite, DuckDB, Parquet --------------------------------------------------------------------------
def db_kind(data: bytes) -> str | None:
    """sqlite | duckdb | parquet from a file's first bytes, else None."""
    if data.startswith(SQLITE_MAGIC):
        return "sqlite"
    if data[8:12] == DUCKDB_MAGIC:
        return "duckdb"
    if data[:4] == PARQUET_MAGIC and data[-4:] == PARQUET_MAGIC:
        return "parquet"
    return None


class Files:
    """Database files LinkIQ keeps in its state folder (`files/`): SQLite files (`sqlite:///<path>`) and DuckDB files
    (`duckdb:///<path>`; Parquet files are stored as one DuckDB file, a table each). A person never names a path."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir).resolve() / "files"

    def _target(self, replace: str | None, suffix: str) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        path = Path(replace) if replace else self.dir / f"{uuid.uuid4().hex}{suffix}"
        require(path.resolve().parent == self.dir, 403, "invalid_file", "That isn't a file LinkIQ stored.")
        require(path.suffix == suffix, 422, "wrong_engine", "Upload a new version of the same kind of file "
                f"({'a DuckDB or Parquet' if path.suffix == '.duckdb' else 'a SQLite'} file).")
        return path

    def store(self, data: bytes, replace: str | None = None) -> tuple[str, dict]:
        """(database URL, facts) for a validated copy of a SQLite or DuckDB file. `replace`: an existing stored path to
        overwrite atomically (refresh, by URL or a new upload); it must be the same kind of file."""
        require(len(data) <= MAX_SQLITE_BYTES, 413, "too_large", f"Database files up to {MAX_SQLITE_BYTES // (1024 * 1024)} MB.")
        kind = db_kind(data)
        if kind == "duckdb":
            return self._store_duck(data, replace)
        require(kind == "sqlite" and len(data) >= 512, 422, "invalid_file", "That isn't a SQLite or DuckDB database file.")
        data = bytearray(data)
        if data[18] == 2 or data[19] == 2:  # WAL mode: read it as a plain rollback-journal file (no -wal/-shm needed)
            data[18] = data[19] = 1
        path = self._target(replace, ".sqlite")
        tmp = self.dir / f".{uuid.uuid4().hex}.tmp"
        tmp.write_bytes(bytes(data))
        os.chmod(tmp, 0o600)
        try:
            conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            try:
                conn.execute("PRAGMA trusted_schema = OFF")
                ok = conn.execute("PRAGMA quick_check").fetchone()[0]
                tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'").fetchone()[0]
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
                                     "stored": time.time(), "engine": "sqlite"}

    def _check_duck(self, tmp: Path) -> int:
        """Tables and views in a DuckDB file, opened the way queries open it (read-only, no external access)."""
        from .query import DUCK, _lite_open
        try:
            conn = _lite_open(f"{DUCK[:-1]}{tmp}", 10000)
            try:
                return conn.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'main' "
                                    "AND table_catalog = current_database()").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error as exc:  # DuckDB errors arrive as sqlite3 errors (query._Duck)
            tmp.unlink(missing_ok=True)
            raise Denied(422, "invalid_file", f"DuckDB can't read that file ({str(exc)[:160]}).") from None

    def _store_duck(self, data: bytes, replace: str | None) -> tuple[str, dict]:
        path = self._target(replace, ".duckdb")
        tmp = self.dir / f".{uuid.uuid4().hex}.duckdb"
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        tables = self._check_duck(tmp)
        if not tables:
            tmp.unlink(missing_ok=True)
            require(False, 422, "invalid_file", "That DuckDB file has no tables in its main schema.")
        os.replace(tmp, path)
        return f"duckdb://{path}", {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()[:16], "tables": tables,
                                     "stored": time.time(), "engine": "duckdb"}

    def store_parquet(self, parts: list[tuple[str, bytes]], replace: str | None = None) -> tuple[str, dict]:
        """One DuckDB file with a table per Parquet file (named after the file). DuckDB reads only the copies written
        here (`allowed_paths`, external access otherwise off and locked)."""
        import duckdb
        require(0 < len(parts) <= MAX_PARQUET_FILES, 422, "no_file", f"Choose 1 to {MAX_PARQUET_FILES} Parquet files.")
        require(sum(len(b) for _, b in parts) <= MAX_SQLITE_BYTES, 413, "too_large",
                f"Parquet files up to {MAX_SQLITE_BYTES // (1024 * 1024)} MB together.")
        self._target(replace, ".duckdb")  # refuse a wrong replacement before any work
        work = self.dir / f".{uuid.uuid4().hex}"
        work.mkdir(mode=0o700)
        db = work / "out.duckdb"
        names: list[str] = []
        try:
            files = []
            for i, (name, raw) in enumerate(parts):
                require(db_kind(raw) == "parquet", 422, "invalid_file", f"{str(name)[:80]!r} isn't a Parquet file.")
                table = re.sub(r"[^A-Za-z0-9_]+", "_", Path(str(name or f"table_{i + 1}")).stem).strip("_")[:60] or f"table_{i + 1}"
                table = table if re.match(r"[A-Za-z_]", table) else f"t_{table}"
                while table.lower() in {n.lower() for n in names}:
                    table += "_2"
                names.append(table)
                f = work / f"{i}.parquet"
                f.write_bytes(raw)
                files.append(str(f))
            try:
                conn = duckdb.connect(str(db), config={"autoload_known_extensions": False, "autoinstall_known_extensions": False,
                                                       "threads": 2, "memory_limit": "1GB"})
                try:
                    conn.execute("SET allowed_paths = ?", [files])
                    conn.execute("SET enable_external_access = false")
                    conn.execute("SET lock_configuration = true")
                    for table, f in zip(names, files):
                        conn.execute(f'CREATE TABLE "{table}" AS SELECT * FROM read_parquet(?)', [f])
                    conn.execute("CHECKPOINT")
                finally:
                    conn.close()
            except duckdb.Error as exc:
                raise Denied(422, "invalid_file", f"DuckDB can't read those Parquet files ({str(exc).splitlines()[0][:160]}).") from None
            data = db.read_bytes()
            url, facts = self._store_duck(data, replace)
        finally:
            for f in work.iterdir():
                f.unlink(missing_ok=True)
            work.rmdir()
        return url, facts | {"parquet": names}

    def document(self, name: str) -> Path:
        """F41: where a stored original document lives. Only names LinkIQ made (`<hex>.<format>`) resolve."""
        path = self.dir / str(name)
        require(re.fullmatch(r"[0-9a-f]{32}\.(pdf|png|jpeg)", str(name)) and path.resolve().parent == self.dir, 403,
                "invalid_file", "That isn't a file LinkIQ stored.")
        return path

    def store_document(self, data: bytes, fmt: str, name: str | None = None) -> str:
        """F41: keep the original document (for refresh; never served). `name`: an existing stored one to overwrite."""
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        path = self.document(name or f"{uuid.uuid4().hex}.{fmt}")
        tmp = self.dir / f".{uuid.uuid4().hex}.tmp"
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path.name

    def remove(self, url: str) -> None:
        path = Path(re.sub(r"^(sqlite|duckdb)://", "", str(url)))
        if path.resolve().parent == self.dir:
            path.unlink(missing_ok=True)


def source_of(url: str, final: str, fmt: str, info: dict, encrypt) -> dict:
    """What a URL import remembers: the address to show (no query string) and the full one encrypted, for refresh."""
    sheet = SHEET.match(url)
    shown = f"https://docs.google.com/spreadsheets/d/{sheet.group(1)[:6]}…" if sheet else display_url(url)  # the id is the key
    host = urlsplit(final)
    return {"type": "sheet" if sheet else "url", "url": shown, "fetched_from": f"{host.scheme}://{host.hostname}",
            "format": fmt, "secret": encrypt(url), "fetched": time.time(), **{k: v for k, v in info.items() if k in ("sheet", "sheets", "records")}}
