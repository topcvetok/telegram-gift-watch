import json
import sqlite3
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

import see_watch as live
import mrkt_watch as mrkt
import runtime_settings as settings
from monochrome import catalog_score

LOT = "https://t.me/mrkt/app?startapp=774d32ea-55b1-4ec3-b102-c7da9e62c517"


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
        self.assertEqual(item["telegram_url"], "https://t.me/nft/SpringBasket-1234")
        self.assertIsNone(mrkt.listing_link(item))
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
            live.run({}, {"chat_id": "owner"}, None, duration=1, send=False)
            thread.assert_not_called()

    def test_no_key_never_opens_connection(self):
        with patch.object(live.threading, "Thread") as thread, patch("builtins.print"):
            live.run({"mrkt_enabled": True}, {"chat_id": "owner"}, None, duration=1, send=True)
            thread.assert_not_called()

    def test_no_alert_or_history_without_live_lot_and_only_owner_uses_quota(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        item = mrkt.mrkt_item(live.parse_event(event())["gift"])
        with patch.object(mrkt, "telegram") as send, patch.object(mrkt, "record_offer") as history, \
                patch.object(mrkt, "format_alert", return_value="OK"):
            for url, fresh in [(None, True), (item["telegram_url"], True), (LOT, False)]:
                self.assertFalse(mrkt.send_if_new_price(
                    item, {"price": item["price"]}, {}, {"chat_id": "owner"}, db,
                    resolve_link=Mock(return_value=url), current=Mock(side_effect=[True, fresh])))
            resolve = Mock(return_value=LOT)
            self.assertFalse(mrkt.send_if_new_price(
                item, {"price": item["price"]}, {}, {"chat_id": "owner"}, db, chat_id="other",
                resolve_link=resolve, current=lambda: True))
            resolve.assert_not_called()
            send.assert_not_called()
            history.assert_not_called()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mrkt_alerts_by_chat").fetchone()[0], 0)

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
                patch.object(mrkt, "record_offer") as history, \
                patch.object(mrkt, "telegram", return_value=42) as send:
            resolve = Mock(return_value=LOT)
            for n in range(3):
                if n == 2:
                    e = live.parse_event(event("price"))
                mrkt.process_event(e, config, {"chat_id": "owner"}, db, None, "",
                                   is_current=lambda ev, chat: True, resolve_link=resolve)
            resolve.assert_called_once()
            send.assert_called_once()
            self.assertIn("96.5%", send.call_args.args[1])
            self.assertIn("Spring Basket #1234", send.call_args.args[1])
            self.assertEqual(send.call_args.kwargs["button_text"], "Открыть оффер")
            self.assertEqual(send.call_args.kwargs["button_url"], LOT)
            self.assertEqual(send.call_args.kwargs["preview_url"], "https://t.me/nft/SpringBasket-1234")
            self.assertEqual(history.call_args.args[-2], LOT)
            with patch("alert_tracking.telegram_edit", return_value=True) as edit:
                mrkt.process_event(live.parse_event(event("sale")), config, {"chat_id": "owner"}, db, None, "")
                self.assertIn("ПРОДАНО", edit.call_args.args[2])
