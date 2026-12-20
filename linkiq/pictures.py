"""F47: pictures for chat channels, drawn with Pillow (no browser): a bar chart of an answer and the source map.
Both return JPEG bytes (WhatsApp shows JPEG best) or None when there is nothing worth drawing."""
from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw, ImageFont

INK, FAINT, BG, ACCENT = (32, 36, 33), (120, 126, 120), (250, 249, 245), (45, 106, 79)
KIND = {"database": (45, 106, 79), "dataset": (176, 122, 30), "system": (52, 101, 164)}
MAX_BARS = 15


def _font(size: int):
    return ImageFont.load_default(size=size)


def _jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _number(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def chart(out: dict) -> bytes | None:
    """Horizontal bars for an answer of 2 to 15 rows with a text column and a number column; else None."""
    cols, rows = out.get("columns") or [], out.get("rows") or []
    if out.get("kind") != "answer" or not 2 <= len(rows) <= MAX_BARS:
        return None
    nums = [c for c in cols if all(_number(r.get(c)) is not None for r in rows)]
    labels = [c for c in cols if c not in nums]
    if not (nums and labels):
        return None
    lab, num = labels[0], nums[0]
    values = [_number(r[num]) for r in rows]
    top = max(max(values), 0) or 1
    w, bar, pad = 1000, 40, 24
    h = 110 + len(rows) * (bar + 12)
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    title = f"{out.get('workspace_label') or (out.get('routed') or {}).get('label') or 'LinkIQ'}: {num.replace("_", " ")} by {lab.replace("_", " ")}"
    d.text((pad, 24), title[:70], fill=INK, font=_font(30))
    left, right = 300, w - 150
    for i, (r, v) in enumerate(zip(rows, values)):
        y = 90 + i * (bar + 12)
        d.text((pad, y + 8), str(r.get(lab, ""))[:24], fill=INK, font=_font(22))
        d.rectangle((left, y, left + max(2, int((right - left) * max(v, 0) / top)), y + bar), fill=ACCENT)
        d.text((left + int((right - left) * max(v, 0) / top) + 10, y + 8), f"{v:,.2f}".rstrip("0").rstrip("."),
               fill=FAINT, font=_font(22))
    return _jpeg(img)


def source_map(graph: dict) -> bytes | None:
    """Sources on a ring, coloured by kind, with a line for each link between two of them."""
    nodes = graph.get("nodes") or []
    if not nodes:
        return None
    size, r = 1100, 380
    img = Image.new("RGB", (size, size + 60), BG)
    d = ImageDraw.Draw(img)
    cx = cy = size // 2 + 30
    at = {n["id"]: (cx + r * math.cos(2 * math.pi * i / len(nodes) - math.pi / 2),
                    cy + r * math.sin(2 * math.pi * i / len(nodes) - math.pi / 2)) for i, n in enumerate(nodes)}
    for link in graph.get("links") or []:
        a, b = at.get(link["a"]["workspace"]), at.get(link["b"]["workspace"])
        if a and b:
            d.line((a, b), fill=(190, 194, 186), width=3)
    for n in nodes:
        x, y = at[n["id"]]
        d.ellipse((x - 16, y - 16, x + 16, y + 16), fill=KIND.get(n["kind"], FAINT))
        d.text((x, y + 26), n["label"], fill=INK, font=_font(22), anchor="ma")
    d.text((30, 24), f"Source map: {len(nodes)} sources, {len(graph.get('links') or [])} links", fill=INK, font=_font(30))
    for i, (k, c) in enumerate(KIND.items()):
        d.ellipse((30 + i * 200, size + 14, 50 + i * 200, size + 34), fill=c)
        d.text((60 + i * 200, size + 12), {"system": "API / MCP"}.get(k, k.title()), fill=FAINT, font=_font(22))
    return _jpeg(img)
