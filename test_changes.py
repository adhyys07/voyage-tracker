from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voyage_tracker as vt


def build_scenario(live: list[dict], home: str):
    pool = sorted(copy.deepcopy(live), key=lambda i: i["id"])
    before: dict[str, dict] = {str(i["id"]): copy.deepcopy(i) for i in pool}
    after: dict[str, dict] = {str(i["id"]): copy.deepcopy(i) for i in pool}
    seen = set(before)
    expect: list[tuple[str, str]] = []
    used: set[str] = set()

    def take(pred=lambda i: True) -> str:
        for item in pool:
            key = str(item["id"])
            if key not in used and pred(item):
                used.add(key)
                return key
        raise SystemExit("Not enough suitable items in the live shop to build every scenario")

    def home_ok(i):
        return vt.region_price(i, home) is not None

    def all_regions_ok(i):
        return all(r.get("available") and r.get("coins") is not None for r in i.get("regions") or [])

    def region(item, name):
        return next(r for r in item["regions"] if r["region"] == name)

    def name(key):
        return after.get(key, before.get(key))["name"]

    k = take()
    del before[k]
    seen.discard(k)
    expect.append(("New item", f"New in the Voyage shop: {name(k)}"))

    k = take()
    del before[k]
    expect.append(("Item back in the shop", f"Back in the Voyage shop: {name(k)}"))

    k = take()
    del after[k]
    expect.append(("Removed item", "🗑️ Removed from the shop"))

    k = take(all_regions_ok)
    other = next(r["region"] for r in after[k]["regions"] if r["region"] != home)
    region(before[k], home)["coins"] += 10
    region(before[k], other)["coins"] = max(1, region(before[k], other)["coins"] - 5)
    expect.append(("Price drop (your region)", f"📉 Cheaper: {vt.region_label(home)}"))
    expect.append(("Price rise (other region)", f"📈 Pricier: {vt.region_label(other)}"))

    k = take(home_ok)
    region(before[k], home).update(available=False, coins=None)
    expect.append(("Now available in a region", f"🌐 Now available in {vt.region_label(home)}"))
    k = take(home_ok)
    region(after[k], home).update(available=False, coins=None)
    expect.append(("No longer available in a region", f"🌐 No longer available in {vt.region_label(home)}"))

    k = take()
    after[k]["gem_cost"] = (before[k].get("gem_cost") or 0) + 1
    expect.append(("Gem cost change", "💎 Gem cost:"))

    k = take()
    after[k]["sale"] = {"percent_off": 20, "ends_at": "2026-12-31T23:59:59Z"}
    expect.append(("Sale started", "🏷️ Sale started: *20% off*"))
    expect.append(("Sale end date shown as a Slack date", "ends <!date^1798761599^"))
    k = take()
    before[k]["sale"] = {"percent_off": 10}
    after[k]["sale"] = {"percent_off": 25}
    expect.append(("Sale changed", "🏷️ Sale changed: *10% off* → *25% off*"))
    k = take()
    before[k]["sale"] = {"percent_off": 15}
    after[k]["sale"] = None
    expect.append(("Sale ended", "🏷️ Sale ended (was *15% off*)"))

    k = take()
    after[k]["in_stock"] = False
    expect.append(("Sold out", "📦 Sold out"))
    k = take()
    before[k]["in_stock"] = False
    expect.append(("Back in stock", "📦 Back in stock"))

    k = take()
    after[k]["available"] = False
    expect.append(("Item unavailable", "🚫 No longer available"))
    k = take()
    before[k]["available"] = False
    expect.append(("Item available again", "✅ Available again"))

    k = take(lambda i: not i.get("featured"))
    after[k]["featured"] = True
    expect.append(("Now featured", "⭐ Now featured"))
    k = take(lambda i: not i.get("featured"))
    before[k]["featured"] = True
    expect.append(("No longer featured", "⭐ No longer featured"))

    k = take()
    after[k]["kind"] = "tools" if after[k].get("kind") != "tools" else "fun"
    expect.append(("Category change", "🗂️ Category:"))
    k = take()
    before[k]["name"] = after[k]["name"] + " (old name)"
    expect.append(("Rename", "✏️ Renamed from"))
    k = take()
    before[k]["image_url"] = "https://example.com/old-picture.png"
    expect.append(("New picture", "🖼️ New picture"))

    k = take(lambda i: any(len(o.get("values") or []) >= 2 for o in i.get("options") or []))
    opt_after = next(o for o in after[k]["options"] if len(o["values"]) >= 2)
    opt_before = next(o for o in before[k]["options"] if o["name"] == opt_after["name"])
    first, second = opt_after["values"][0]["label"], opt_after["values"][1]["label"]
    next(v for v in opt_after["values"] if v["label"] == first)["available"] = False
    next(v for v in opt_before["values"] if v["label"] == second)["available"] = False
    opt_after["values"].append({"label": "Test Edition", "available": True})
    opt_before["values"].append({"label": "Discontinued", "available": True})
    expect.append(("Option value sold out", f"{first} sold out"))
    expect.append(("Option value back", f"{second} back"))
    expect.append(("Option value added", "added Test Edition"))
    expect.append(("Option value removed", "removed Discontinued"))

    k = take(lambda i: not i.get("options"))
    after[k]["options"] = [{"name": "Size", "values": [{"label": "S", "available": True},
                                                       {"label": "L", "available": True}]}]
    expect.append(("New option group", "🎨 New option *Size*"))
    k = take(lambda i: not i.get("options"))
    before[k]["options"] = [{"name": "Edition", "values": [{"label": "Limited", "available": True}]}]
    expect.append(("Option group removed", "🎨 Option *Edition* removed"))

    k = take(lambda i: len((i.get("description") or "").split()) >= 6)
    words = after[k]["description"].split()
    words[2] = "SPECIAL"
    before[k]["description"] = " ".join(w for n, w in enumerate(words) if n != 4) + " Limited time only."
    after[k]["description"] = " ".join(words)
    expect.append(("Description edited (word diff)", "📝 Description edited"))
    k = take(lambda i: i.get("description"))
    before[k]["description"] = ""
    expect.append(("Description added", "📝 Description added"))
    k = take(lambda i: i.get("description"))
    after[k]["description"] = ""
    expect.append(("Description removed", "📝 Description removed"))

    k = take()
    after[k]["name"] = "Test <Item> & Co"
    expect.append(("Escaping of < > &", "Test &lt;Item&gt; &amp; Co"))

    return before, list(after.values()), seen, expect


