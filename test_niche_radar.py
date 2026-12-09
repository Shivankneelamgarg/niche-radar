import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import niche_radar as radar


class RadarQualityTests(unittest.TestCase):
    def video(self, index, title, tags="", regions="IN", accelerating=False):
        return {
            "video_id": str(index), "channel_id": f"channel-{index}",
            "title": title, "tags": tags, "regions": regions,
            "accelerating": accelerating, "recent_vph": 500, "views": 1000,
        }

    def test_formats_are_not_topics_and_tags_do_not_make_cross_tag_phrases(self):
        terms = radar.terms_of("Vegetable Cartoon #shorts", ["train", "recipe"])
        self.assertIn("vegetable cartoon", terms)
        self.assertNotIn("cartoon", terms)
        self.assertNotIn("train recipe", terms)

    def test_near_duplicates_keep_specific_topic_and_distinct_market(self):
        records = [self.video(i, "Miniature cooking recipe", accelerating=i < 2) for i in range(4)]
        records.append(self.video(4, "Cooking recipe"))
        records.extend(self.video(i, "Miniature cooking", regions="US")
                       for i in range(5, 8))
        groups, aliases = radar.group_niches(records[:5])
        self.assertEqual(len(groups), 1)
        self.assertIn(" ", groups[0][0])
        self.assertTrue(aliases[groups[0][0]])
        all_groups, _ = radar.group_niches(records)
        self.assertTrue(any(radar.regions_of(items) == {"IN", "US"} for _, _, items in all_groups))
        self.assertTrue(any(radar.regions_of(items) == {"IN"} for _, _, items in all_groups))

    def test_examples_keep_acceleration_proof_and_prefer_unused_videos(self):
        items = [self.video(i, "Test title", accelerating=i < 2) for i in range(4)]
        alternate = {**items[2], "video_id": "alternate", "views": 9999}
        selected = radar.choose_examples(items + [alternate], {"0", "2", "3"})
        self.assertEqual({item["video_id"] for item in selected}, {"0", "1", "alternate"})
        self.assertEqual(len({item["channel_id"] for item in selected}), 3)
        self.assertEqual(len(radar.choose_examples(items, {"0", "1", "2", "3"})), 2)

    def test_second_scan_inside_cooldown_is_blocked(self):
        now = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, patch.object(radar, "DATA_DIR", directory):
            self.assertFalse(radar.scanned_recently(now))
            radar.write_json("last_scan.json", {"at": (now - timedelta(hours=8)).isoformat()})
            self.assertTrue(radar.scanned_recently(now))
            self.assertFalse(radar.scanned_recently(now + timedelta(hours=13)))
            with patch.dict("os.environ", {"RADAR_FORCE_SCAN": "1"}):
                self.assertFalse(radar.scanned_recently(now))

    def test_history_older_than_retention_is_dropped(self):
        now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        rows = [
            {"checked_at": "2026-12-01 09:00 UTC", "niche": "old", "status": "FORMING", "creators": 3,
             "accelerating_creators": 0},
            {"checked_at": "2026-12-19 09:00 UTC", "niche": "new", "status": "RISING", "creators": 4,
             "accelerating_creators": 2},
            {"checked_at": "garbage", "niche": "bad", "status": "", "creators": 0, "accelerating_creators": 0},
        ]
        with tempfile.TemporaryDirectory() as directory, patch.object(radar, "DATA_DIR", directory):
            radar.write_csv("niche_history.csv", radar.HISTORY_FIELDS, rows)
            radar.prune_history(now)
            self.assertEqual([r["niche"] for r in radar.read_csv("niche_history.csv")], ["new"])

    def test_empty_snapshot_clears_old_report(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(radar, "DATA_DIR", directory):
            report = Path(directory, "niches_today.json")
            report.write_text('{"niches":[{"niche":"old"}]}')
            radar.analyze(datetime(2026, 12, 10, tzinfo=timezone.utc))
            self.assertEqual(json.loads(report.read_text())["niches"], [])
            self.assertEqual(radar.read_csv("niches_today.csv"), [])

    def test_published_card_has_recent_and_earlier_views_per_hour(self):
        now = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, patch.object(radar, "DATA_DIR", directory):
            records = []
            snapshots = []
            for i in range(3):
                video_id = str(i)
                records.append({**self.video(i, "Miniature Cooking"), "channel": f"Creator {i}",
                                "published_at": (now - timedelta(hours=6)).isoformat(), "subs": "1000"})
                snapshots.extend([
                    {"video_id": video_id, "checked_at": (now - timedelta(hours=3)).isoformat(), "views": "300"},
                    {"video_id": video_id, "checked_at": now.isoformat(), "views": "1200"},
                ])
            radar.write_csv("watchlist.csv", radar.WATCH_FIELDS, records)
            radar.write_csv("view_snapshots.csv", radar.SNAP_FIELDS, snapshots)
            radar.analyze(now)
            card = radar.read_json("niches_today.json", {})["niches"][0]
            self.assertEqual(card["status"], "RISING")
            self.assertEqual(card["measured_creators"], 3)
            self.assertEqual(card["_cards"][0]["vph"], 300)
            self.assertEqual(card["_cards"][0]["earlier_vph"], 100)


if __name__ == "__main__":
    unittest.main()
