import json
import sqlite3
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import see_watch as live
import mrkt_watch as mrkt
import runtime_settings as settings
from monochrome import catalog_score


def event(kind="listing", **extra):
    return {"type": "event", "event": kind, "market": "mrkt",
            "at": datetime.now(timezone.utc).isoformat(),
            "gift": {"slug": "SpringBasket", "title": "Spring Basket", "num": 1234,
                     "model": "Nocturne", "backdrop": "Midnight Blue", "owner_name": "hidden"},
            "price": {"currency": "gram", "amount": 9_067_800_000}, **extra}


class GuestTests(unittest.TestCase):
    def test_guest_payload_drops_owner_and_other_markets(self):
        for bad in [event(market="telegram"), event(market="fragment"), event(market="portals"),
                    event(price={"currency": "xtr", "amount": 200}), event(gift={}),
                    event(at=None), event("new")]:
            self.assertIsNone(live.parse_event(bad))
        e = live.parse_event(event())
        self.assertNotIn("hidden", str(e))
        item = mrkt.mrkt_item(e["gift"], e)
        self.assertEqual(item["price"], Decimal("9.0678"))
        self.assertEqual(mrkt.listing_link(item), "https://t.me/nft/SpringBasket-1234")
        self.assertEqual(catalog_score(item), 96.5)

    def test_pending_alert_cancelled_on_newer_event(self):
        for kind in ("sale", "price", "delisting"):
            feed = live.LiveFeed()
            feed.connected = True
            e = live.parse_event(event())
            feed.ingest(e)
            self.assertTrue(feed.fresh(e))
            feed.ingest(e)
            self.assertEqual(feed.items.qsize(), 1)
            feed.ingest(live.parse_event(event(kind)))
            feed.ingest(e)
            self.assertFalse(feed.fresh(e))
        feed = live.LiveFeed()
        feed.connected = True
        feed.ingest(e)
        with patch.object(time, "time", return_value=time.time() + 100):
            self.assertFalse(feed.fresh(e))

    def test_disabled_profile_does_not_open_socket(self):
        with patch.object(live, "active_config", return_value={"mrkt_enabled": False}), \
                patch.object(live.time, "sleep"), patch.object(live.time, "monotonic", side_effect=[0,0,0,0,2]), \
                patch.object(live.threading, "Thread") as thread, patch("builtins.print"):
            live.run({}, {"chat_id": "owner"}, None, duration=1, send=True)
            thread.assert_not_called()

    def test_real_config_mono_no_swift_or_mrkt_api(self):
        config = json.loads((live.ROOT / "config.json").read_text())
        config.update(model_basis_enabled=False, beautiful_number_enabled=False,
                      backdrop_basis_enabled=False, min_floor_rub=0)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        settings.activate_settings(db, "owner")
        self.addCleanup(settings.activate_settings, None)
        config = settings.active_config(config)
        self.assertTrue(settings.source_enabled(config, "portals"))
        self.assertEqual(config["monochrome_min_score"], 90)
        e = live.parse_event(event())
        item = mrkt.mrkt_item(e["gift"], e)
        comps = [dict(item, gift_id=str(k), price=Decimal("9.0")) for k in range(3)]
        with patch.object(mrkt, "load_rate", return_value=Decimal(100)), \
                patch("portals_watch.cached_book", return_value=comps), \
                patch("portals_watch.collection_stats", return_value={}), \
                patch.object(mrkt, "request", side_effect=AssertionError), \
                patch.object(mrkt, "telegram", return_value=42) as send:
            for n in range(2):
                mrkt.process_event(e, config, {"chat_id": "owner"}, db, None, "",
                                   is_current=lambda ev, chat: True)
            send.assert_called_once()
            self.assertIn("96.5%", send.call_args.args[1])
            self.assertIn("Spring Basket #1234", send.call_args.args[1])
            self.assertEqual(send.call_args.kwargs["button_text"], "Открыть подарок")
            self.assertEqual(send.call_args.kwargs["button_url"], "https://t.me/nft/SpringBasket-1234")
            with patch("alert_tracking.telegram_edit", return_value=True) as edit:
                mrkt.process_event(live.parse_event(event("sale")), config, {"chat_id": "owner"}, db, None, "")
                self.assertIn("ПРОДАНО", edit.call_args.args[2])
