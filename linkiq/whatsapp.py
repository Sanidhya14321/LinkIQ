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
MENU = ("LinkIQ on WhatsApp. Ask about your data in plain words (Hindi and Hinglish work too), or a voice note. "
        "Commands:\nsources · map · policy: <question> · costs · summary · new · unlink")
SMALL_TALK = {"wow", "ok", "okay", "k", "thanks", "thank you", "thx", "cool", "nice", "great", "awesome", "lol", "haha",
              "hmm", "hm", "good", "perfect", "👍", "🙏", "shukriya", "dhanyavad", "accha", "theek hai", "sahi"}
SAVE_TOOL = ("This number is read-only, so tools are saved in LinkIQ itself: open the answer there and press Save as tool. "
             "A saved question becomes an MCP tool for Claude and Cursor, for everyone who can see the source.")
SOURCE_ERROR = ("That source returned an error, so I have no answer from it. Try asking another way, name the source "
                "(for example “Stays: average price by city”), or send menu.")
KINDS = {"database": "database", "dataset": "dataset", "system": "API / MCP"}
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


def shorthand(text: str) -> str:
    """Chat shorthand spelled out before anything reads it: "no. of routes" / "nos of" -> "number of routes"."""
    return re.sub(r"\b(?:no\.\s*(?:of\b)?|nos?\.?\s+of\b|num\.?\s+of\b)", "number of", text, flags=re.I)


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
        options += [{"label": c["label"], "workspace": ws, "plan": c["plan"]} if isinstance(c, dict)
                    else {"label": c, "workspace": ws, "question": c} for c in out.get("choices") or []]  # str: a suggested question
        text = out.get("message") or "Could you say more?"
        if not options:  # suggestions were promised but there are none
            text = re.sub(r",?\s*or try one of these:\s*$", ".", text)
        if options:
            text += "\n" + "\n".join(f"{i}. {o['label']}" for i, o in enumerate(options, 1)) + "\nReply with a number."
        return text, options
    if kind == "pending":
        a = out.get("approval") or {}
        args = ", ".join(f"{k}={v}" for k, v in (a.get("arguments") or {}).items())
        return (f"“{a.get('title', 'That tool')}”{f' ({args})' if args else ''} may change data, so I sent it to the "
                "owner for approval. I'll message you here when they decide."), []
    if kind == "confirm":
        tool = out.get("tool") or {}
        if tool.get("read_only") is False:
            return "That would change data, so it needs checking first. Open LinkIQ to review and confirm it.", []
        props = list((tool.get("input_schema") or {}).get("properties") or {})
        args = out.get("arguments") or {}
        shown = ", ".join(f"{k}={args[k]}" if k in args else f"{k}=?" for k in props) or "none"
        return (f"{tool.get('title') or tool.get('name')}: {out.get('message') or 'Check the inputs.'}\nInputs: {shown}\n"
                "Reply yes to run it, or send inputs as name=value (for example city=Lisbon)."), [{"confirm": out}]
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
        # shortcut: pending numbered options, the open conversation and the picture to send live in memory (lost on
        # restart: the person asks again or starts a new conversation); fine for one process
        self.pending: dict[str, dict] = {}
        self.pictures: dict[str, tuple] = {}  # F47: ("chart", answer) or ("map", graph); only channels that send images draw it

    IDLE = 10 * 60  # F47: a chat's conversation ends after 10 minutes without a message, or on "new" / "end" / "bye"

    def _on(self) -> None:
        require(self.enabled, 404, "not_found", "Not found.")

    def _conv(self, key: str) -> str | None:
        row = self.store.one(f"SELECT conversation, updated FROM {self.TABLE}_convs WHERE chat=?", (key,))
        return row["conversation"] if row and time.time() - row["updated"] < self.IDLE else None

    def _keep(self, key: str, conversation: str | None) -> None:
        with self.store.tx() as db:
            if conversation:
                db.execute(f"INSERT INTO {self.TABLE}_convs VALUES (?,?,?) ON CONFLICT(chat) DO UPDATE SET "
                           "conversation=excluded.conversation, updated=excluded.updated", (key, conversation, time.time()))
            else:
                db.execute(f"DELETE FROM {self.TABLE}_convs WHERE chat=?", (key,))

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
        text = shorthand(text)
        if conv := self._conv(key):
            self._keep(key, conv)  # any message counts as activity for the 10-minute limit
        if (reply := self._command(who, key, text)) is not None:
            return reply
        pending = self.pending.pop(key, None)
        if pending and "confirm" in pending["options"][0]:  # a tool's inputs, checked here before it runs
            c = pending["options"][0]["confirm"]
            pairs = dict(re.findall(r"(\w+)\s*=\s*([^,;\n]+)", text))
            if pairs:
                c = c | {"arguments": (c.get("arguments") or {}) | {k: v.strip() for k, v in pairs.items()}}
                reply, options = render(c)
                self.pending[key] = pending | {"options": options}
                return reply
            if text.lower().rstrip("!. ") in ("yes", "y", "ok", "run", "run it", "haan", "ha"):
                schema = c["tool"].get("input_schema") or {}
                missing = [k for k in schema.get("required") or [] if k not in (c.get("arguments") or {})]
                if missing:
                    self.pending[key] = pending
                    return f"I still need {', '.join(missing)}. Send it as {missing[0]}=…, or ask something else."
                out = self.service.call_tool(who, c["workspace"], c["tool"]["name"], c.get("arguments") or {},
                                             pending["question"], self._conv(key))
                self._keep(key, out.get("conversation") or self._conv(key))
                self.pictures[key] = ("chart", out)
                return render(out)[0]
            pending = None  # anything else is a new question
        if pending and text.isdigit() and 1 <= int(text) <= len(pending["options"]):
            o = pending["options"][int(text) - 1]
            if "plan" in o:
                out = self.service.ask(who, o["workspace"], pending["question"], pending.get("conversation"), choice=o["plan"])
            elif "question" in o:
                out = self.service.ask_all(who, o["question"], self._conv(key), workspace=o["workspace"])
            else:
                out = self.service.ask_all(who, pending["question"], self._conv(key), workspace=o["workspace"])
        else:
            out = self.service.ask_all(who, text, self._conv(key))
        self._keep(key, out.get("conversation") or self._conv(key))
        self.pictures[key] = ("chart", out)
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


    # --- F47: the app's features as chat commands ----------------------------------------------------------------
    def _command(self, who, key: str, text: str) -> str | None:
        """Exact words only (like the app's F32 commands): anything else is a question for the planner."""
        t = text.strip().lower().rstrip("?!. ")
        words = set(re.findall(r"[a-z]+", t))
        if len(words) <= 8 and words & {"map", "graph", "connections"} and words & {"source", "sources", "all", "my", "the", "show", "give"}:
            t = "map"
        elif len(words) <= 8 and words & {"sources", "databases"} and words & {"what", "which", "list", "show", "my", "all"}:
            t = "sources"
        elif len(words) <= 6 and words & {"cost", "costs", "spend", "spent", "credits"} and not words & {"average", "price", "by"}:
            t = "costs"
        elif len(words) <= 6 and words & {"summary", "summarize", "summarise", "recap"}:
            t = "summary"
        if t in SMALL_TALK:
            return "👍 Ask me another question about your data, or send menu."
        if words & {"tool", "mcp"} and words & {"make", "save", "create", "turn", "add"}:
            return SAVE_TOOL
        if t in ("help", "menu", "hi", "hello", "hey", "namaste", "start", "commands", "what can you do"):
            return MENU
        if t in ("new", "new chat", "reset", "end", "end chat", "bye", "stop", "done"):
            self._keep(key, None)
            return "Conversation ended. Your next question starts a new one."
        if t in ("sources", "my sources", "list sources", "what sources do i have"):
            nodes = self.service.knowledge.graph(who)["nodes"]
            return f"{len(nodes)} sources you can ask:\n" + "\n".join(f"• {n['label']} ({KINDS.get(n['kind'], n['kind'])})"
                                                                     for n in nodes)
        if t in ("map", "source map", "show the source map", "show map"):
            g = self.service.knowledge.graph(who)
            self.pictures[key] = ("map", g)
            pairs = list(dict.fromkeys(f"• {x['a']['label']} ↔ {x['b']['label']}" for x in g["links"]))
            return f"Source map: {len(g['nodes'])} sources, {len(g['links'])} links." + "".join("\n" + p for p in pairs[:10])
        if m := re.fullmatch(r"(?:policy|policies)\s*:\s*(.+)", text.strip(), re.I | re.S):
            p = self.service.policies.ask(who, m.group(1).strip())
            answer, cites = p.get("answer") or p.get("message") or "No policy answers that.", p.get("citations") or []
            used = sorted({int(n) for n in re.findall(r"\[(\d+)\]", answer) if 0 < int(n) <= len(cites)})
            return answer + "".join(f"\n[{n}] {cites[n - 1]['title']}" for n in used)  # only the passages it cites
        if t in ("costs", "cost", "show costs"):
            c = self.service.sie.costs()
            top = sorted((c.get("by_feature") or {}).items(), key=lambda kv: -kv[1]["usd"])[:5]
            return (f"Superlinked SIE: {c['calls']} model calls, ${c['usd']:.4f} in all since the app started."
                    + "".join(f"\n• {f}: {v['calls']} calls, ${v['usd']:.4f}" for f, v in top))
        if t in ("summary", "summarize", "summarise", "recap", "summarize this conversation"):
            if not self._conv(key):
                return "Nothing to summarize yet: ask a question first."
            s = self.service.summary(who, self._conv(key))
            return f"{s['questions']} questions so far:\n" + "\n".join(f"• {p['question']}: {p['found']}" for p in s["points"])
        return None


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
            reply = SOURCE_ERROR if exc.code == "system_error" else exc.message
        except Exception:  # noqa: BLE001 - the person still gets an answer; details stay in the log
            log.exception("whatsapp message failed")
            reply = "Something went wrong on our side. Try again, or ask in LinkIQ."
        if reply:  # "" means no reply at all (a sticker or a reaction)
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


