import json
import sqlite3
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import giftsniper as gs


URL = "https://t.me/mrkt/app?startapp=774d32ea-55b1-4ec3-b102-c7da9e62c517"
ITEM = dict(name="Spring Basket", gift_id="see:springbasket-11813", gift_num=11813,
            price=Decimal("3.000000001"), model="Sky", backdrop="Blue", symbol="Moon")
LOT = dict(n=11813, market="mrkt", price=3.000000001, model="Sky", backdrop="Blue",
           symbol="Moon", url=URL)
PLAN = dict(plan="free", units=25, units_left=25)


def response(**values):
    return Mock(status_code=200, content=json.dumps(dict(ok=True, **values)).encode())


def mock_calls(**changes):
    return [response(**dict(PLAN, **changes)),
            response(collections=[{"coll": "basket", "name": "Spring Basket"}]),
            response(coll="basket", currency="TON", lots=[LOT])]


class FreeLookupTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.lookup = gs.FreeLookup(self.db, "test-key")
        for target in ("time.sleep", "builtins.print"):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)

    def test_only_exact_match_and_safe_url(self):
        def match(*lots, **changes):
            data = dict(dict(coll="basket", currency="TON", lots=list(lots)), **changes)
            return gs.matching_link(data, "basket", ITEM)
        lot = dict(LOT, price=ITEM["price"])
        self.assertEqual(match(lot), URL)
        for changes in (dict(n=11814), dict(price=3), dict(market="portals"), dict(backdrop="Black"),
                        dict(model="No"), dict(symbol="No"), dict(locked_until=9999999999),
                        dict(premarket=True), dict(url=URL + "&other=1"), dict(url=URL + "#"),
                        dict(url="https://t.me/nft/SpringBasket-11813"), dict(url="https://t.me/mrkt/app"),
                        dict(url="https://t.me.evil/mrkt/app?startapp=123")):
            self.assertIsNone(match(dict(lot, **changes)))
        self.assertIsNone(match(lot, lot))
        self.assertIsNone(match(lot, coll="other"))
        self.assertIsNone(match(lot, currency="USD"))

    def test_quota_persists_after_restart_and_duplicate_does_not_spend_units(self):
        with patch.object(gs.requests, "get", side_effect=mock_calls()*3) as get, \
                patch.object(gs.time, "time", return_value=86400):
            self.assertEqual(self.lookup.resolve(ITEM, lambda: True), URL)
            self.assertEqual([c.args[0] for c in get.call_args_list],
                             [gs.API + path for path in ("me", "collections", "search")])
            self.assertEqual(get.call_args.kwargs["params"]["markets"], "mrkt")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            lookup = gs.FreeLookup(self.db, "test-key")
            self.assertIsNone(lookup.resolve(ITEM, lambda: True))
            self.assertEqual(get.call_count, 3)
            self.assertIsNone(lookup.resolve(dict(ITEM, price=Decimal("2")), lambda: True))
            self.assertFalse(lookup.available())
            self.assertIsNone(lookup.resolve(dict(ITEM, price=Decimal("1")), lambda: True))
            self.assertEqual(get.call_count, 6)
            with patch.object(gs.time, "time", return_value=2*86400):
                self.assertEqual(gs.FreeLookup(self.db, "test-key").resolve(ITEM, lambda: True), URL)

    def test_free_only_no_search_if_budget_too_low(self):
        for changes in (dict(plan="pro"), dict(plan="basic", units=60000), dict(units_left=10),
                        dict(units_left=None)):
            with patch.object(gs.requests, "get", side_effect=mock_calls(**changes)) as get:
                lookup = gs.FreeLookup(self.db, "test-key")
                self.assertIsNone(lookup.resolve(ITEM, lambda: True))
                self.assertEqual(get.call_count, 1)
                self.assertFalse(lookup.available())

    def test_stale_before_search_does_not_spend_lookup(self):
        with patch.object(gs.requests, "get", side_effect=mock_calls()) as get:
            self.assertIsNone(self.lookup.resolve(ITEM, Mock(side_effect=[True, False])))
            self.assertEqual(get.call_count, 2)
            self.assertTrue(self.lookup.available())

    def test_no_retry_on_auth_error_or_limit(self):
        for status in (401, 403, 429):
            with patch.object(gs.requests, "get", return_value=Mock(status_code=status, headers={})) as get:
                lookup = gs.FreeLookup(self.db, "test-key")
                self.assertIsNone(lookup.resolve(ITEM, lambda: True))
                self.assertFalse(lookup.available())
                self.assertEqual(get.call_count, 1)
