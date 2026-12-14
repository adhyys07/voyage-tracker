#!/usr/bin/env python3
"""
Voyage shop tracker.

Polls https://voyage.hackclub.com/api/v1/shop_items and posts to a Slack channel
(via an incoming webhook) whenever the shop changes:

  * new items (or items coming back) get one message each, with picture and prices
  * every other change goes into one grouped "shop updates" message per run:
      - price changes in any region
      - an item becoming available / unavailable in a region
      - sold out / back in stock, available / unavailable
      - sales starting, changing or ending
      - gem cost, featured status, category, name and picture changes
      - option values (colours, titles...) selling out, coming back, added, removed
      - description edits, shown as a word-level diff
      - items removed from the shop

Run it on a schedule (cron / systemd timer). The very first run only saves a
snapshot and posts nothing, so the channel isn't flooded with existing items.

Usage:
  python3 voyage_tracker.py            # normal run
  python3 voyage_tracker.py --dry-run  # print what would be posted, change nothing
  python3 voyage_tracker.py --test     # post one sample item to Slack to check the webhook

No dependencies beyond the Python 3.8+ standard library.
"""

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


def load_env(path: Path) -> None:
    """Minimal .env reader: KEY=value lines, # comments, optional quotes.
    Real environment variables win over the file."""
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


def config() -> dict:
    load_env(HERE / ".env")
    cfg = {
        "api_key": os.environ.get("VOYAGE_API_KEY", "").strip(),
        "webhook": os.environ.get("SLACK_WEBHOOK_URL", "").strip(),
        "region": os.environ.get("REGION", "south_asia").strip(),
        "state_dir": Path(os.environ.get("STATE_DIR", HERE / "state")),
        "alert_changes": env_flag("ALERT_CHANGES", True),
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


def load_state(state_dir: Path) -> dict | None:
    path = state_dir / "snapshot.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def save_state(state_dir: Path, items: dict[str, dict], seen: set[str]) -> None:
    """Write atomically so a crash mid-write can't leave a broken snapshot."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "items": items,
        "seen_ids": sorted(seen, key=lambda s: int(s) if s.isdigit() else s),
    }
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".snapshot-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, state_dir / "snapshot.json")


def esc(text) -> str:
    """Escape the three characters Slack mrkdwn treats specially."""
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
    """Coins in a region, or None when the item can't be bought there."""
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
            {"type": "mrkdwn", "text": truncate(f"Sale: `{esc(json.dumps(item['sale']))}`", 2900)}]})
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


def send_item(webhook: str, item: dict, region: str, returning: bool) -> None:
    try:
        post_slack(webhook, item_message(item, region, returning))
    except RuntimeError as e:
        if "invalid_blocks" in str(e) or "HTTP 400" in str(e):
            post_slack(webhook, item_message(item, region, returning, with_image=False))
        else:
            raise


def ordered_regions(old: dict, new: dict, home: str) -> list[str]:
    """Every region either version mentions, home region first, then API order."""
    seen: list[str] = []
    for item in (new, old):
        for r in item.get("regions") or []:
            if r.get("region") and r["region"] not in seen:
                seen.append(r["region"])
    return sorted(seen, key=lambda r: r != home)


def word_diff(old: str, new: str, context: int = 4) -> str:
    """A compact word-level diff: ~removed~ words struck out, *added* words in
    bold, long unchanged stretches shortened to a few words either side."""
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
    """Human-readable lines for everything that changed on one item.
    An empty list means nothing worth announcing changed."""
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
            entry = f"{region_label(region)} {before} → *{after}* ({'+' if diff > 0 else '−'}{abs(diff)})"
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
            lines.append(f"🏷️ Sale started: `{esc(json.dumps(new_sale))}`")
        elif not new_sale:
            lines.append("🏷️ Sale ended")
        else:
            lines.append(f"🏷️ Sale changed: `{esc(json.dumps(new_sale))}`")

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


def changes_messages(changed: list[tuple[dict, list[str]]], removed: list[dict], home: str) -> list[dict]:
    """One grouped Slack message (more only if Slack's block limit forces it)."""
    sections = []
    for item, lines in changed:
        text = item_link(item) + "\n" + "\n".join(lines)
        sections.append({"type": "section", "text": {"type": "mrkdwn", "text": truncate(text, 2900)}})
    for item in removed:
        was = price_text(item, home)
        sections.append({"type": "section", "text": {"type": "mrkdwn", "text": truncate(
            f"*{esc(item.get('name', item['id']))}*\n🗑️ Removed from the shop (was {was})", 2900)}})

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
        for k, section in enumerate(part):
            if k:
                blocks.append({"type": "divider"})
            blocks.append(section)
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": summary}]})
        if len(blocks) > 50:
            blocks = [b for b in blocks if b["type"] != "divider"]
        messages.append({"text": f"Voyage shop updates: {summary}", "blocks": blocks, "unfurl_links": False})
    return messages


def run(cfg: dict, dry_run: bool) -> int:
    items = fetch_items(cfg["api_key"])
    if not items:
        log("API returned 0 items; keeping previous snapshot")
        return 0

    region = cfg["region"]
    current = {str(i["id"]): i for i in items}
    state = load_state(cfg["state_dir"])

    if state is None:
        log(f"First run: saved {len(items)} items as the baseline, nothing posted")
        if not dry_run:
            save_state(cfg["state_dir"], current, set(current))
        return 0

    previous: dict[str, dict] = state.get("items", {})
    seen = set(state.get("seen_ids", previous))

    new_ids = sorted((k for k in current if k not in previous), key=lambda k: current[k]["id"])
    removed_ids = sorted((k for k in previous if k not in current), key=lambda k: previous[k]["id"])

    if len(removed_ids) > max(5, len(previous) // 2):
        log(f"{len(removed_ids)} of {len(previous)} items missing at once; treating as an API glitch")
        return 1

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
    change_msgs = changes_messages(changed, removed, region) if (changed or removed) else []

    if dry_run:
        for i in new_items:
            print(json.dumps(item_message(i, region, str(i["id"]) in seen), indent=1, ensure_ascii=False))
        for m in change_msgs:
            print(json.dumps(m, indent=1, ensure_ascii=False))
        return 0

    if not cfg["webhook"]:
        sys.exit("SLACK_WEBHOOK_URL is not set (put it in .env)")

    posted_new: set[str] = set()
    changes_posted = False
    try:
        for i in new_items[:MAX_ITEM_MESSAGES]:
            send_item(cfg["webhook"], i, region, returning=str(i["id"]) in seen)
            posted_new.add(str(i["id"]))
            time.sleep(1.1)
        rest = new_items[MAX_ITEM_MESSAGES:]
        if rest:
            post_slack(cfg["webhook"], summary_message(rest, region))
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
    args = parser.parse_args()

    cfg = config()
    try:
        return send_test(cfg) if args.test else run(cfg, args.dry_run)
    except RuntimeError as e:
        log(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())