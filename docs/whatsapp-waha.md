# WhatsApp through WAHA (F47): free, on your own machine

LinkIQ answers WhatsApp messages through [WAHA](https://waha.devlike.pro), a WhatsApp Web gateway that runs in a
container on this machine. You link a phone by scanning a QR code, as with WhatsApp Web. No Meta app, no business
verification, no cost.

**Use a spare number.** WAHA drives WhatsApp Web, which WhatsApp doesn't officially allow for automation. Running it on
your own machine with a few chats is low risk, but WhatsApp can still ban the number. For production, use the official
Cloud API (F33, the `LINKIQ_WA_*` settings, or an Indian provider such as Gupshup or AiSensy on top of it). The LinkIQ side
is the same either way: only the transport changes.

## Set up (about 10 minutes)

1. In `.env`, set two long random strings (for example from `openssl rand -hex 24`):
   ```
   LINKIQ_WAHA_KEY=...
   LINKIQ_WAHA_HMAC=...
   ```
   While testing, `LINKIQ_WAHA_ALLOW=918700739666` (country code, comma-separated) answers only those numbers.
2. Start WAHA (Docker if installed, else Apple `container`), on the GOWS engine (no browser; set
   `LINKIQ_WAHA_ENGINE=WEBJS` for the browser engine). It listens on 127.0.0.1:3100 and keeps its login in `.waha/`:
   ```bash
   make waha
   ```
3. Start the relay, which lets WAHA's container reach LinkIQ's webhook while the app stays on 127.0.0.1 (Apple
   `container` network, 192.168.64.1:8301):
   ```bash
   make waha-bridge
   ```
   With Docker Desktop instead, skip the relay: start WAHA with `make waha LINKIQ_WAHA_BRIDGE=host.docker.internal:8300`
   (Docker Desktop forwards that name to this Mac; checked here only with Apple `container`).
4. Restart LinkIQ (`make dev`) so it picks up the two keys. WAHA now replaces the Meta transport.
5. Open http://127.0.0.1:3100/dashboard (user `linkiq`, password = `LINKIQ_WAHA_KEY`). Start the `default` session and
   scan the QR code with the spare phone: WhatsApp → Linked devices → Link a device.
6. In LinkIQ, open **Use in Claude / Cursor**, create a WhatsApp code, and from your own phone send the spare number:
   `link <code>`.

## What to send

| Message | What happens |
|---|---|
| `menu` | The list below |
| any question (English, Hindi, Hinglish) | Answered from the right source, as you, with your row rules and masking. A chart image follows when the answer has a label and a number |
| `only Porto`, `by year instead`, `top 3` | Follow-ups on the last answer |
| `1`, `2`, … | Picks an option when LinkIQ asks back |
| a voice note | Transcribed by SIE, echoed back ("I heard: …") and answered |
| `sources` | The sources you can ask |
| `map` | How the sources link, with a picture of the source map |
| `policy: <question>` | An answer from the policy documents, with the policies it cites |
| `costs` | Superlinked SIE calls and cost since the app started |
| `summary` | What this chat has asked and found |
| `new`, `end` or `bye` | End the conversation (it also ends after 10 minutes without a message) |
| `yes` / `name=value` | Run a tool LinkIQ wants checked first, after filling in its inputs |
| `unlink` | Disconnect this number |

Approvals (a change sent to an owner), watches (a number crossing a threshold) and budget notices arrive in the same
chat. Groups, channels and status updates are ignored: only direct chats are answered.

## How it is kept safe

- Every webhook is signed by WAHA (HMAC-SHA512 of the body with `LINKIQ_WAHA_HMAC`). LinkIQ checks it before reading
  anything.
- Only `POST /api/waha/webhook` passes the relay. The API key is sent only to WAHA's address.
- A number gets nothing until it is linked with a one-time code made in the app. It then asks read-only, as that person.

## Trying it without a phone

`tests/test_waha.py` covers the channel with WAHA's calls captured. For a live run, start a stand-in that records
`/api/sendText` and `/api/sendImage` on 127.0.0.1:3100, run the app with the two keys and the relay, and post signed
`message` events to the relay. That is how F47 was checked end to end on SIE Cloud.
