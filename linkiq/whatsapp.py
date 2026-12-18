"""F33: ask LinkIQ from WhatsApp (Meta's WhatsApp Cloud API).

    LINKIQ_WA_VERIFY_TOKEN  the verify token typed into the Meta app's webhook settings (GET handshake)
    LINKIQ_WA_APP_SECRET    the Meta app secret: signs every webhook POST (X-Hub-Signature-256)
    LINKIQ_WA_TOKEN         access token for the Graph API (sending replies); never logged
    LINKIQ_WA_PHONE_ID      the business phone number id replies are sent from

All four set -> on; otherwise the endpoints 404. A message is answered only for a number bound to a person by a
one-time code that person made in the app, through `Service.ask_all` as that person (read-only: row rules, personal
columns and masking all apply there). Replies are sent from a background thread so the webhook returns 200 at once.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time

import httpx

from .auth import Denied, Limiter, require

log = logging.getLogger("linkiq.whatsapp")
GRAPH = "https://graph.facebook.com/v27.0"
MAX_CHARS = 4096  # WhatsApp's limit for a text body
CODE_TTL = 10 * 60
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I to misread
SHOWN_ROWS = 10
HELP = ("To ask LinkIQ from WhatsApp, link this number first: in LinkIQ open Use in Claude / Cursor, create a "
        "WhatsApp code and send it here as: link <code>")
TEXT_ONLY = "Sorry, I can only read text messages. Type your question."
MORE = "\n… (cut short: open LinkIQ to see the full answer)"


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def clip(text: str, limit: int = MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - len(MORE)] + MORE


def render(out: dict) -> tuple[str, list[dict]]:
    """(plain text reply, numbered options the person can pick by replying with a number)."""
    kind = out.get("kind")
    if kind == "answer":
        cols, rows = out.get("columns") or [], out.get("rows") or []
        label = out.get("workspace_label") or (out.get("routed") or {}).get("label") or "LinkIQ"
        if not rows:
            return f"{label}: no rows match.", []
        if len(rows) == 1 and len(cols) == 1:
            return f"{label}: {cols[0]} = {rows[0].get(cols[0])}", []
        lines = [f"{label}: {len(rows)} row{'s' if len(rows) != 1 else ''}{' (capped)' if out.get('capped') else ''}",
                 " | ".join(map(str, cols))]
        lines += [f"{i}. " + " | ".join(str(r.get(c, "")) for c in cols) for i, r in enumerate(rows[:SHOWN_ROWS], 1)]
        if len(rows) > SHOWN_ROWS:
            lines.append(f"… and {len(rows) - SHOWN_ROWS} more rows in LinkIQ.")
        return "\n".join(lines), []
    if kind == "clarify":
        ws = out.get("workspace")
        options = [{"label": s["label"], "workspace": s["workspace"]} for s in out.get("sources") or []]
        options += [{"label": c["label"], "workspace": ws, "plan": c["plan"]} for c in out.get("choices") or []]
        text = out.get("message") or "Could you say more?"
        if options:
            text += "\n" + "\n".join(f"{i}. {o['label']}" for i, o in enumerate(options, 1)) + "\nReply with a number."
        return text, options
    if kind == "pending":
        a = out.get("approval") or {}
        args = ", ".join(f"{k}={v}" for k, v in (a.get("arguments") or {}).items())
        return (f"“{a.get('title', 'That tool')}”{f' ({args})' if args else ''} may change data, so I sent it to the "
                "owner for approval. I'll message you here when they decide."), []
    if kind == "confirm":
        return "That would call a tool that needs checking first. Open LinkIQ to review and confirm it.", []
    return out.get("message") or "I couldn't answer that. Try asking in LinkIQ.", []


class WhatsApp:
    def __init__(self, store, auth, service, env=None):
        env = os.environ if env is None else env
        self.verify_token, self.secret = env.get("LINKIQ_WA_VERIFY_TOKEN", ""), env.get("LINKIQ_WA_APP_SECRET", "")
        self.token, self.phone_id = env.get("LINKIQ_WA_TOKEN", ""), env.get("LINKIQ_WA_PHONE_ID", "")
        self.store, self.auth, self.service = store, auth, service
        self.limiter = Limiter(limit=5)  # wrong link codes per number in 15 minutes
        # shortcut: pending numbered options live in memory (lost on restart: the person asks again); fine for one process
        self.pending: dict[str, dict] = {}

    @property
    def enabled(self) -> bool:
        return all((self.verify_token, self.secret, self.token, self.phone_id))

    def _on(self) -> None:
        require(self.enabled, 404, "not_found", "Not found.")

    # --- Meta's webhook ----------------------------------------------------------------------------------------
    def verify(self, mode: str, token: str, challenge: str) -> str:
        self._on()
        ok = mode == "subscribe" and hmac.compare_digest(token.encode(), self.verify_token.encode())
        require(ok, 403, "bad_verify_token", "Verification failed.")
        return challenge

    def signed(self, raw: bytes, header: str) -> bool:
        want = "sha256=" + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(want.encode(), (header or "").encode())

    def receive(self, raw: bytes, signature: str, background: bool = True) -> dict:
        """The webhook POST: the signature first, then each new message is answered in a background thread."""
        self._on()
        require(self.signed(raw, signature), 403, "bad_signature", "Signature check failed.")
        try:
            payload = json.loads(raw)
        except ValueError:
            raise Denied(400, "bad_payload", "Not JSON.") from None
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                for msg in (change.get("value") or {}).get("messages") or []:
                    sender = msg.get("from") or msg.get("from_user_id")
                    if not (sender and msg.get("id")) or not self._first_time(msg["id"]):
                        continue
                    if background:
                        threading.Thread(target=self.handle, args=(sender, msg), daemon=True).start()
                    else:
                        self.handle(sender, msg)
        return {"ok": True}

    def _first_time(self, mid: str) -> bool:
        with self.store.tx() as db:
            return db.execute("INSERT OR IGNORE INTO wa_seen VALUES (?,?)", (mid[:200], time.time())).rowcount == 1

    # --- linking ---------------------------------------------------------------------------------------------
    def new_code(self, who) -> dict:
        self._on()
        require(who.via == "session", 403, "session_only", "Create WhatsApp codes from the web app.")
        code = "".join(secrets.choice(ALPHABET) for _ in range(8))
        with self.store.tx() as db:  # one live code per person: a new one replaces the last
            db.execute("INSERT INTO wa_codes VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET hash=excluded.hash,"
                       " expires=excluded.expires", (_digest(code), who.id, time.time() + CODE_TTL))
        self.store.audit(None, who.id, "whatsapp.code")
        return {"code": code, "expires_in": CODE_TTL}

    def links(self, who) -> list[dict]:
        self._on()
        return [{"phone": "…" + r["phone"][-4:], "created": r["created"]}
                for r in self.store.all("SELECT phone, created FROM wa_links WHERE user_id=? ORDER BY created", (who.id,))]

    def _link(self, phone: str, code: str) -> str:
        if self.limiter.blocked(phone):
            return "Too many wrong codes. Try again in 15 minutes."
        with self.store.tx() as db:
            row = db.execute("SELECT user_id FROM wa_codes WHERE hash=? AND expires>?", (_digest(code), time.time())).fetchone()
            if row:
                db.execute("DELETE FROM wa_codes WHERE user_id=?", (row["user_id"],))  # one use only
                db.execute("INSERT INTO wa_links VALUES (?,?,?) ON CONFLICT(phone) DO UPDATE SET user_id=excluded.user_id,"
                           " created=excluded.created", (phone, row["user_id"], time.time()))
        if not row:
            self.limiter.fail(phone)
            return "That code isn't valid or has expired. Create a new one in LinkIQ."
        self.store.audit(None, row["user_id"], "whatsapp.link", phone="…" + phone[-4:])
        return "Linked. Ask me anything about your LinkIQ sources. Send unlink to disconnect this number."

    # --- a message ------------------------------------------------------------------------------------------
    def handle(self, phone: str, msg: dict) -> None:
        try:
            reply = self._reply(phone, msg)
        except Denied as exc:
            reply = exc.message
        except Exception:  # noqa: BLE001 - the person still gets an answer; details stay in the log
            log.exception("whatsapp message failed")
            reply = "Something went wrong on our side. Try again, or ask in LinkIQ."
        self.send(phone, clip(reply))

    def _reply(self, phone: str, msg: dict) -> str:
        from .sie import FEATURE
        FEATURE.set("WhatsApp (F33)")  # a background thread: bill its SIE calls to this feature
        if msg.get("type") != "text":
            return TEXT_ONLY
        text = ((msg.get("text") or {}).get("body") or "").strip()
        if m := re.fullmatch(r"link\s+([A-Za-z0-9]{4,16})", text, re.I):
            return self._link(phone, m.group(1))
        link = self.store.one("SELECT user_id FROM wa_links WHERE phone=?", (phone,))
        who = self.auth.who_user(link["user_id"], "whatsapp") if link else None
        if who is None:
            return HELP
        if text.lower() == "unlink":
            with self.store.tx() as db:
                db.execute("DELETE FROM wa_links WHERE phone=?", (phone,))
            self.pending.pop(phone, None)
            self.store.audit(None, who.id, "whatsapp.unlink", phone="…" + phone[-4:])
            return "Unlinked. This number can't ask LinkIQ any more."
        pending = self.pending.pop(phone, None)
        if pending and text.isdigit() and 1 <= int(text) <= len(pending["options"]):
            o = pending["options"][int(text) - 1]
            if "plan" in o:
                out = self.service.ask(who, o["workspace"], pending["question"], pending.get("conversation"), choice=o["plan"])
            else:
                out = self.service.ask_all(who, pending["question"], workspace=o["workspace"])
        else:
            out = self.service.ask_all(who, text)
        tool = out.get("tool") or {}
        if out.get("kind") == "confirm" and tool.get("read_only") is False:  # F35: a change goes to the owner's inbox
            try:
                out = self.service.approvals.request(who, out["workspace"], tool["name"], out.get("arguments"),
                                                     out.get("question") or text)
            except Denied:  # inputs missing or not shared: the person checks them in the app
                pass
        reply, options = render(out)
        if options:
            self.pending[phone] = {"question": out.get("question") or text, "options": options,
                                   "conversation": out.get("conversation")}
        return reply

    def tell(self, user_id: str, text: str) -> None:
        """F35: tell a person on every number linked to them (an approval decided); sent in the background."""
        if not self.enabled:
            return
        for r in self.store.all("SELECT phone FROM wa_links WHERE user_id=?", (user_id,)):
            threading.Thread(target=self.send, args=(r["phone"], clip(text)), daemon=True).start()

    def send(self, phone: str, text: str) -> None:
        try:
            r = httpx.post(f"{GRAPH}/{self.phone_id}/messages", timeout=15,
                           headers={"Authorization": f"Bearer {self.token}"},
                           json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
                                 "type": "text", "text": {"preview_url": False, "body": text}})
            if r.status_code >= 400:
                log.warning("whatsapp send failed status=%s", r.status_code)
        except httpx.HTTPError as exc:
            log.warning("whatsapp send failed: %s", type(exc).__name__)
