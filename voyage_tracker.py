from __future__ import annotations

import argparse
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
USER_AGENT = "voyage-shop-tracker/1.0 (+https://hackclub.com)"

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

MAX_ITEM_MESSAGES = 15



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


def config() -> dict:
    load_env(HERE / ".env")
    cfg = {
        "api_key": os.environ.get("VOYAGE_API_KEY", "").strip(),
        "webhook": os.environ.get("SLACK_WEBHOOK_URL", "").strip(),
        "region": os.environ.get("REGION", "south_asia").strip(),
        "state_dir": Path(os.environ.get("STATE_DIR", HERE / "state")),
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
            if e.code == 429 and attempt < 2:  # rate limited: wait and retry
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


def save_state(state_dir: Path, items: list[dict], seen: set[str]) -> None:
    """Write atomically so a crash mid-write can't leave a broken snapshot."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "items": {str(i["id"]): i for i in items},
        "seen_ids": sorted(seen, key=lambda s: int(s) if s.isdigit() else s),
    }
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".snapshot-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, state_dir / "snapshot.json")



def region_entry(item: dict, region: str) -> dict | None:
    return next((r for r in item.get("regions") or [] if r.get("region") == region), None)


def price_text(item: dict, region: str) -> str:
    r = region_entry(item, region)
    name = REGION_NAMES.get(region, region)
    if not r or not r.get("available") or r.get("coins") is None:
        return f"Not available in {name}"
    text = f"*{r['coins']} coins* in {name}"
    if item.get("gem_cost"):
        gems = item["gem_cost"]
        text += f" + {gems} gem{'s' if gems != 1 else ''}"
    return text


def other_regions_text(item: dict, region: str) -> str:
    parts = []
    for r in item.get("regions") or []:
        if r.get("region") == region:
            continue
        label = REGION_NAMES.get(r.get("region"), r.get("region"))
        if r.get("available") and r.get("coins") is not None:
            parts.append(f"{label} {r['coins']}")
        else:
            parts.append(f"{label} —")
    return " · ".join(parts)


def options_text(item: dict) -> str:
    lines = []
    for opt in item.get("options") or []:
        values = [
            v.get("label", "?") + ("" if v.get("available", True) else " (sold out)")
            for v in opt.get("values") or []
        ]
        if values:
            lines.append(f"*{opt.get('name', 'Options')}:* {', '.join(values)}")
    return "\n".join(lines)


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def item_message(item: dict, region: str, returning: bool = False, with_image: bool = True) -> dict:
    name = item.get("name", f"Item {item['id']}")
    url = item.get("url") or f"https://voyage.hackclub.com/shop/items/{item['id']}"
    heading = "Back in the Voyage shop" if returning else "New in the Voyage shop"

    tags = [item.get("kind", "").capitalize()] if item.get("kind") else []
    if item.get("featured"):
        tags.append("⭐ Featured")
    if item.get("sale"):
        tags.append("🏷️ On sale")
    if not item.get("in_stock", True):
        tags.append("Out of stock")

    main = f"*<{url}|{name}>*\n{price_text(item, region)}"
    if tags:
        main += "\n" + " · ".join(tags)
    if item.get("description"):
        main += "\n\n" + truncate(item["description"], 600)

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
            {"type": "mrkdwn", "text": truncate(f"Sale: `{json.dumps(item['sale'])}`", 2900)}]})
    others = other_regions_text(item, region)
    if others:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": truncate(f"Other regions (coins): {others}", 2900)}]})
    blocks.append({"type": "actions", "elements": [
        {"type": "button", "text": {"type": "plain_text", "text": "View in shop"}, "url": url}]})

    fallback = f"{heading}: {name} — {price_text(item, region).replace('*', '')}"
    return {"text": fallback, "blocks": blocks, "unfurl_links": False}


def summary_message(items: list[dict], region: str) -> dict:
    lines = [f"• <{i.get('url')}|{i.get('name')}> — {price_text(i, region)}" for i in items]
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



def run(cfg: dict, dry_run: bool) -> int:
    items = fetch_items(cfg["api_key"])
    if not items:
        log("API returned 0 items; keeping previous snapshot")
        return 0

    state = load_state(cfg["state_dir"])
    current_ids = {str(i["id"]) for i in items}

    if state is None:
        log(f"First run: saved {len(items)} items as the baseline, nothing posted")
        if not dry_run:
            save_state(cfg["state_dir"], items, current_ids)
        return 0

    previous_ids = set(state.get("items", {}))
    seen = set(state.get("seen_ids", previous_ids))
    new_items = sorted((i for i in items if str(i["id"]) not in previous_ids), key=lambda i: i["id"])
    removed = previous_ids - current_ids

    if removed:
        names = [state["items"][r].get("name", r) for r in sorted(removed)]
        log(f"{len(removed)} item(s) left the shop: {', '.join(names)}")

    if not new_items:
        log(f"No new items ({len(items)} in shop)")
    else:
        log(f"{len(new_items)} new item(s): {', '.join(i.get('name', '?') for i in new_items)}")
        if dry_run:
            for i in new_items:
                print(json.dumps(item_message(i, cfg["region"], str(i["id"]) in seen), indent=1))
        else:
            if not cfg["webhook"]:
                sys.exit("SLACK_WEBHOOK_URL is not set (put it in .env)")
            posted = []
            try:
                for i in new_items[:MAX_ITEM_MESSAGES]:
                    send_item(cfg["webhook"], i, cfg["region"], returning=str(i["id"]) in seen)
                    posted.append(i)
                    time.sleep(1.1)  # stay under Slack's ~1 message/second webhook limit
                rest = new_items[MAX_ITEM_MESSAGES:]
                if rest:
                    post_slack(cfg["webhook"], summary_message(rest, cfg["region"]))
                    posted.extend(rest)
            finally:
                if len(posted) < len(new_items):
                    unposted = {str(i["id"]) for i in new_items} - {str(i["id"]) for i in posted}
                    items_to_save = [i for i in items if str(i["id"]) not in unposted]
                    save_state(cfg["state_dir"], items_to_save, seen | {str(i["id"]) for i in posted})

    if not dry_run:
        save_state(cfg["state_dir"], items, seen | current_ids)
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
    parser = argparse.ArgumentParser(description="Post new Voyage shop items to Slack.")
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