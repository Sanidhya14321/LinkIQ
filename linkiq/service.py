"""What LinkIQ does, independent of HTTP: ask, conversations, semantic search, suggestions, saved tools."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid

import numpy as np

from .auth import Denied, Who, require
from .planner import Planner
from .query import compile_plan, run
from .sie import SIE
from .store import Store
from .workspaces import Workspaces

SEARCH_MAX_ROWS = 20000  # rows per table embedded for semantic search
SEARCH_BATCH = 256


class Service:
    def __init__(self, store: Store, workspaces: Workspaces, sie: SIE):
        self.store, self.ws, self.sie = store, workspaces, sie
        self.planner = Planner(sie)
        self._search: dict[str, dict] = {}
        self._search_lock = threading.Lock()

    # --- ask ------------------------------------------------------------------------------------------------------
    def ask(self, who: Who, ws: str, question: str, conversation: str | None = None) -> dict:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        question = (question or "").strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Ask a question of up to 500 characters.")
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv and conv["workspace"] == ws, 404, "no_conversation", "That conversation isn't yours or is in another workspace.")
        started = time.perf_counter()
        w = self.ws.get(ws)
        turns = self.store.all("SELECT question, response FROM turns WHERE conversation=? ORDER BY created DESC LIMIT 4",
                               (conversation,)) if conversation else []
        history = []
        for t in reversed(turns):  # oldest first; expand() uses the latest successful one
            r = json.loads(t["response"])
            history.append({"question": r.get("interpreted") or t["question"], "plan": r.get("plan"),
                            "status": "success" if r.get("kind") == "answer" else r.get("kind")})
        unlockable = self.ws.unlockable(ws) if who.role(ws) else []
        res = self.planner.plan(ws, w["meta"], question, history, unlockable)
        out = {"question": question, "interpreted": res.interpreted, "trace": res.trace, "planner": res.planner,
               "workspace": ws, "workspace_label": w["label"]}
        if res.refusal:
            out |= {"kind": "refusal", "message": res.refusal}
        elif res.unlock:
            out |= {"kind": "unlock", "message": res.clarify, "table": res.unlock, "can_unlock": who.owns(ws)}
        elif res.clarify:
            out |= {"kind": "clarify", "message": res.clarify, "choices": res.choices}
        else:
            try:
                result = run(self.ws.url(ws), compile_plan(res.plan, w["meta"]))
                out |= {"kind": "answer", "plan": res.plan, **result,
                        "sources": [{"table": t, "rows": w["meta"]["rows"].get(t)} for t in result["tables"]],
                        "withheld": {t: c for t, c in w["meta"]["pii"].items() if t in result["tables"]}}
            except Denied as exc:
                out |= {"kind": "refusal" if exc.code == "personal_data" else "clarify", "message": exc.message}
            except Exception as exc:  # database problems are shown, never hidden
                out |= {"kind": "error", "message": f"The database couldn't run that: {str(exc).splitlines()[0][:200]}"}
        out["ms"] = round((time.perf_counter() - started) * 1000)
        conversation = self._save_turn(who, ws, conversation, question, out)
        out["conversation"] = conversation
        self.store.audit(ws, who.id, "ask", out["kind"], question=question[:200], planner=res.planner,
                         rows=len(out.get("rows", [])), ms=out["ms"], via=who.via)
        return out

    def _save_turn(self, who: Who, ws: str, conversation: str | None, question: str, out: dict) -> str:
        now = time.time()
        stored = {k: v for k, v in out.items() if k != "rows"} | {"rows": out.get("rows", [])[:200]}
        with self.store.tx() as db:
            if not conversation:
                conversation = "c_" + uuid.uuid4().hex[:12]
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,0,?,?)", (conversation, who.id, ws, question[:80], now, now))
            else:
                db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, conversation))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", ("t_" + uuid.uuid4().hex[:12], conversation, question,
                                                                json.dumps(stored, default=str), now))
        return conversation

    def run_plan(self, who: Who, ws: str, plan: dict) -> dict:
        """Run a plan directly (saved tools, MCP `query`): the same checks as any question."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        meta = self.ws.get(ws)["meta"]
        result = run(self.ws.url(ws), compile_plan(plan, meta))
        self.store.audit(ws, who.id, "query", rows=len(result["rows"]), via=who.via)
        return result

    # --- conversations ----------------------------------------------------------------------------------------------
    def conversations(self, who: Who, ws: str | None = None) -> list[dict]:
        rows = self.store.all("SELECT c.*, (SELECT count(*) FROM turns t WHERE t.conversation=c.id) AS turns FROM conversations c "
                              "WHERE user_id=? ORDER BY pinned DESC, updated DESC LIMIT 200", (who.id,))
        return [r for r in rows if r["workspace"] in who.roles and (ws is None or r["workspace"] == ws)]

    def conversation(self, who: Who, cid: str) -> dict:
        conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (cid, who.id))
        require(conv, 404, "no_conversation", "Conversation not found.")
        turns = [json.loads(t["response"]) | {"id": t["id"], "created": t["created"]} for t in self.store.all(
            "SELECT * FROM turns WHERE conversation=? ORDER BY created", (cid,))]
        return conv | {"turns": turns}

    def update_conversation(self, who: Who, cid: str, title: str | None = None, pinned: bool | None = None) -> None:
        self.conversation(who, cid)
        with self.store.tx() as db:
            if title is not None:
                require(0 < len(title.strip()) <= 80, 422, "invalid_title", "Use 1–80 characters.")
                db.execute("UPDATE conversations SET title=? WHERE id=?", (title.strip(), cid))
            if pinned is not None:
                db.execute("UPDATE conversations SET pinned=? WHERE id=?", (int(pinned), cid))

    def delete_conversation(self, who: Who, cid: str) -> None:
        self.conversation(who, cid)
        with self.store.tx() as db:
            db.execute("DELETE FROM turns WHERE conversation=?", (cid,))
            db.execute("DELETE FROM conversations WHERE id=?", (cid,))

    def summary(self, who: Who, cid: str) -> dict:
        """What was asked and found, built from the stored answers (no model call, so it never invents numbers)."""
        conv = self.conversation(who, cid)
        points = []
        for t in conv["turns"]:
            q = t.get("interpreted") or t["question"]
            if t.get("kind") == "answer" and t.get("rows"):
                cols, row = t["columns"], t["rows"][0]
                if len(t["rows"]) == 1 and len(cols) == 1:
                    found = f"{_fmt(row[cols[0]])}"
                else:
                    label = " ".join(str(row[c]) for c in cols[:-1]) or cols[-1]
                    found = f"{len(t['rows'])} row{'s' if len(t['rows']) != 1 else ''}; first: {label} ({_fmt(row[cols[-1]])})"
                points.append({"question": q, "found": found})
            elif t.get("kind") in ("refusal", "unlock", "clarify", "error"):
                points.append({"question": q, "found": t.get("message", "")[:160]})
        tables = sorted({s["table"] for t in conv["turns"] for s in t.get("sources", [])})
        return {"title": conv["title"], "questions": len(conv["turns"]), "points": points, "tables": tables}

    # --- semantic search over data (SIE encode) --------------------------------------------------------------------
    def _search_index(self, ws: str) -> dict | None:
        w = self.ws.get(ws)
        meta = w["meta"]
        key = json.dumps([meta["shared"], meta["pii"]])
        with self._search_lock:
            hit = self._search.get(ws)
            if hit and hit["key"] == key:
                return hit
        import psycopg
        from psycopg import sql as S
        docs, refs = [], []
        with psycopg.connect(self.ws.url(ws), connect_timeout=8) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = 15000")
            for t in meta["shared"]:
                cols = [c["name"] for c in meta["tables"][t] if c["type"] in ("text", "character varying")
                        and c["name"] not in meta["pii"].get(t, [])]
                if not cols:
                    continue
                key_col = meta["tables"][t][0]["name"]
                schema, name = t.split(".", 1)
                q = S.SQL("SELECT {}, {} FROM {}.{} LIMIT {}").format(
                    S.Identifier(key_col), S.SQL(", ").join(S.Identifier(c) for c in cols),
                    S.Identifier(schema), S.Identifier(name), S.Literal(SEARCH_MAX_ROWS))
                for row in conn.execute(q):
                    text = " · ".join(str(v) for v in row[1:] if v)
                    if text:
                        docs.append(f"{name.replace('_', ' ')}: {text}")
                        refs.append({"table": t, "key": key_col, "id": row[0], **{c: row[i + 1] for i, c in enumerate(cols)}})
        if not docs:
            return None
        vecs = [self.sie.encode(docs[i:i + SEARCH_BATCH]) for i in range(0, len(docs), SEARCH_BATCH)]
        index = {"key": key, "docs": docs, "refs": refs, "vecs": np.vstack(vecs), "built": time.time()}
        with self._search_lock:
            self._search[ws] = index
        return index

    def search(self, who: Who, ws: str, query: str, limit: int = 10) -> dict:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        query = (query or "").strip()
        require(0 < len(query) <= 200, 422, "invalid_query", "Search for up to 200 characters.")
        require(self.sie.ready(), 503, "sie_down", "Semantic search needs the SIE server (make sie).")
        started = time.perf_counter()
        index = self._search_index(ws)
        if not index:
            return {"hits": [], "ms": 0}
        qv = self.sie.encode([query])[0]
        sims = index["vecs"] @ qv
        top = np.argsort(-sims)[:max(limit * 3, 30)]
        docs = [index["docs"][i] for i in top]
        scores = self.sie.safe(self.sie.rerank, query, docs) or [float(sims[i]) for i in top]
        order = sorted(range(len(top)), key=lambda k: -scores[k])[:limit]
        hits = [{**index["refs"][top[k]], "score": round(float(scores[k]), 3), "text": docs[k]} for k in order]
        self.store.audit(ws, who.id, "search", query=query[:120], hits=len(hits), via=who.via)
        return {"hits": hits, "indexed": len(index["docs"]), "ms": round((time.perf_counter() - started) * 1000),
                "how": "MiniLM vectors over every non-personal text column, reranked by the cross-encoder"}

    # --- suggestions (SIE rerank) --------------------------------------------------------------------------------
    def suggestions(self, who: Who, ws: str, context: str = "") -> list[str]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        meta = self.ws.get(ws)["meta"]
        pool = list(dict.fromkeys(self._candidates(ws, meta) + [t["question"] for t in self.saved_tools(who, ws)]))
        if not context:
            last = self.store.one("SELECT t.question FROM turns t JOIN conversations c ON c.id=t.conversation "
                                  "WHERE c.user_id=? AND c.workspace=? ORDER BY t.created DESC LIMIT 1", (who.id, ws))
            context = last["question"] if last else "top revenue, totals and trends by category and year"
        if context and len(pool) > 4:
            scores = self.sie.safe(self.sie.rerank, context, pool)
            if scores:
                pool = [p for _, p in sorted(zip(scores, pool), key=lambda x: -x[0]) if p.lower() != context.lower()]
        return pool[:6]

    def _candidates(self, ws: str, meta: dict) -> list[str]:
        """Questions built from this schema, kept only if the rules plan them (so every chip answers)."""
        key = json.dumps([ws, meta["shared"]])
        if getattr(self, "_cand_key", {}).get(ws) == key:
            return self._cand[ws]
        num_types = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}
        raw = []
        for t in meta["shared"]:
            name = t.split(".", 1)[1].replace("_", " ")
            name = name if name.endswith("s") else name[:-1] + "ies" if name.endswith("y") else name + "s"
            cols = meta["tables"][t]
            pii = set(meta["pii"].get(t, []))
            nums = [c["name"] for c in cols if c["type"] in num_types and c["name"] not in pii
                    and not c["name"].endswith(("_id", "_to", "_by", "_code")) and c["name"] not in ("id", "year")]
            rows = meta.get("rows", {}).get(t) or 0
            cats = [c for c, v in meta.get("values", {}).get(t, {}).items()
                    if c not in pii and 2 <= len(v) <= 40 and len(v) <= rows * 0.5]  # near-unique columns group nothing
            dates = [c["name"] for c in cols if c["type"].startswith(("date", "timestamp"))]
            measure = next((n for n in nums if n in ("total", "amount", "revenue", "sales", "value")), nums[0] if nums else None)
            mtext = "revenue" if measure in ("total", "amount", "revenue", "sales") else (measure or "").replace("_", " ")
            for cat in cats[:2]:
                raw.append(f"How many {name} per {cat.replace('_', ' ')}")
                if measure:
                    raw.append(f"Top 5 {cat.replace('_', ' ')} by {mtext}")
            if measure and dates:
                raw.append(f"{mtext.capitalize()} by year")
        money = any(c["name"] in ("total", "amount", "revenue", "sales") or c["name"] == "unit_price"
                    for t in meta["shared"] for c in meta["tables"][t])
        for t in meta["shared"]:  # small lookup tables with a name: "Top 5 genres by revenue"
            cols = {c["name"] for c in meta["tables"][t]}
            if money and cols & {"name", "title"} and 2 < (meta.get("rows", {}).get(t) or 0) <= 500 \
                    and t.split(".", 1)[1] not in ("employee", "customer", "user", "users"):
                n = t.split(".", 1)[1].replace("_", " ")
                raw.insert(0, f"Top 5 {n if n.endswith('s') else n + 's'} by revenue")
        out = []
        for q in dict.fromkeys(raw):
            plan = self.planner.rules(meta, meta["shared"], q, [])
            if plan:
                try:
                    compile_plan(plan, meta)
                    out.append(q)
                except Denied:
                    pass
        self._cand_key = getattr(self, "_cand_key", {}) | {ws: key}
        self._cand = getattr(self, "_cand", {}) | {ws: out}
        return out

    # --- saved tools -----------------------------------------------------------------------------------------------
    def save_tool(self, who: Who, ws: str, name: str, question: str, plan: dict) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only owners can save tools for the team.")
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{1,48}", name or ""), 422, "invalid_name", "Name it with 2–49 letters, digits or spaces.")
        compile_plan(plan, self.ws.get(ws)["meta"])  # refuse anything that wouldn't run
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        require(not self.store.one("SELECT 1 FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug)), 409, "exists",
                "A tool with that name already exists here.")
        with self.store.tx() as db:
            db.execute("INSERT INTO saved_tools VALUES (?,?,?,?,?,?,?)", (ws, slug, name, question, json.dumps(plan), who.id, time.time()))
        self.store.audit(ws, who.id, "tool.save", name=name)
        return {"slug": slug, "name": name}

    def saved_tools(self, who: Who, ws: str) -> list[dict]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        return [r | {"plan": json.loads(r["plan"])} for r in self.store.all(
            "SELECT s.*, u.name AS author FROM saved_tools s LEFT JOIN users u ON u.id=s.created_by WHERE workspace=? ORDER BY s.created DESC", (ws,))]

    def run_tool(self, who: Who, ws: str, slug: str) -> dict:
        tool = next((t for t in self.saved_tools(who, ws) if t["slug"] == slug), None)
        require(tool, 404, "no_tool", "No saved tool with that name here.")
        return {"tool": tool["name"], "question": tool["question"], **self.run_plan(who, ws, tool["plan"])}

    def delete_tool(self, who: Who, ws: str, slug: str) -> None:
        require(who.owns(ws), 403, "owner_only", "Only owners can remove tools.")
        with self.store.tx() as db:
            db.execute("DELETE FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug))
        self.store.audit(ws, who.id, "tool.delete", slug=slug)


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.2f}"
    if isinstance(v, int) and not (1900 <= v <= 2100):
        return f"{v:,}"
    return str(v)
