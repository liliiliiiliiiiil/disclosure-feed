"""의회 PTR 전송 중단 후 이미 전달한 페이지는 재발송하지 않는다."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import insider_feed as feed


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "seen.json"
        self.enterContext(patch.object(feed, "STATE_PATH", str(self.path)))

    def test_unreadable_state_is_not_a_first_run(self):
        self.path.write_text('{"keys":', encoding="utf-8")
        with self.assertRaises(ValueError):
            feed.load_state()

    def test_failed_save_preserves_previous_state(self):
        feed.save_state({"previous"}, set(), None)
        with patch.object(feed.json, "dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                feed.save_state({"next"}, set(), None)
        self.assertEqual(feed.load_state()[0], {"previous"})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_resume_after_partial_send(self):
        rows = [dict(doc_id="D", key=str(i), type="purchase", ticker="ABC", who="Member",
                     value=50000-i, value_min=15001, amount="15,001–50,000", chamber="House",
                     district="XX", traded="2026-01-01", link="https://example.org/" + str(i))
                for i in range(12)]
        scan = dict(doc_id="paper", url="https://example.org/p", who="Reader",
                    filed=dt.date(2026, 1, 1))

        def collect(since, skip_docs):
            self.assertNotIn("D", skip_docs)
            return rows, [scan], {"D", "paper"}

        self.enterContext(patch.object(feed, "COLLECTORS", (("house", collect),)))
        self.enterContext(patch.object(feed, "annotate_overlap"))
        self.enterContext(patch.object(feed, "MSG_VISIBLE_LIMIT", 330))
        self.enterContext(patch.object(feed, "MAX_MESSAGES", 20))
        with patch.object(feed, "send", side_effect=[None, RuntimeError("offline")]) as send:
            with self.assertRaises(RuntimeError):
                feed.run_congress()
            first = send.call_args_list[0].args[0]
        seen, docs, *_ = feed.load_state()
        self.assertTrue(seen)
        self.assertNotIn("D", docs)
        self.assertEqual(seen, {r["key"] for r in rows if r["link"] + '"' in first})
        with patch.object(feed, "send") as retry:
            feed.run_congress()
        again = "\n".join(call.args[0] for call in retry.call_args_list)
        for r in rows:
            self.assertEqual((first + again).count(r["link"] + '"'), 1)
        self.assertEqual(feed.load_state()[1], {"D", "paper"})
