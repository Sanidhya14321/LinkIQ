"""F40: labels over a text column that become an ordinary column the planner can ask about.

An owner picks a text column of a dataset table (an import or a copy LinkIQ built, never a source they only read) and a
small label set. A background job labels each row with SIE's decision model (`/v1/decisions`, GLiNER2.5-Decide on SIE
Cloud) or, where that isn't offered, the zero-shot classifier (GLiClass). A label is kept only when its probability
reaches the threshold; other rows get NULL, never a guess. Rows are staged as they are labelled (resumable), billed to the
workspace and the owner (F22/F37: over the daily budget the job pauses), then written into `<col>_label` and
`<col>_label_score` in one transaction; the workspace is profiled again so "how many tickets are about refunds" is a
normal plan. A note on the table says the column is model-derived, and it is shown with every answer that reads it.
"""
from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .alliance import BILL
from .auth import Who, require
from .datasets import personal
from .sie import FEATURE, SPENT
from .workspaces import hidden

MAX_ROWS = int(os.environ.get("LINKIQ_LABEL_MAX_ROWS", "5000"))
THRESHOLD = float(os.environ.get("LINKIQ_LABEL_THRESHOLD", "0.5"))
# GLiClass scores are not calibrated probabilities (a wrong label scored 0.76 on the live check): stricter floor
FALLBACK_THRESHOLD = float(os.environ.get("LINKIQ_LABEL_FALLBACK_THRESHOLD", "0.9"))
WORKERS = int(os.environ.get("LINKIQ_LABEL_WORKERS", "4"))  # /v1/decisions takes one text per call
BATCH = 32
TEXT_TYPES = ("text", "character varying", "character")


def check_labels(raw) -> list[dict]:
    """[{"name", "description"?}] from a list of names, of objects, or a comma-separated string."""
    if isinstance(raw, str):
        raw = [p for p in raw.split(",")]
    require(isinstance(raw, list), 422, "invalid_labels", "Send labels as a list, such as billing, delivery, refund, other.")
    out = []
    for item in raw:
        name, desc = (item.get("name"), item.get("description")) if isinstance(item, dict) else (item, None)
        name = " ".join(str(name or "").split())
        desc = " ".join(str(desc or "").split()) or None
        require(0 < len(name) <= 40 and (desc is None or len(desc) <= 200), 422, "invalid_labels",
                "Each label is 1 to 40 characters, and a description up to 200.")
        out.append({"name": name, **({"description": desc} if desc else {})})
    names = [x["name"].lower() for x in out]
    require(2 <= len(out) <= 20 and len(set(names)) == len(names), 422, "invalid_labels",
            "Give 2 to 20 different labels.")
    return out


