from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
API_URL = "https://voyage.hackclub.com/api/v1/shop_items"
USER_AGENT = "voyage-shop-tracker/1.1 (+https://hackclub.com)"

REGION_NAMES = {
    "usa": "USA",
    "canada": "Canada",
    "south_asia": "South Asia",
    "asia": "Asia",
    "europe": "Europe",
    "uk": "UK",
    "oceania": "Oceania",
    "africa": "Africa",
    "south_america": "South America",
}

REGION_FLAGS = {
    "usa": "🇺🇸",
    "canada": "🇨🇦",
    "south_asia": "🇮🇳",
    "asia": "🌏",
    "europe": "🇪🇺",
    "uk": "🇬🇧",
    "oceania": "🇦🇺",
    "africa": "🌍",
    "south_america": "🌎",
}

MAX_ITEM_MESSAGES = 15

MAX_CHANGE_SECTIONS = 45

SALE_PERCENT_KEYS = ("percent_off", "discount_percent", "percentage_off", "percent", "discount")
SALE_PRICE_KEYS = ("coins", "sale_coins", "sale_price", "price")
SALE_START_KEYS = ("starts_at", "start_at", "starts", "start", "from")
SALE_END_KEYS = ("ends_at", "end_at", "ends", "end", "until", "expires_at")


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on")


