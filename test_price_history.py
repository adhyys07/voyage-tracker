import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import voyage_tracker as vt


def item(coins):
    return {"id": 1, "name": "Example", "regions": [
        {"region": "usa", "available": True, "coins": coins},
    ]}


class PriceHistoryTests(unittest.TestCase):
    def test_new_item_and_price_drop_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "api_key": "test", "webhook": "test", "state_dir": Path(tmp),
                "region": "usa", "alert_changes": True, "ping": "<!channel>",
                "sale_reminder_hours": 0,
            }
            new_item = dict(item(500), id=2, name="New item")
            posts = []
            with patch.object(vt, "fetch_items", side_effect=[
                [item(1200)], [item(900), new_item], [item(900), new_item],
            ]), patch.object(vt, "post_slack", side_effect=lambda _, msg: posts.append(msg)), \
                    patch.object(vt.time, "sleep"):
                self.assertEqual(vt.run(cfg, False), 0)
                self.assertEqual(posts, [])
                self.assertEqual(vt.run(cfg, False), 0)
                self.assertEqual(len(posts), 2)
                self.assertIn("New in", posts[0]["text"])
                self.assertIn("25.0%", str(posts[1]["blocks"]))
                self.assertIn("price history", str(posts[1]["blocks"]))
                self.assertEqual(vt.run(cfg, False), 0)
                self.assertEqual(len(posts), 2)

    def test_records_only_changes_and_preserves_observed_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            previous = {"items": {"1": item(1200)}, "updated_at": "2026-01-01T00:00:00Z"}
            history = vt.update_price_history(path, {"1": item(900)}, previous)
            points = history["1"]["usa"]
            self.assertEqual([p["coins"] for p in points], [1200, 900])
            self.assertEqual(points[0]["at"], previous["updated_at"])
            again = vt.update_price_history(path, {"1": item(900)})
            self.assertEqual(again, history)

    def test_drop_message_shows_percentage_and_history(self):
        changes = vt.item_changes(item(1200), item(900), "usa")
        self.assertIn("25.0%", changes[0])
        history = {"1": {"usa": [
            {"at": "2026-01-01T00:00:00Z", "coins": 1200},
            {"at": "2026-01-02T00:00:00Z", "coins": 900},
        ]}}
        message = vt.changes_messages([(item(900), changes)], [], "usa", "<!channel>", history)[0]
        self.assertFalse(message["text"].startswith("<!channel>"))
        self.assertIn("price history", str(message["blocks"]))
        self.assertIn("1200 coins", str(message["blocks"]))

    def test_dry_run_does_not_write_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            vt.update_price_history(path, {"1": item(100)}, dry_run=True)
            self.assertFalse((path / "price_history.json").exists())


if __name__ == "__main__":
    unittest.main()