class Labeller:
    def __init__(self, store, workspaces, datasets, sie, after=None):
        self.store, self.ws, self.datasets, self.sie = store, workspaces, datasets, sie
        self.after = after  # called with the workspace once its labels are written (search index)
        self.spawn = lambda fn: threading.Thread(target=fn, daemon=True, name="labels").start()
        self._lock = threading.Lock()
        self._running: dict[str, threading.Event] = {}  # job id -> cancel flag
        with store.tx() as db:  # a job that was running when LinkIQ stopped resumes when started again
            db.execute("UPDATE label_jobs SET state='paused', note='stopped when LinkIQ restarted' WHERE state='running'")

    # --- API ---------------------------------------------------------------------------------------------------------
    def start(self, who: Who, ws: str, data: dict) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only the dataset's owner can add labels (from the web app).")
        require(not who.scopes.get(ws), 403, "scoped", "Your access covers only some rows here, so labelling is off.")
        w = self.ws.get(ws)
        require(w["kind"] == "dataset", 422, "not_a_dataset",
                "Labels are added to datasets you built or imported. Copy a database table into a dataset first.")
        meta, table, column = w["meta"], data.get("table"), data.get("column")
        require(isinstance(table, str) and table in meta["shared"], 404, "unknown_table", "That table isn't in this dataset.")
        cols = dict((c["name"], c["type"]) for c in meta["tables"][table])
        require(isinstance(column, str) and column in cols, 404, "unknown_column", f"{table} has no column {column!r}.")
        require(column not in hidden(meta, table) and not personal(column), 403, "personal_column",
                "That column holds personal data, so it is never sent to a model or labelled.")
        require(cols[column] in TEXT_TYPES, 422, "not_text", "Pick a text column.")
        rows = int(meta.get("rows", {}).get(table) or 0)
        require(rows <= MAX_ROWS, 413, "too_many_rows",
                f"{table} has {rows:,} rows; labels are added to tables up to {MAX_ROWS:,} rows (LINKIQ_LABEL_MAX_ROWS).")
        labels = check_labels(data.get("labels"))
        threshold = data.get("threshold", THRESHOLD)
        require(isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and 0.3 <= threshold <= 0.99,
                422, "invalid_threshold", "The threshold is a probability between 0.3 and 0.99.")
        out = f"{column[:50]}_label"
        old = self.store.one("SELECT * FROM label_jobs WHERE ws=? AND tbl=? AND col=?", (ws, table, column))
        require(out not in cols or old, 409, "column_exists",  # a job row means LinkIQ wrote (or may write) it
                f"{table} already has a column {out} that LinkIQ didn't write.")
        key = self.datasets.label_key(ws, table)
        same = old and json.loads(old["labels"]) == labels and old["threshold"] == float(threshold)
        with self._lock:
            require(not (old and old["id"] in self._running), 409, "label_running",
                    "Labels for that column are being added. Cancel the job first.")
            if old and same and old["state"] in ("paused", "cancelled", "failed"):
                job = old["id"]  # resume: rows already staged are kept
                with self.store.tx() as db:
                    db.execute("UPDATE label_jobs SET state='running', note=NULL, total=?, updated=? WHERE id=?",
                               (rows, time.time(), job))
            else:
                if old:
                    self.datasets.label_drop(f"job_{old['id']}")
                job = uuid.uuid4().hex[:12]
                with self.store.tx() as db:
                    db.execute("DELETE FROM label_jobs WHERE ws=? AND tbl=? AND col=?", (ws, table, column))
                    db.execute("INSERT INTO label_jobs (id, ws, tbl, col, labels, threshold, state, total, trace, created_by, "
                               "created, updated) VALUES (?,?,?,?,?,?,'running',?,'[]',?,?,?)",
                               (job, ws, table, column, json.dumps(labels), float(threshold), rows, who.id, time.time(),
                                time.time()))
            self._running[job] = threading.Event()
        self.store.audit(ws, who.id, "labels.start", table=table, column=column, labels=[x["name"] for x in labels],
                         threshold=threshold, resumed=bool(old and same and old["id"] == job))
        bill = {"ws": ws, "org": who.org, "user": who.email}
        self.spawn(lambda: self._safe_run(job, key, bill))
        return self.job(job)

    def jobs(self, who: Who, ws: str) -> list[dict]:
        require(who.owns(ws), 403, "owner_only", "Only the dataset's owner can see its label jobs.")
        return [self._view(r) for r in self.store.all("SELECT * FROM label_jobs WHERE ws=? ORDER BY created DESC", (ws,))]

    def cancel(self, who: Who, ws: str, job: str) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only the dataset's owner can cancel labelling.")
        row = self.store.one("SELECT * FROM label_jobs WHERE id=? AND ws=?", (job, ws))
        require(row, 404, "no_job", "No such label job.")
        with self._lock:
            flag = self._running.get(job)
        require(flag, 409, "not_running", "That job isn't running.")
        flag.set()
        self.store.audit(ws, who.id, "labels.cancel", table=row["tbl"], column=row["col"])
        return self._view(row) | {"state": "cancelling"}

    def job(self, job: str) -> dict:
        return self._view(self.store.one("SELECT * FROM label_jobs WHERE id=?", (job,)))

    @staticmethod
    def _view(r: dict) -> dict:
        return {"id": r["id"], "table": r["tbl"], "column": r["col"], "label_column": f"{r['col'][:50]}_label",
                "labels": json.loads(r["labels"]), "threshold": r["threshold"], "state": r["state"], "done": r["done"],
                "total": r["total"], "labelled": r["labelled"], "unsure": r["done"] - r["labelled"], "model": r["model"],
                "note": r["note"], "trace": json.loads(r["trace"] or "[]"), "updated": r["updated"]}

    # --- the job -----------------------------------------------------------------------------------------------------
    def _set(self, job: str, **cols) -> None:
        cols["updated"] = time.time()
        with self.store.tx() as db:
            db.execute(f"UPDATE label_jobs SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), job))

    def _trace(self, job: str, step: dict) -> None:
        row = self.store.one("SELECT trace FROM label_jobs WHERE id=?", (job,))
        self._set(job, trace=json.dumps((json.loads(row["trace"] or "[]") + [step])[-20:]))

    def _safe_run(self, job: str, key: str, bill: dict) -> None:
        FEATURE.set("column labels (F40)")
        SPENT.set([0.0, 0])
        BILL.set(bill)  # F37: the workspace's and the owner's daily budgets
        try:
            self._run(job, key)
        except Exception as exc:
            note = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
            self._set(job, state="failed", note=note)
            r = self.store.one("SELECT ws, created_by FROM label_jobs WHERE id=?", (job,))
            self.store.audit(r["ws"], r["created_by"], "labels.failed", "failed", job=job, note=note)
        finally:
            with self._lock:
                self._running.pop(job, None)

    def _run(self, job: str, key: str) -> None:
        r = self.store.one("SELECT * FROM label_jobs WHERE id=?", (job,))
        ws, table, column, threshold = r["ws"], r["tbl"], r["col"], r["threshold"]
        labels, stage, flag = json.loads(r["labels"]), f"job_{job}", self._running[job]
        done, labelled = r["done"], r["labelled"]
        while not flag.is_set():
            rows = self.datasets.label_pending(table, column, key, stage, BATCH)
            if not rows:
                break
            got = self._label(job, column, labels, threshold, [t for _, t in rows])
            if got is None:  # models unreachable or the daily budget reached: nothing staged, the job resumes later
                note = "daily model budget reached" if (BILL.get() or {}).get("budget") else "the models aren't answering"
                self._set(job, state="paused", note=f"Paused: {note}. Start it again to continue.")
                self._trace(job, {"step": "pause", "note": note, "done": done})
                self.store.audit(ws, r["created_by"], "labels.paused", "paused", job=job, note=note, done=done)
                return
            self.datasets.label_stage(stage, [(k, lab, score) for (k, _), (lab, score) in zip(rows, got)])
            done += len(rows)
            labelled += sum(1 for lab, _ in got if lab is not None)
            self._set(job, done=done, labelled=labelled)
        if flag.is_set():
            self._set(job, state="cancelled", note="Cancelled. Start it again with the same labels to continue.")
            return
        model = self.store.one("SELECT model FROM label_jobs WHERE id=?", (job,))["model"] or "no model"
        out, score = f"{column[:50]}_label", f"{column[:50]}_label_score"
        names = ", ".join(x["name"] for x in labels)
        if model == self.sie.models["classify"]:
            threshold = max(threshold, FALLBACK_THRESHOLD)
        comment = (f"Model-derived by LinkIQ ({model}) from {column}: one of {names}; NULL where the probability was "
                   f"below {threshold:g}. Not ground truth.")
        labelled = self.datasets.label_finish(table, key, stage, out, score, comment)
        self.ws.reload(ws)  # the planner sees the new columns and their values
        with self.store.tx() as db:  # F30 note, shown with every answer on this table
            db.execute("DELETE FROM knowledge_notes WHERE ws=? AND tbl=? AND col=?", (ws, table, out))
            db.execute("INSERT INTO knowledge_notes VALUES (?,?,?,?,?,?,?)",
                       (uuid.uuid4().hex[:12], r["created_by"], ws, table, out, comment, time.time()))
        self._set(job, state="done", labelled=labelled, note=None)
        self.store.audit(ws, r["created_by"], "labels.done", job=job, table=table, column=out, model=model, rows=done,
                         labelled=labelled)
        if self.after:
            self.after(ws)

    def _label(self, job: str, column: str, labels: list[dict], threshold: float,
               texts: list[str]) -> list[tuple[str | None, float | None]] | None:
        """(label or None, probability) per text; None when no model answered (the caller pauses)."""
        sie, names = self.sie, [x["name"] for x in labels]
        todo = [i for i, t in enumerate(texts) if t.strip()]  # empty text: no call, no label
        out: list[tuple[str | None, float | None]] = [(None, None)] * len(texts)
        if not todo:
            return out
        model, t0 = sie.models.get("decide"), time.perf_counter()
        if model and model not in sie.broken:
            choices = [{"value": x["name"], **({"description": x["description"]} if x.get("description") else {})}
                       for x in labels]
            instr = f"Which label best describes this {column.replace('_', ' ')}?"
            with ThreadPoolExecutor(max_workers=max(1, WORKERS)) as pool:  # each call carries the job's context (bill)
                futs = [pool.submit(contextvars.copy_context().run, sie.safe, sie.decide, texts[i], instr, choices,
                                    default=None) for i in todo]
                got = [f.result() for f in futs]
            if all(g is not None for g in got):
                self._model(job, model, "decisions", len(todo), t0)
                for i, (choice, p) in zip(todo, got):
                    out[i] = (choice if choice in names and p >= threshold else None, round(p, 4))
                return out
            if model not in sie.broken:
                return None
            self._trace(job, {"step": "fallback", "model": model, "note": sie.broken[model][:120]})
        classify = sie.models["classify"]
        got = sie.safe(sie.classify_many, [texts[i] for i in todo], names, default=None)
        if got is None or len(got) != len(todo):
            return None
        self._model(job, classify, "extract labels", len(todo), t0)
        threshold = max(threshold, FALLBACK_THRESHOLD)
        for i, ranked in zip(todo, got):
            choice, p = ranked[0] if ranked else (None, 0.0)
            out[i] = (choice if choice in names and p >= threshold else None, round(p, 4))
        return out

    def _model(self, job: str, model: str, how: str, n: int, t0: float) -> None:
        """Trace: which model labelled a batch and how long it took; the job records the model it used."""
        ms = round((time.perf_counter() - t0) * 1000)
        self._set(job, model=model)
        self._trace(job, {"step": "label", "model": model, "via": how, "rows": n, "ms": ms})