def make_cfg(webhook: str, state_dir: Path) -> dict:
    cfg = vt.config()
    cfg.update(webhook=webhook, state_dir=state_dir, alert_changes=True, sale_reminder_hours=0, ping="")
    return cfg


def message_text(payload: dict) -> str:
    parts = [payload.get("text", "")]
    for block in payload.get("blocks", []):
        if isinstance(block.get("text"), dict):
            parts.append(block["text"].get("text", ""))
        for el in block.get("elements", []) or []:
            if isinstance(el.get("text"), str):
                parts.append(el["text"])
    return "\n".join(parts)


def check(live: list[dict], base_cfg: dict) -> int:
    results: list[tuple[str, bool, str]] = []

    with tempfile.TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        cfg = make_cfg("https://fake-slack.invalid/hook", state_dir)
        before, after, seen, expect = build_scenario(live, cfg["region"])
        vt.save_state(state_dir, before, seen)

        posts: list[dict] = []
        fail_on = {"n": None}

        def fake_post(webhook, payload):
            if fail_on["n"] is not None and len(posts) == fail_on["n"]:
                fail_on["n"] = None
                raise RuntimeError("Slack returned HTTP 500: simulated outage")
            posts.append(payload)

        vt.post_slack = fake_post
        vt.fetch_items = lambda key: copy.deepcopy(after)
        vt.time.sleep = lambda s: None

        vt.run(cfg, dry_run=False)
        text = "\n".join(message_text(p) for p in posts)
        for feature, needle in expect:
            results.append((feature, needle in text, needle))

        results.append(("No raw JSON in sale lines", '{"percent_off' not in text, "found raw JSON"))
        blocks_ok = all(len(p.get("blocks", [])) <= 50 for p in posts)
        results.append(("Messages within Slack's 50-block limit", blocks_ok, ""))

        n = len(posts)
        vt.run(cfg, dry_run=False)
        results.append(("No repeat posts on the next run", len(posts) == n, f"{len(posts) - n} extra"))

        vt.save_state(state_dir, before, seen)
        posts.clear()
        new_count = sum(1 for _, needle in expect if needle.startswith(("New in", "Back in")))
        fail_on["n"] = new_count
        try:
            vt.run(cfg, dry_run=False)
            outage_raised = False
        except RuntimeError:
            outage_raised = True
        after_outage = len(posts)
        vt.run(cfg, dry_run=False)
        new_posts = [p for p in posts if p["text"].startswith(("New in", "Back in"))]
        change_posts = [p for p in posts if p["text"].startswith("Voyage shop updates")]
        results.append(("Slack outage: run reports the error", outage_raised, ""))
        results.append(("Slack outage: new items not re-posted", len(new_posts) == new_count,
                        f"{len(new_posts)} new-item posts, expected {new_count}"))
        results.append(("Slack outage: changes posted on next run", after_outage == new_count and len(change_posts) >= 1,
                        f"{len(change_posts)} change messages"))

        posts.clear()
        vt.fetch_items = lambda key: copy.deepcopy(after[: len(after) // 4])
        code = vt.run(cfg, dry_run=False)
        results.append(("Glitch guard: mass removal not announced", code == 1 and not posts, ""))

        vt.save_state(state_dir, before, seen)
        vt.fetch_items = lambda key: copy.deepcopy(after)
        posts.clear()
        cfg_quiet = dict(cfg, alert_changes=False)
        vt.run(cfg_quiet, dry_run=False)
        only_new = posts and all(p["text"].startswith(("New in", "Back in")) for p in posts)
        results.append(("ALERT_CHANGES=false: only new items posted", bool(only_new), ""))

        now = vt.datetime.now(vt.timezone.utc)
        iso = lambda hours: (now + vt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items = copy.deepcopy(after)
        soon, later, fresh = items[0], items[1], items[2]
        soon["sale"] = {"percent_off": 30, "ends_at": iso(5)}
        later["sale"] = {"percent_off": 30, "ends_at": iso(72)}
        fresh["sale"] = {"percent_off": 30, "ends_at": iso(5)}
        snapshot = {str(i["id"]): copy.deepcopy(i) for i in items}
        snapshot[str(fresh["id"])]["sale"] = None
        vt.save_state(state_dir, snapshot, set(snapshot))
        vt.fetch_items = lambda key: copy.deepcopy(items)
        cfg_remind = dict(cfg, sale_reminder_hours=24)
        posts.clear()
        vt.run(cfg_remind, dry_run=False)
        reminders = [message_text(p) for p in posts if "Voyage sales ending soon" in p["text"]]
        reminder_text = "\n".join(reminders)
        results.append(("Sale reminder: posted for a sale ending within 24h",
                        len(reminders) == 1 and vt.item_url(soon) + "|" in reminder_text,
                        f"{len(reminders)} reminder messages"))
        results.append(("Sale reminder: not posted for a sale ending in 3 days",
                        vt.item_url(later) + "|" not in reminder_text, ""))
        results.append(("Sale reminder: not posted when 'Sale started' already shows the end",
                        vt.item_url(fresh) + "|" not in reminder_text, ""))
        posts.clear()
        vt.run(cfg_remind, dry_run=False)
        again = [p for p in posts if "Voyage sales ending soon" in p["text"]]
        results.append(("Sale reminder: sent only once", not again, f"{len(again)} repeat reminders"))

        cfg_health = dict(cfg, alert_after_failures=3)
        posts.clear()
        for _ in range(2):
            vt.record_health(cfg_health, False, "Voyage API returned HTTP 503")
        quiet_before_threshold = not posts
        vt.record_health(cfg_health, False, "Voyage API returned HTTP 503")
        alert_posted = len(posts) == 1 and "failed 3 runs in a row" in message_text(posts[0])
        vt.record_health(cfg_health, False, "Voyage API returned HTTP 503")
        alerted_once = len(posts) == 1
        vt.record_health(cfg_health, True)
        recovered = len(posts) == 2 and "working again" in message_text(posts[1])
        vt.record_health(cfg_health, True)
        results.append(("Health: no alert before the threshold", quiet_before_threshold, ""))
        results.append(("Health: alert after 3 failed runs", alert_posted, f"{len(posts)} posts"))
        results.append(("Health: alert sent only once per outage", alerted_once, ""))
        results.append(("Health: recovery notice, then quiet", recovered and len(posts) == 2, f"{len(posts)} posts"))

    width = max(len(f) for f, _, _ in results)
    passed = sum(ok for _, ok, _ in results)
    for feature, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        extra = f"  ({detail})" if (detail and not ok) else ""
        print(f"  {mark}  {feature.ljust(width)}{extra}")
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


def post_for_real(live: list[dict], dry_run: bool) -> int:
    vt.load_env(Path(vt.HERE) / ".env")
    webhook = os.environ.get("TEST_SLACK_WEBHOOK_URL", "").strip() or os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not webhook and not dry_run:
        sys.exit("Set TEST_SLACK_WEBHOOK_URL or SLACK_WEBHOOK_URL in .env")

    with tempfile.TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        cfg = make_cfg(webhook, state_dir)
        before, after, seen, expect = build_scenario(live, cfg["region"])
        vt.save_state(state_dir, before, seen)
        vt.fetch_items = lambda key: copy.deepcopy(after)

        if not dry_run:
            vt.post_slack(webhook, {"text": "🧪 *Voyage tracker test run.* The next messages are simulated "
                                            "changes, not real shop updates."})
            time.sleep(1.1)
        return vt.run(cfg, dry_run=dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Test every change type the Voyage tracker handles.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="verify every feature without Slack")
    group.add_argument("--dry-run", action="store_true", help="print the messages instead of posting")
    args = parser.parse_args()

    cfg = vt.config()
    print("Fetching the live shop once to build the test data…")
    live = vt.fetch_items(cfg["api_key"])
    if args.check:
        return check(live, cfg)
    return post_for_real(live, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
