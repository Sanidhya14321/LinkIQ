"""F39: ask LinkIQ from Slack (Events API + chat.postMessage, a bot in DMs and @mentions).

    LINKIQ_SLACK_SIGNING_SECRET  the Slack app's signing secret: checks X-Slack-Signature on every event
    LINKIQ_SLACK_BOT_TOKEN       the bot token (xoxb-…) replies are posted with; never logged

Both set -> on; otherwise the endpoints 404. Everything after the transport is F33's `Channel`: a Slack user is answered
only once bound to a person by a one-time code (sent in a DM), through `Service.ask_all` as that person, read-only.
Replies go in a thread, as plain text with Slack's control characters escaped, so data can't ping or inject links.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time

import httpx

from .auth import Denied, require
from .whatsapp import Channel, clip

log = logging.getLogger("linkiq.slack")
POST = "https://slack.com/api/chat.postMessage"
MAX_CHARS = 4000  # chat.postMessage: keep `text` within 4,000 characters
SKEW = 5 * 60  # Slack: refuse requests whose timestamp is more than five minutes off (replays)
HELP = ("To ask LinkIQ from Slack, link your Slack account first: in LinkIQ open Use in Claude / Cursor, create a "
        "Slack code and send it to me in a direct message as: link <code>")


def escape(text: str) -> str:
    """Slack's three control characters, so `<!channel>` or `<http://x|y>` in data shows as text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def slack_text(reply: str) -> str:
    """Escaped, then cut under the limit without leaving half an entity."""
    out = escape(reply)
    return out if len(out) <= MAX_CHARS else re.sub(r"&[a-z]*(?=\n… \(cut short)", "", clip(out, MAX_CHARS))


class Slack(Channel):
    NAME, LABEL, FEATURE, TABLE, COL, NOUN = "slack", "Slack", "Slack (F39)", "slack", "user", "Slack account"
    HELP = HELP

    def __init__(self, store, auth, service, env=None):
        env = os.environ if env is None else env
        self.secret, self.token = env.get("LINKIQ_SLACK_SIGNING_SECRET", ""), env.get("LINKIQ_SLACK_BOT_TOKEN", "")
        super().__init__(store, auth, service)

    @property
    def enabled(self) -> bool:
        return bool(self.secret and self.token)

    def signed(self, raw: bytes, timestamp: str, signature: str, now: float | None = None) -> bool:
        try:
            fresh = abs((now or time.time()) - int(timestamp)) <= SKEW
        except (TypeError, ValueError):
            return False
        want = "v0=" + hmac.new(self.secret.encode(), b"v0:" + timestamp.encode() + b":" + raw, hashlib.sha256).hexdigest()
        return fresh and hmac.compare_digest(want.encode(), (signature or "").encode())

    def receive(self, raw: bytes, timestamp: str, signature: str, background: bool = True) -> dict:
        """The Events API POST: signature first; the URL check answered; each new event handled in a background thread
        (Slack wants a 2xx within 3 s and retries otherwise; retries carry the same event_id, answered once)."""
        self._on()
        require(self.signed(raw, timestamp, signature), 403, "bad_signature", "Signature check failed.")
        try:
            payload = json.loads(raw)
        except ValueError:
            raise Denied(400, "bad_payload", "Not JSON.") from None
        if payload.get("type") == "url_verification":
            return {"challenge": str(payload.get("challenge", ""))}
        ev = payload.get("event") or {}
        im = ev.get("type") == "message" and ev.get("channel_type") == "im"
        if payload.get("type") != "event_callback" or not (im or ev.get("type") == "app_mention"):
            return {"ok": True}
        if ev.get("bot_id") or ev.get("subtype") or not (ev.get("user") and ev.get("channel") and ev.get("ts")):
            return {"ok": True}  # our own replies, other bots, edits and joins: never answered (no loops)
        if not self._first_time(payload.get("event_id") or ev["ts"]):
            return {"ok": True}
        key = f"{payload.get('team_id') or ev.get('team') or ''}:{ev['user']}"
        if background:
            threading.Thread(target=self.handle, args=(key, ev, im), daemon=True).start()
        else:
            self.handle(key, ev, im)
        return {"ok": True}

    def handle(self, key: str, ev: dict, im: bool) -> None:
        text = unescape(re.sub(r"<@[A-Z0-9]+>", " ", ev.get("text") or "")).strip()  # drop the @mention of the bot
        try:
            reply = self._answer(key, text, can_link=im)  # a code typed in a channel would be seen by everyone there
        except Denied as exc:
            reply = exc.message
        except Exception:  # noqa: BLE001 - the person still gets an answer; details stay in the log
            log.exception("slack event failed")
            reply = "Something went wrong on our side. Try again, or ask in LinkIQ."
        self.send(ev["channel"], slack_text(reply), ev.get("thread_ts") or ev["ts"])

    def tell(self, user_id: str, text: str) -> None:
        """F35: tell a person in a DM on every Slack account linked to them (an approval decided)."""
        if not self.enabled:
            return
        for r in self.store.all("SELECT user FROM slack_links WHERE user_id=?", (user_id,)):
            threading.Thread(target=self.send, args=(r["user"].split(":")[-1], slack_text(text)), daemon=True).start()

    def send(self, channel: str, text: str, thread_ts: str | None = None) -> None:
        body = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        try:
            r = httpx.post(POST, timeout=15, headers={"Authorization": f"Bearer {self.token}"}, json=body)
            if r.status_code >= 400 or not r.json().get("ok"):
                log.warning("slack send failed status=%s error=%s", r.status_code, r.json().get("error"))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("slack send failed: %s", type(exc).__name__)
