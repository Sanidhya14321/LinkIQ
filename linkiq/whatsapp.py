"""F33: ask LinkIQ from WhatsApp (Meta's WhatsApp Cloud API).

    LINKIQ_WA_VERIFY_TOKEN  the verify token typed into the Meta app's webhook settings (GET handshake)
    LINKIQ_WA_APP_SECRET    the Meta app secret: signs every webhook POST (X-Hub-Signature-256)
    LINKIQ_WA_TOKEN         access token for the Graph API (sending replies); never logged
    LINKIQ_WA_PHONE_ID      the business phone number id replies are sent from

All four set -> on; otherwise the endpoints 404. A message is answered only for a number bound to a person by a
one-time code that person made in the app, through `Service.ask_all` as that person (read-only: row rules, personal
columns and masking all apply there). Replies are sent from a background thread so the webhook returns 200 at once.

F42: a voice note from a linked number is fetched from Meta (GET /<media id> -> a short-lived URL on Meta's media host,
then GET with the token), transcribed by SIE, echoed back ("I heard: …") and asked as if typed. The audio is never stored.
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
from .extras import looks_english
from .systems import Http

log = logging.getLogger("linkiq.whatsapp")
GRAPH = "https://graph.facebook.com/v27.0"
MAX_CHARS = 4096  # WhatsApp's limit for a text body
CODE_TTL = 10 * 60
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I to misread
SHOWN_ROWS = 10
HELP = ("To ask LinkIQ from WhatsApp, link this number first: in LinkIQ open Use in Claude / Cursor, create a "
        "WhatsApp code and send it here as: link <code>")
TEXT_ONLY = "Sorry, I can only read text and voice messages. Type your question."
MORE = "\n… (cut short: open LinkIQ to see the full answer)"
# F42: voice notes
MAX_AUDIO = 1024 * 1024  # about 5 minutes of a WhatsApp voice note (Opus); Meta allows 16 MB, a question needs far less
MEDIA_HOST = ".fbsbx.com"  # Meta's media host (lookaside.fbsbx.com): the only place the token is sent for a download
CANT = "I couldn't fetch that voice note. Please type your question."
UNCLEAR = "I couldn't make that out. Please type your question."
VOICE_OFF = "Voice questions need the speech model, which isn't available right now. Please type your question."
TOO_LONG = "That voice note is too long. Please keep it short, or type your question."
# What Whisper "hears" in silence or noise (probed: 3 s of silence -> "Thank you.", noise -> "¡Gracias!")
NOT_SPEECH = {"", "you", "thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching",
              "gracias", "obrigado", "obrigada", "merci", "danke", "bye", "ok", "okay", "music", "applause"}


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def heard(text: str) -> str:
    """The transcript, or "" when it is empty or only what the model produces from silence or noise."""
    plain = re.sub(r"[^\w\s']", " ", text).strip().lower()
    return "" if " ".join(plain.split()) in NOT_SPEECH or not re.search(r"[^\W\d_]", plain) else text.strip()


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


class Channel:
    """What every chat channel shares (F33 WhatsApp, F39 Slack): a one-time code binds a channel identity to a person,
    who then asks read-only as themselves; asked-back options are numbered; a data-changing tool call goes to the F35
    approval inbox. A subclass names its tables, words and how it sends."""
    NAME, LABEL, FEATURE, TABLE, COL, NOUN = "whatsapp", "WhatsApp", "WhatsApp (F33)", "wa", "phone", "number"
    HELP = HELP

    def __init__(self, store, auth, service):
        self.store, self.auth, self.service = store, auth, service
        self.limiter = Limiter(limit=5)  # wrong link codes per identity in 15 minutes
        # shortcut: pending numbered options live in memory (lost on restart: the person asks again); fine for one process
        self.pending: dict[str, dict] = {}

    def _on(self) -> None:
        require(self.enabled, 404, "not_found", "Not found.")

    def _first_time(self, mid: str) -> bool:
        with self.store.tx() as db:
            return db.execute(f"INSERT OR IGNORE INTO {self.TABLE}_seen VALUES (?,?)", (mid[:200], time.time())).rowcount == 1

    # --- linking ---------------------------------------------------------------------------------------------
    def new_code(self, who) -> dict:
        self._on()
        require(who.via == "session", 403, "session_only", f"Create {self.LABEL} codes from the web app.")
        code = "".join(secrets.choice(ALPHABET) for _ in range(8))
        with self.store.tx() as db:  # one live code per person: a new one replaces the last
            db.execute(f"INSERT INTO {self.TABLE}_codes VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET hash=excluded.hash,"
                       " expires=excluded.expires", (_digest(code), who.id, time.time() + CODE_TTL))
        self.store.audit(None, who.id, f"{self.NAME}.code")
        return {"code": code, "expires_in": CODE_TTL}

    def links(self, who) -> list[dict]:
        self._on()
        return [{self.COL: "…" + r["k"][-4:], "created": r["created"]} for r in self.store.all(
            f"SELECT {self.COL} AS k, created FROM {self.TABLE}_links WHERE user_id=? ORDER BY created", (who.id,))]

    def _link(self, key: str, code: str) -> str:
        if self.limiter.blocked(key):
            return "Too many wrong codes. Try again in 15 minutes."
        with self.store.tx() as db:
            row = db.execute(f"SELECT user_id FROM {self.TABLE}_codes WHERE hash=? AND expires>?",
                             (_digest(code), time.time())).fetchone()
            if row:
                db.execute(f"DELETE FROM {self.TABLE}_codes WHERE user_id=?", (row["user_id"],))  # one use only
                db.execute(f"INSERT INTO {self.TABLE}_links VALUES (?,?,?) ON CONFLICT({self.COL}) DO UPDATE SET"
                           " user_id=excluded.user_id, created=excluded.created", (key, row["user_id"], time.time()))
        if not row:
            self.limiter.fail(key)
            return "That code isn't valid or has expired. Create a new one in LinkIQ."
        self.store.audit(None, row["user_id"], f"{self.NAME}.link", **{self.COL: "…" + key[-4:]})
        return f"Linked. Ask me anything about your LinkIQ sources. Send unlink to disconnect this {self.NOUN}."

    # --- a message ------------------------------------------------------------------------------------------
    def _answer(self, key: str, text: str, can_link: bool = True) -> str:
        """The reply to one text from `key`: link, unlink, a numbered pick, or a question asked as the linked person."""
        from .sie import FEATURE
        FEATURE.set(self.FEATURE)  # a background thread: bill its SIE calls to this feature
        if m := re.fullmatch(r"link\s+([A-Za-z0-9]{4,16})", text, re.I):
            if can_link:
                return self._link(key, m.group(1))
            with self.store.tx() as db:  # seen by everyone in the channel: void it
                db.execute(f"DELETE FROM {self.TABLE}_codes WHERE hash=?", (_digest(m.group(1)),))
            return "Link codes only work in a direct message. That code is now void: create a new one and DM it to me."
        link = self.store.one(f"SELECT user_id FROM {self.TABLE}_links WHERE {self.COL}=?", (key,))
        who = self.auth.who_user(link["user_id"], self.NAME) if link else None
        if who is None:
            return self.HELP
        from .alliance import BILL
        BILL.set({"org": who.org, "user": who.email})  # F37: the person's caps; service.ask adds the source's
        if text.lower() == "unlink":
            with self.store.tx() as db:
                db.execute(f"DELETE FROM {self.TABLE}_links WHERE {self.COL}=?", (key,))
            self.pending.pop(key, None)
            self.store.audit(None, who.id, f"{self.NAME}.unlink", **{self.COL: "…" + key[-4:]})
            return f"Unlinked. This {self.NOUN} can't ask LinkIQ any more."
        pending = self.pending.pop(key, None)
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
            self.pending[key] = {"question": out.get("question") or text, "options": options,
                                 "conversation": out.get("conversation")}
        return reply


class WhatsApp(Channel):
    def __init__(self, store, auth, service, env=None):
        env = os.environ if env is None else env
        self.verify_token, self.secret = env.get("LINKIQ_WA_VERIFY_TOKEN", ""), env.get("LINKIQ_WA_APP_SECRET", "")
        self.token, self.phone_id = env.get("LINKIQ_WA_TOKEN", ""), env.get("LINKIQ_WA_PHONE_ID", "")
        super().__init__(store, auth, service)
        self.http = Http()  # F42 media downloads: checked, pinned, size-capped, no redirects

    @property
    def enabled(self) -> bool:
        return all((self.verify_token, self.secret, self.token, self.phone_id))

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
        if msg.get("type") == "audio":
            return self._voice(phone, msg.get("audio") or {})
        if msg.get("type") != "text":
            return TEXT_ONLY
        return self._answer(phone, ((msg.get("text") or {}).get("body") or "").strip())

    # --- F42: voice notes -----------------------------------------------------------------------------------------
    def _voice(self, phone: str, audio: dict) -> str:
        """Linked number only (else the same instruction as text, nothing downloaded); the transcript is echoed, then
        asked exactly like a typed question. Anything unclear asks the person to type instead of guessing."""
        from .alliance import BILL
        from .sie import FEATURE
        link = self.store.one("SELECT user_id FROM wa_links WHERE phone=?", (phone,))
        who = self.auth.who_user(link["user_id"], self.NAME) if link else None
        if who is None:
            return self.HELP
        FEATURE.set("WhatsApp voice (F42)")
        BILL.set({"org": who.org, "user": who.email})  # F37: an over-budget person gets VOICE_OFF, like SIE down
        sie = self.service.sie
        if not sie.ready():
            return VOICE_OFF
        try:
            data = self._download(str(audio.get("id") or ""))
        except Denied as exc:
            return {"too_large": TOO_LONG, "bad_type": TEXT_ONLY}.get(exc.code, CANT)
        out = sie.safe(sie.transcribe, data, "ogg")
        del data  # never stored: only the transcript goes on
        if out is None:
            return VOICE_OFF
        log.info("whatsapp voice: %s transcribed %s ms of audio in %s ms", out["model"], out.get("duration_ms"), out["ms"])
        text = heard(out["text"])
        if not text:
            return UNCLEAR
        if not looks_english(text):  # only a confident English reading may run (F13's translator, as for text)
            from .extras import translate
            t = sie.safe(translate, sie, text, [])
            if not (t and t.get("english")):
                return UNCLEAR
        self.send(phone, clip(f"I heard: “{text}”"))
        return self._answer(phone, text)

    def _download(self, media_id: str) -> bytes:
        """Meta's two steps: the media's metadata (type, size, a URL valid 5 minutes), then the bytes from Meta's host.
        Denied with a message for the person on anything unexpected."""
        require(re.fullmatch(r"\d{1,40}", media_id), 422, "bad_media", CANT)
        auth = {"Authorization": f"Bearer {self.token}"}
        meta = self.http.request("GET", f"{GRAPH}/{media_id}", limit=64 * 1024, headers=auth,
                                 params={"phone_number_id": self.phone_id}).json()
        url = str(meta.get("url") or "")
        mime = str(meta.get("mime_type") or "").lower()
        require(mime.split(";")[0].strip() == "audio/ogg", 415, "bad_type", TEXT_ONLY)  # voice notes are OGG/Opus
        require(int(meta.get("file_size") or 0) <= MAX_AUDIO, 413, "too_large", TOO_LONG)
        host = (httpx.URL(url).host if url.startswith("https://") else "").lower()
        require(host.endswith(MEDIA_HOST), 502, "bad_media_host", CANT)  # the token goes to Meta's media host only
        body = self.http.request("GET", url, limit=MAX_AUDIO, headers=auth).body
        require(body[:4] == b"OggS", 415, "bad_type", TEXT_ONLY)  # what arrived really is an Ogg file
        return body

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