class Waha(WhatsApp):
    """F47: the same WhatsApp channel through WAHA, a self-hosted WhatsApp Web gateway (Docker, on this machine) linked to
    a phone by a QR code: free, no Meta app. Unofficial (WhatsApp may ban the number): for demos on a spare number.

        LINKIQ_WAHA_KEY     WAHA's API key (WAHA_API_KEY in its container); sent only to LINKIQ_WAHA_URL
        LINKIQ_WAHA_HMAC    the webhook HMAC key (WHATSAPP_HOOK_HMAC_KEY): every webhook POST is checked with it
        LINKIQ_WAHA_ALLOW   optional: only these numbers (comma-separated, with country code) are answered
        LINKIQ_WAHA_URL     default http://127.0.0.1:3100;  LINKIQ_WAHA_SESSION  default "default"

    Linking, questions, follow-ups, commands, voice notes and approvals are F33's; WAHA adds pictures (answer charts and
    the source map). Only direct chats are answered: groups, channels, status and the phone's own messages are ignored."""

    def __init__(self, store, auth, service, env=None):
        env = os.environ if env is None else env
        self.url = env.get("LINKIQ_WAHA_URL", "http://127.0.0.1:3100").rstrip("/")
        self.key, self.secret = env.get("LINKIQ_WAHA_KEY", ""), env.get("LINKIQ_WAHA_HMAC", "")
        self.session = env.get("LINKIQ_WAHA_SESSION", "default")
        # LINKIQ_WAHA_ALLOW: comma-separated numbers with country code (918700739666); empty answers every number
        self.allow = {re.sub(r"\D", "", n) for n in env.get("LINKIQ_WAHA_ALLOW", "").split(",") if re.sub(r"\D", "", n)}
        self.numbers: dict[str, str] = {}  # shortcut: @lid -> number cached for the process
        Channel.__init__(self, store, auth, service)

    @staticmethod
    def configured(env=None) -> bool:
        env = os.environ if env is None else env
        return bool(env.get("LINKIQ_WAHA_KEY") and env.get("LINKIQ_WAHA_HMAC"))

    @property
    def enabled(self) -> bool:
        return bool(self.key and self.secret)

    def verify(self, mode: str, token: str, challenge: str) -> str:
        raise Denied(404, "not_found", "Not found.")  # Meta's handshake; WAHA has none

    def signed(self, raw: bytes, header: str) -> bool:
        want = hmac.new(self.secret.encode(), raw, hashlib.sha512).hexdigest()
        return hmac.compare_digest(want.encode(), (header or "").strip().lower().encode())

    def receive(self, raw: bytes, signature: str, background: bool = True) -> dict:
        self._on()
        require(self.signed(raw, signature), 403, "bad_signature", "Signature check failed.")
        try:
            event = json.loads(raw)
        except ValueError:
            raise Denied(400, "bad_payload", "Not JSON.") from None
        p = event.get("payload") or {}
        chat = str(p.get("from") or "")
        if (event.get("event") != "message" or p.get("fromMe") or not chat.endswith(("@c.us", "@lid"))
                or not p.get("id") or not self.allowed(chat) or not self._first_time(str(p["id"]))):
            return {"ok": True}  # not allowed: no reply at all
        if background:
            threading.Thread(target=self.handle, args=(chat, p), daemon=True).start()
        else:
            self.handle(chat, p)
        return {"ok": True}

    def allowed(self, chat: str) -> bool:
        if not self.allow:
            return True
        if chat.endswith("@lid") and chat not in self.numbers:
            try:
                r = httpx.get(f"{self.url}/api/{self.session}/lids/{chat}", headers={"X-Api-Key": self.key}, timeout=10)
                self.numbers[chat] = str((r.json() if r.status_code == 200 else {}).get("pn") or "")
            except (httpx.HTTPError, ValueError):
                return False  # unknown sender while WAHA can't say who it is: not answered, not cached
        return re.sub(r"\D", "", self.numbers.get(chat, chat).split("@")[0]) in self.allow

    def handle(self, chat: str, p: dict) -> None:
        super().handle(chat, p)
        what = self.pictures.pop(chat, None)
        try:
            from . import pictures
            img = (pictures.chart(what[1]) if what[0] == "chart" else pictures.source_map(what[1])) if what else None
        except Exception:  # noqa: BLE001 - a picture is extra: the text answer has gone already
            log.exception("waha picture failed")
            img = None
        if img:
            out = what[1]
            label = out.get("workspace_label") or (out.get("routed") or {}).get("label") or "LinkIQ"
            self.send_image(chat, img, "Source map" if what[0] == "map" else f"{label}: {out.get('question') or 'chart'}"[:200])

    def _reply(self, chat: str, p: dict) -> str:
        if not p.get("hasMedia") and not (p.get("body") or "").strip():
            return ""  # a reaction or an empty event: no reply
        if p.get("hasMedia"):
            media = p.get("media") or {}
            if str(media.get("mimetype") or "").startswith("image/webp"):
                return ""  # a sticker: no reply
            if str(media.get("mimetype") or "").startswith("audio/ogg") and media.get("url"):
                return self._voice(chat, {"id": media["url"]})
            return TEXT_ONLY
        return self._answer(chat, (p.get("body") or "").strip())

    def _download(self, url: str) -> bytes:
        """A voice note from WAHA's own file store: the API key goes to WAHA's address only."""
        same = httpx.URL(url).copy_with(path="/", query=None) == httpx.URL(self.url).copy_with(path="/", query=None)
        require(same, 502, "bad_media_host", CANT)
        r = httpx.get(url, headers={"X-Api-Key": self.key}, timeout=30)
        require(r.status_code == 200 and len(r.content) <= MAX_AUDIO, 413, "too_large", TOO_LONG)
        require(r.content[:4] == b"OggS", 415, "bad_type", TEXT_ONLY)
        return r.content

    def _post(self, path: str, body: dict) -> None:
        try:
            r = httpx.post(f"{self.url}{path}", timeout=30, headers={"X-Api-Key": self.key},
                           json={"session": self.session, **body})
            if r.status_code >= 400:
                log.warning("waha %s failed status=%s", path, r.status_code)
        except httpx.HTTPError as exc:
            log.warning("waha %s failed: %s", path, type(exc).__name__)

    def send(self, chat: str, text: str) -> None:
        self._post("/api/sendText", {"chatId": chat, "text": text})

    def send_image(self, chat: str, jpeg: bytes, caption: str = "") -> None:
        import base64
        self._post("/api/sendImage", {"chatId": chat, "caption": caption, "file": {
            "mimetype": "image/jpeg", "filename": "linkiq.jpg", "data": base64.b64encode(jpeg).decode()}})