def env_number(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        sys.exit(f"{name} must be a number, not {value!r}")


def parse_ping(value: str) -> str:
    value = value.strip()
    low = value.lower().lstrip("@")
    if low in ("", "none", "off", "false", "0", "no"):
        return ""
    if low in ("channel", "here", "everyone"):
        return f"<!{low}>"
    if value[:1] in ("U", "W") and value.isalnum():
        return f"<@{value}>"
    if value[:1] == "S" and value.isalnum():
        return f"<!subteam^{value}>"
    if value.startswith("<") and value.endswith(">"):
        return value  # already in Slack's syntax
    sys.exit(f"PING must be channel, here, everyone, none, a user ID (U…) or a group ID (S…), not {value!r}")



def config() -> dict:
    load_env(HERE / ".env")
    cfg = {
        "api_key": os.environ.get("VOYAGE_API_KEY", "").strip(),
        "webhook": os.environ.get("SLACK_WEBHOOK_URL", "").strip(),
        "region": os.environ.get("REGION", "south_asia").strip(),
        "state_dir": Path(os.environ.get("STATE_DIR", HERE / "state")),
        "alert_changes": env_flag("ALERT_CHANGES", True),
        "ping": parse_ping(os.environ.get("PING", "channel")),
        "admin_ping": parse_ping(os.environ.get("ADMIN_PING", "none")),
        "alert_after_failures": int(env_number("ALERT_AFTER_FAILURES", 3)),
        "sale_reminder_hours": env_number("SALE_REMINDER_HOURS", 24),
    }
    if cfg["region"] not in REGION_NAMES:
        sys.exit(f"REGION must be one of: {', '.join(REGION_NAMES)}")
    return cfg


def fetch_items(api_key: str) -> list[dict]:
    if not api_key:
        sys.exit("VOYAGE_API_KEY is not set (put it in .env)")
    req = urllib.request.Request(
        API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        hint = " (check VOYAGE_API_KEY)" if e.code in (401, 403) else ""
        raise RuntimeError(f"Voyage API returned HTTP {e.code}{hint}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"Could not reach Voyage API: {e}") from None
    except json.JSONDecodeError:
        raise RuntimeError("Voyage API did not return JSON") from None

    items = data.get("shop_items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("Unexpected API response: no 'shop_items' list")
    return [i for i in items if isinstance(i, dict) and "id" in i]


def post_slack(webhook: str, payload: dict) -> None:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(int(e.headers.get("Retry-After", "2")) + 1)
                continue
            detail = e.read().decode(errors="replace")[:200]
            raise RuntimeError(f"Slack returned HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 2:
                time.sleep(2)
                continue
            raise RuntimeError(f"Could not reach Slack: {e}") from None

def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def slack_date(value) -> str | None:
    dt = parse_time(value)
    if dt is None:
        return None
    fallback = dt.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    return f"<!date^{int(dt.timestamp())}^{{date_short_pretty}} at {{time}}|{fallback}>"

def load_state(state_dir: Path) -> dict | None:
    path = state_dir / "snapshot.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def save_state(state_dir: Path, items: dict[str, dict], seen: set[str]) -> None:
    write_json(state_dir / "snapshot.json", {
        "updated_at": utc_now_iso(),
        "items": items,
        "seen_ids": sorted(seen, key=lambda s: int(s) if s.isdigit() else s),
    })


def update_price_history(state_dir: Path, items: dict[str, dict], previous: dict | None = None,
                         dry_run: bool = False) -> dict:
    path = state_dir / "price_history.json"
    history = read_json(path, {})
    if previous and not history:
        record_prices(history, previous.get("items", {}), previous.get("updated_at") or utc_now_iso())
    record_prices(history, items, utc_now_iso())
    if not dry_run:
        write_json(path, history)
    return history


def record_prices(history: dict, items: dict[str, dict], observed_at: str) -> None:
    for key, item in items.items():
        for entry in item.get("regions") or []:
            region = entry.get("region")
            coins = region_price(item, region) if region else None
            if coins is None:
                continue
            points = history.setdefault(key, {}).setdefault(region, [])
            if not points or points[-1]["coins"] != coins:
                points.append({"at": observed_at, "coins": coins})


def price_history_text(points: list[dict], limit: int = 5) -> str:
    return "\n".join(
        f"• {slack_date(point['at']) or esc(point['at'])} — *{point['coins']} coins*"
        for point in points[-limit:]
    )


def show_price_history(cfg: dict, item_id: str) -> int:
    history = read_json(cfg["state_dir"] / "price_history.json", {})
    regions = history.get(item_id)
    if not regions:
        print(f"No price history recorded for item {item_id}.")
        return 1
    for region, points in sorted(regions.items()):
        print(region_label(region))
        for point in points:
            print(f"  {point['at']}  {point['coins']} coins")
    return 0


def esc(text) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def region_label(region: str) -> str:
    name = REGION_NAMES.get(region, region)
    flag = REGION_FLAGS.get(region)
    return f"{flag} {name}" if flag else name


def item_url(item: dict) -> str:
    return item.get("url") or f"https://voyage.hackclub.com/shop/items/{item['id']}"


def item_link(item: dict) -> str:
    return f"*<{item_url(item)}|{esc(item.get('name', 'Item ' + str(item['id'])))}>*"


def region_entry(item: dict, region: str) -> dict | None:
    return next((r for r in item.get("regions") or [] if r.get("region") == region), None)


def region_price(item: dict, region: str) -> int | None:
    r = region_entry(item, region)
    if not r or not r.get("available") or r.get("coins") is None:
        return None
    return r["coins"]


def price_text(item: dict, region: str) -> str:
    coins = region_price(item, region)
    if coins is None:
        return f"Not available in {region_label(region)}"
    text = f"*{coins} coins* in {region_label(region)}"
    if item.get("gem_cost"):
        gems = item["gem_cost"]
        text += f" + {gems} gem{'s' if gems != 1 else ''}"
    return text

def sale_text(sale) -> str:
    if not isinstance(sale, dict):
        return esc(sale)
    parts: list[str] = []
    used: set[str] = set()

    def first(keys):
        for k in keys:
            if sale.get(k) not in (None, ""):
                used.add(k)
                return sale[k]
        return None

    percent = first(SALE_PERCENT_KEYS)
    if isinstance(percent, (int, float)):
        # Some APIs send 0.2 for 20%.
        pct = percent * 100 if 0 < percent < 1 else percent
        parts.append(f"*{pct:g}% off*")
    elif percent is not None:
        parts.append(f"*{esc(percent)} off*")

    price = first(SALE_PRICE_KEYS)
    if price is not None:
        parts.append(f"*{esc(price)} coins*" if isinstance(price, (int, float)) else esc(price))

    start = first(SALE_START_KEYS)
    if start is not None:
        parts.append(f"starts {slack_date(start) or esc(start)}")
    end = first(SALE_END_KEYS)
    if end is not None:
        parts.append(f"ends {slack_date(end) or esc(end)}")

    for k, v in sale.items():
        if k in used or v in (None, "", [], {}):
            continue
        label = k.replace("_", " ")
        shown = slack_date(v) or (esc(json.dumps(v)) if isinstance(v, (dict, list)) else esc(v))
        parts.append(f"{esc(label)}: {shown}")

    return " · ".join(parts) or "on sale"


def other_regions_text(item: dict, region: str) -> str:
    parts = []
    for r in item.get("regions") or []:
        if r.get("region") == region:
            continue
        coins = region_price(item, r.get("region"))
        parts.append(f"{region_label(r.get('region'))} {coins if coins is not None else '—'}")
    return " · ".join(parts)


def options_text(item: dict) -> str:
    lines = []
    for opt in item.get("options") or []:
        values = [
            esc(v.get("label", "?")) + ("" if v.get("available", True) else " (sold out)")
            for v in opt.get("values") or []
        ]
        if values:
            lines.append(f"*{esc(opt.get('name', 'Options'))}:* {', '.join(values)}")
    return "\n".join(lines)


def item_message(item: dict, region: str, returning: bool = False, with_image: bool = True) -> dict:
    name = item.get("name", f"Item {item['id']}")
    url = item_url(item)
    heading = "Back in the Voyage shop" if returning else "New in the Voyage shop"

    tags = [item.get("kind", "").capitalize()] if item.get("kind") else []
    if item.get("featured"):
        tags.append("⭐ Featured")
    if item.get("sale"):
        tags.append("🏷️ On sale")
    if not item.get("in_stock", True):
        tags.append("Out of stock")

    main = f"{item_link(item)}\n{price_text(item, region)}"
    if tags:
        main += "\n" + " · ".join(esc(t) for t in tags)
    if item.get("description"):
        main += "\n\n" + esc(truncate(item["description"], 600))

    section: dict = {"type": "section", "text": {"type": "mrkdwn", "text": truncate(main, 2900)}}
    image = item.get("image_url") or ""
    if with_image and image.startswith("https://") and not image.lower().endswith(".webp"):
        section["accessory"] = {"type": "image", "image_url": image, "alt_text": truncate(name, 1900)}

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🛍️ {heading}", "emoji": True}},
        section,
    ]
    opts = options_text(item)
    if opts:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": truncate(opts, 2900)}})
    if item.get("sale"):
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": truncate(f"🏷️ Sale: {sale_text(item['sale'])}", 2900)}]})
    others = other_regions_text(item, region)
    if others:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": truncate(f"Other regions (coins): {others}", 2900)}]})
    blocks.append({"type": "actions", "elements": [
        {"type": "button", "text": {"type": "plain_text", "text": "View in shop"}, "url": url}]})

    fallback = f"{heading}: {name} — {price_text(item, region).replace('*', '')}"
    return {"text": fallback, "blocks": blocks, "unfurl_links": False}


def summary_message(items: list[dict], region: str) -> dict:
    lines = [f"• {item_link(i)} — {price_text(i, region)}" for i in items]
    text = f"…and {len(items)} more new item{'s' if len(items) != 1 else ''}:\n" + "\n".join(lines)
    return {"text": truncate(text, 3900), "unfurl_links": False}


def with_ping(message: dict, ping: str) -> dict:
    if not ping:
        return message
    message = dict(message)
    message["text"] = f"{ping} {message.get('text', '')}"
    if "blocks" in message:
        blocks = list(message["blocks"])
        if len(blocks) + 1 > 50:  # Slack's per-message block limit
            blocks = [b for b in blocks if b["type"] != "divider"]
        message["blocks"] = [{"type": "section", "text": {"type": "mrkdwn", "text": ping}}] + blocks
    return message

def send_item(webhook: str, item: dict, region: str, returning: bool, ping: str = "") -> None:
    try:
        post_slack(webhook, with_ping(item_message(item, region, returning), ping))
    except RuntimeError as e:
        if "invalid_blocks" in str(e) or "HTTP 400" in str(e):
            post_slack(webhook, with_ping(item_message(item, region, returning, with_image=False), ping))
        else:
            raise


def ordered_regions(old: dict, new: dict, home: str) -> list[str]:
    seen: list[str] = []
    for item in (new, old):
        for r in item.get("regions") or []:
            if r.get("region") and r["region"] not in seen:
                seen.append(r["region"])
    return sorted(seen, key=lambda r: r != home)


def word_diff(old: str, new: str, context: int = 4) -> str:
    def clean(words: list[str]) -> str:
        return esc(" ".join(words).replace("*", "").replace("~", ""))

    a, b = old.split(), new.split()
    parts: list[str] = []
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag == "equal":
            words = a[i1:i2]
            first, last = n == 0, n == len(ops) - 1
            if first and len(words) > context:
                parts.append("… " + clean(words[-context:]))
            elif last and len(words) > context:
                parts.append(clean(words[:context]) + " …")
            elif not first and not last and len(words) > context * 2:
                parts.append(clean(words[:context]) + " … " + clean(words[-context:]))
            else:
                parts.append(clean(words))
            continue
        if tag in ("replace", "delete") and a[i1:i2]:
            parts.append(f"~{clean(a[i1:i2])}~")
        if tag in ("replace", "insert") and b[j1:j2]:
            parts.append(f"*{clean(b[j1:j2])}*")
    return " ".join(p for p in parts if p)


def option_changes(old: dict, new: dict) -> list[str]:
    def values(item: dict) -> dict[str, dict[str, bool]]:
        return {
            str(o.get("name", "Options")): {
                str(v.get("label", "?")): bool(v.get("available", True)) for v in o.get("values") or []
            }
            for o in item.get("options") or []
        }

    before, after = values(old), values(new)
    lines = []
    for name in list(after) + [n for n in before if n not in after]:
        if name not in before:
            lines.append(f"🎨 New option *{esc(name)}*: {', '.join(esc(v) for v in after[name])}")
            continue
        if name not in after:
            lines.append(f"🎨 Option *{esc(name)}* removed")
            continue
        notes = []
        for label, ok in after[name].items():
            if label not in before[name]:
                notes.append(f"added {esc(label)}")
            elif before[name][label] and not ok:
                notes.append(f"{esc(label)} sold out")
            elif not before[name][label] and ok:
                notes.append(f"{esc(label)} back")
        notes += [f"removed {esc(label)}" for label in before[name] if label not in after[name]]
        if notes:
            lines.append(f"🎨 {esc(name)}: {' · '.join(notes)}")
    return lines


def item_changes(old: dict, new: dict, home: str) -> list[str]:
    lines: list[str] = []

    if old.get("name") != new.get("name"):
        lines.append(f"✏️ Renamed from _{esc(old.get('name'))}_")

    if bool(old.get("available", True)) != bool(new.get("available", True)):
        lines.append("✅ Available again" if new.get("available", True) else "🚫 No longer available")
    if bool(old.get("in_stock", True)) != bool(new.get("in_stock", True)):
        lines.append("📦 Back in stock" if new.get("in_stock", True) else "📦 Sold out")

    up, down, opened, closed = [], [], [], []
    for region in ordered_regions(old, new, home):
        before, after = region_price(old, region), region_price(new, region)
        if before == after:
            continue
        if before is None:
            opened.append(f"{region_label(region)} ({after} coins)")
        elif after is None:
            closed.append(region_label(region))
        else:
            diff = after - before
            percent = f", {abs(diff) / before * 100:.1f}%" if before > 0 else ""
            entry = f"{region_label(region)} {before} → *{after}* ({'+' if diff > 0 else '−'}{abs(diff)}{percent})"
            (up if diff > 0 else down).append(entry)
    if down:
        lines.append("📉 Cheaper: " + " · ".join(down))
    if up:
        lines.append("📈 Pricier: " + " · ".join(up))
    if opened:
        lines.append("🌐 Now available in " + ", ".join(opened))
    if closed:
        lines.append("🌐 No longer available in " + ", ".join(closed))

    if (old.get("gem_cost") or 0) != (new.get("gem_cost") or 0):
        lines.append(f"💎 Gem cost: {old.get('gem_cost') or 0} → *{new.get('gem_cost') or 0}*")

    old_sale, new_sale = old.get("sale"), new.get("sale")
    if old_sale != new_sale:
        if not old_sale:
            lines.append(f"🏷️ Sale started: {sale_text(new_sale)}")
        elif not new_sale:
            lines.append(f"🏷️ Sale ended (was {sale_text(old_sale)})")
        else:
            lines.append(f"🏷️ Sale changed: {sale_text(old_sale)} → {sale_text(new_sale)}")

    if bool(old.get("featured")) != bool(new.get("featured")):
        lines.append("⭐ Now featured" if new.get("featured") else "⭐ No longer featured")
    if old.get("kind") != new.get("kind"):
        lines.append(f"🗂️ Category: {esc(old.get('kind'))} → {esc(new.get('kind'))}")

    lines += option_changes(old, new)

    old_desc, new_desc = (old.get("description") or "").strip(), (new.get("description") or "").strip()
    if old_desc != new_desc:
        if not old_desc:
            lines.append("📝 Description added: " + esc(truncate(new_desc, 400)))
        elif not new_desc:
            lines.append("📝 Description removed")
        else:
            lines.append("📝 Description edited: " + truncate(word_diff(old_desc, new_desc), 900))

    if old.get("image_url") != new.get("image_url"):
        lines.append("🖼️ New picture")

    return lines

PING_WORTHY_CHANGES = ("🏷️ Sale started", "🏷️ Sale changed")

def changes_messages(changed: list[tuple[dict, list[str]]], removed: list[dict], home: str,
                     ping: str = "", history: dict | None = None) -> list[dict]:
    sections: list[tuple[dict, bool]] = []
    for item, lines in changed:
        text = item_link(item) + "\n" + "\n".join(lines)
        points = (history or {}).get(str(item["id"]), {}).get(home, [])
        if len(points) > 1 and any(line.startswith(("📉 Cheaper:", "📈 Pricier:")) for line in lines):
            text += f"\n*{region_label(home)} price history*\n{price_history_text(points)}"
        important = any(line.startswith(PING_WORTHY_CHANGES) for line in lines)
        sections.append(({"type": "section", "text": {"type": "mrkdwn", "text": truncate(text, 2900)}}, important))
    for item in removed:
        was = price_text(item, home)
        sections.append(({"type": "section", "text": {"type": "mrkdwn", "text": truncate(
            f"*{esc(item.get('name', item['id']))}*\n🗑️ Removed from the shop (was {was})", 2900)}}, True))

    parts = [sections[i:i + MAX_CHANGE_SECTIONS] for i in range(0, len(sections), MAX_CHANGE_SECTIONS)]
    summary_bits = []
    if changed:
        summary_bits.append(f"{len(changed)} item{'s' if len(changed) != 1 else ''} changed")
    if removed:
        summary_bits.append(f"{len(removed)} removed")
    summary = ", ".join(summary_bits)

    messages = []
    for n, part in enumerate(parts, 1):
        title = "🔄 Voyage shop updates" + (f" ({n}/{len(parts)})" if len(parts) > 1 else "")
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}}]
        for k, (section, _) in enumerate(part):
            if k:
                blocks.append({"type": "divider"})
            blocks.append(section)
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": summary}]})
        if len(blocks) > 50:
            blocks = [b for b in blocks if b["type"] != "divider"]
        message = {"text": f"Voyage shop updates: {summary}", "blocks": blocks, "unfurl_links": False}
        if any(important for _, important in part):
            message = with_ping(message, ping)
        messages.append(message)
    return messages


def text_message(fallback: str, text: str, header: str | None = None) -> dict:
    blocks: list[dict] = []
    if header:
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": header, "emoji": True}})
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": truncate(text, 2900)}})
    return {"text": fallback, "blocks": blocks, "unfurl_links": False}


def sale_end(sale) -> datetime | None:
    if not isinstance(sale, dict):
        return None
    for k in SALE_END_KEYS:
        if sale.get(k) not in (None, ""):
            return parse_time(sale[k])
    return None


def due_sale_reminders(previous: dict[str, dict], current: dict[str, dict], hours: float, now: datetime,
                       announce_changes: bool) -> tuple[list[tuple[dict, str, datetime]], list[tuple[dict, str, datetime]]]:
    due, covered = [], []
    for key, item in current.items():
        sale = item.get("sale")
        end = sale_end(sale)
        if end is None or not timedelta(0) < end - now <= timedelta(hours=hours):
            continue
        entry = (item, f"{key}@{int(end.timestamp())}", end)
        if key in previous and previous[key].get("sale") == sale:
            due.append(entry)
        elif key not in previous or announce_changes:
            covered.append(entry)
    return due, covered


def sale_reminder_message(due: list[tuple[dict, str, datetime]], now: datetime) -> dict:
    lines = []
    for item, _, end in due:
        hours_left = int((end - now).total_seconds() // 3600)
        left = f"{hours_left}h left" if hours_left >= 1 else "under an hour left"
        lines.append(f"• {item_link(item)} — {sale_text(item['sale'])} ({left})")
    count = f"{len(due)} sale{'s' if len(due) != 1 else ''}"
    return text_message(f"Voyage sales ending soon: {count}", "\n".join(lines), "⏰ Voyage sales ending soon")


def send_sale_reminders(cfg: dict, previous: dict[str, dict], current: dict[str, dict], dry_run: bool) -> None:
    hours = cfg.get("sale_reminder_hours", 0)
    if hours <= 0:
        return
    path = cfg["state_dir"] / "sale_reminders.json"
    now = datetime.now(timezone.utc)
    stored = read_json(path, {})
    reminded = {k: v for k, v in stored.items() if v > now.timestamp()} if isinstance(stored, dict) else {}
    due, covered = due_sale_reminders(previous, current, hours, now, cfg.get("alert_changes", True))
    due = [d for d in due if d[1] not in reminded]
    reminded.update({rkey: end.timestamp() for _, rkey, end in covered})
    if not due:
        if not dry_run and reminded != stored:
            write_json(path, reminded)
        return

    message = with_ping(sale_reminder_message(due, now), cfg.get("ping", ""))
    if dry_run:
        print(json.dumps(message, indent=1, ensure_ascii=False))
        return
    if not cfg["webhook"]:
        return
    try:
        post_slack(cfg["webhook"], message)
    except RuntimeError as e:
        log(f"Could not post sale reminders, will retry next run: {e}")
        return
    log(f"Posted {len(due)} sale reminder{'s' if len(due) != 1 else ''}")
    reminded.update({rkey: end.timestamp() for _, rkey, end in due})
    write_json(path, reminded)
    time.sleep(1.1)


def failure_message(health: dict, admin_ping: str) -> dict:
    n = health["failures"]
    since = slack_date(health.get("since")) or "an unknown time"
    error = esc(truncate(health.get("last_error") or "unknown error", 500)).replace("`", "'")
    text = (f"⚠️ *The Voyage shop tracker has failed {n} runs in a row* (since {since}).\n"
            f"Last error: `{error}`\n"
            "Shop updates won't be posted until this is fixed.")
    return with_ping(text_message(f"Voyage shop tracker has failed {n} runs in a row", text), admin_ping)


def recovery_message(health: dict) -> dict:
    n = health.get("failures", 0)
    text = (f"✅ *The Voyage shop tracker is working again* after {n} failed run{'s' if n != 1 else ''}. "
            "Anything that changed while it was down is posted as usual.")
    return text_message("Voyage shop tracker is working again", text)


def record_health(cfg: dict, ok: bool, error: str = "") -> None:
    path = cfg["state_dir"] / "health.json"
    health = read_json(path, {})
    if not isinstance(health, dict):
        health = {}

    if ok:
        if not health:
            return
        if health.get("alerted") and cfg["webhook"]:
            try:
                post_slack(cfg["webhook"], recovery_message(health))
            except RuntimeError as e:
                log(f"Could not post the recovery notice, will retry next run: {e}")
                return
        path.unlink(missing_ok=True)
        return

    health = {
        "failures": int(health.get("failures", 0)) + 1,
        "since": health.get("since") or utc_now_iso(),
        "last_error": error,
        "alerted": bool(health.get("alerted")),
    }
    threshold = cfg.get("alert_after_failures", 0)
    if threshold > 0 and health["failures"] >= threshold and not health["alerted"] and cfg["webhook"]:
        try:
            post_slack(cfg["webhook"], failure_message(health, cfg.get("admin_ping", "")))
            health["alerted"] = True
        except RuntimeError as e:
            log(f"Could not post the failure alert: {e}")
    write_json(path, health)


def run(cfg: dict, dry_run: bool) -> int:
    items = fetch_items(cfg["api_key"])
    if not items:
        log("API returned 0 items; keeping previous snapshot")
        return 0

    region = cfg["region"]
    current = {str(i["id"]): i for i in items}
    state = load_state(cfg["state_dir"])

    if state is None:
        log(f"First run: {len(items)} items as the baseline, nothing posted")
        if not dry_run:
            save_state(cfg["state_dir"], current, set(current))
            update_price_history(cfg["state_dir"], current)
        return 0

    previous: dict[str, dict] = state.get("items", {})
    seen = set(state.get("seen_ids", previous))

    new_ids = sorted((k for k in current if k not in previous), key=lambda k: current[k]["id"])
    removed_ids = sorted((k for k in previous if k not in current), key=lambda k: previous[k]["id"])

    if len(removed_ids) > max(5, len(previous) // 2):
        log(f"{len(removed_ids)} of {len(previous)} items missing at once; treating as an API glitch")
        return 1

    history = update_price_history(cfg["state_dir"], current, state, dry_run)

    send_sale_reminders(cfg, previous, current, dry_run)

    changed: list[tuple[dict, list[str]]] = []
    if cfg["alert_changes"]:
        for key in current:
            if key in previous:
                lines = item_changes(previous[key], current[key], region)
                if lines:
                    changed.append((current[key], lines))
    removed = [previous[k] for k in removed_ids] if cfg["alert_changes"] else []

    if not (new_ids or changed or removed_ids):
        log(f"No changes ({len(items)} items in shop)")
        if not dry_run:
            save_state(cfg["state_dir"], current, seen | set(current))
        return 0

    log(f"{len(new_ids)} new, {len(changed)} changed, {len(removed_ids)} removed")
    new_items = [current[k] for k in new_ids]
    ping = cfg.get("ping", "")
    change_msgs = changes_messages(changed, removed, region, ping, history) if (changed or removed) else []

    if dry_run:
        for i in new_items:
            msg = with_ping(item_message(i, region, str(i["id"]) in seen), ping)
            print(json.dumps(msg, indent=1, ensure_ascii=False))
        for m in change_msgs:
            print(json.dumps(m, indent=1, ensure_ascii=False))
        return 0

    if not cfg["webhook"]:
        sys.exit("SLACK_WEBHOOK_URL is not set (put it in .env)")

    posted_new: set[str] = set()
    changes_posted = False
    try:
        for i in new_items[:MAX_ITEM_MESSAGES]:
            send_item(cfg["webhook"], i, region, returning=str(i["id"]) in seen, ping=ping)
            posted_new.add(str(i["id"]))
            time.sleep(1.1)
        rest = new_items[MAX_ITEM_MESSAGES:]
        if rest:
            post_slack(cfg["webhook"], with_ping(summary_message(rest, region), ping))
            posted_new |= {str(i["id"]) for i in rest}
            time.sleep(1.1)
        for m in change_msgs:
            post_slack(cfg["webhook"], m)
            time.sleep(1.1)
        changes_posted = True
    finally:
        changed_ids = {str(item["id"]) for item, _ in changed}
        snapshot: dict[str, dict] = {}
        for key, item in current.items():
            if key not in previous:
                if key in posted_new:
                    snapshot[key] = item
            elif key in changed_ids and not changes_posted:
                snapshot[key] = previous[key]
            else:
                snapshot[key] = item
        if not changes_posted:
            for key in removed_ids:
                snapshot[key] = previous[key]
        save_state(cfg["state_dir"], snapshot, seen | posted_new | (set(current) & set(previous)))
    return 0


def send_test(cfg: dict) -> int:
    if not cfg["webhook"]:
        sys.exit("SLACK_WEBHOOK_URL is not set (put it in .env)")
    items = fetch_items(cfg["api_key"])
    if not items:
        sys.exit("API returned no items to use as a sample")
    sample = max(items, key=lambda i: (bool(i.get("featured")), bool(i.get("options"))))
    msg = item_message(sample, cfg["region"])
    msg["blocks"][0]["text"]["text"] = "🧪 Test message from the Voyage shop tracker"
    post_slack(cfg["webhook"], msg)
    log(f"Posted a test message using '{sample.get('name')}'")
    return 0


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Post Voyage shop changes to Slack.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="print what would be posted; change nothing")
    group.add_argument("--test", action="store_true", help="post one sample item to Slack and exit")
    group.add_argument("--history", metavar="ITEM_ID", help="show recorded prices for an item")
    args = parser.parse_args()

    cfg = config()
    if args.history is not None:
        return show_price_history(cfg, args.history)
    if args.test:
        try:
            return send_test(cfg)
        except RuntimeError as e:
            log(f"ERROR: {e}")
            return 1

    track = not args.dry_run
    try:
        code = run(cfg, args.dry_run)
    except RuntimeError as e:
        log(f"ERROR: {e}")
        if track:
            record_health(cfg, False, str(e))
        return 1
    except Exception as e:
        if track:
            record_health(cfg, False, f"{type(e).__name__}: {e}")
        raise
    if track:
        record_health(cfg, code == 0, "" if code == 0 else "Voyage API returned an incomplete shop list")
    return code


if __name__ == "__main__":
    sys.exit(main())
