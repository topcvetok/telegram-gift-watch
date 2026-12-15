import sqlite3
import unittest
from unittest.mock import Mock, patch

import mono_review as review
import mono_store
import runtime_settings as settings
import settings_bot
from special_traits import apply_special_bases


class ManualReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        settings.activate_settings(self.db, "42")
        self.addCleanup(settings.activate_settings, None)
        self.secrets = {"chat_id": "42"}
        self.base = {"monochrome_enabled": True, "beautiful_number_enabled": False,
                     "owner_monochrome_default_score": 90, "monochrome_min_score": 80}
        self.config = settings.active_config(self.base)
        self.item = dict(name="Spring Basket", model="Nocturne", backdrop="Moonstone", gift_num=3)
        self.pending = dict(_requires_monochrome_basis=True, basis="модель")
        self.cursor = review.cursor_for(self.item, (1, 2, 3))

    def test_owner_threshold_inclusive_independent_of_archived_votes(self):
        def match(**change):
            return apply_special_bases(dict(self.item, **change), self.pending, self.config, self.db)
        self.assertIsNone(match(monochrome_score=89.9))
        self.assertIn("90%", match(monochrome_score=90)["basis"])
        with patch("mono_store._request", return_value={"ok": True}):
            mono_store.vote(self.db, self.secrets, self.item, "yes", self.cursor)
            self.assertIsNone(match(gift_num=8, monochrome_score=89.9))
            self.assertFalse(mono_store.approved(self.db, "77", self.item))
            mono_store.vote(self.db, self.secrets, self.item, "no", self.cursor)
            self.assertIsNotNone(match(monochrome_score=100))
        regular = apply_special_bases(dict(self.item, monochrome_score=70), {"basis": "модель"}, self.config, self.db)
        self.assertEqual(regular["basis"], "модель")
        other = settings.effective_config(self.base, self.db, "77")
        self.assertEqual(other["monochrome_min_score"], 80)
        settings.apply_settings_dict({"numbers": {"monochrome_min_score": 95}}, self.db, "42")
        self.assertEqual(settings.active_config(self.base)["monochrome_min_score"], 95)

    def test_failed_save_does_not_approve(self):
        with patch("mono_store._request", return_value=None), self.assertRaises(RuntimeError):
            mono_store.vote(self.db, self.secrets, self.item, "yes", self.cursor)
        self.assertFalse(mono_store.approved(self.db, "42", self.item))

    def test_restore_and_case_insensitive_lookup(self):
        row = dict(collection="spring basket", model="nocturne", backdrop="moonstone",
                   decision="yes", cursor=self.cursor, updated_at="2026-12-15T00:00:00Z")
        with patch("mono_store._request", return_value={"rows": [row]}):
            self.assertTrue(mono_store.restore(self.db, self.secrets))
        self.assertTrue(mono_store.approved(self.db, "42", self.item))

    def test_callback_updates_same_photo_and_rejects_duplicate(self):
        query = {"id": "q", "from": {"id": 42}, "message": {"chat": {"id": 42, "type": "private"},
                 "message_id": 25}, "data": "mono:yes:" + self.cursor}
        first = self.item, 87.1, b"photo", self.cursor
        other = dict(self.item, backdrop="Midnight Blue")
        second = other, 96.5, b"new", review.cursor_for(other, (1, 2, 0))
        with (
            patch("settings_bot.api") as api,
            patch("mono_store._request", return_value={"ok": True}) as store,
            patch("mono_review.at", return_value=first),
            patch("mono_review.next_card", return_value=second),
            patch("mono_review.display") as display,
        ):
            for _ in range(2):
                settings_bot.handle_update({"callback_query": query}, self.secrets, {}, self.db)
            store.assert_called_once()
            display.assert_called_once()
            self.assertEqual(display.call_args.kwargs["message_id"], 25)
            self.assertEqual(api.call_count, 2)
            self.assertTrue(mono_store.approved(self.db, "42", self.item))
            self.assertFalse(mono_store.approved(self.db, "42", other))

    def test_callback_cannot_be_cast_by_guest(self):
        query = {"id": "a", "data": "mono:yes:" + self.cursor, "from": {"id": 77},
                 "message": {"chat": {"id": 42, "type": "private"}, "message_id": 25}}
        with patch("mono_review.handle") as handle:
            settings_bot.handle_update({"callback_query": query}, self.secrets, {}, self.db)
            handle.assert_not_called()

    def test_pause_resume_never_votes(self):
        query = {"id": "a", "data": "mono:pause:" + self.cursor, "message": {"message_id": 25}}
        with patch("mono_store.vote") as vote, patch("mono_review.at", return_value=(
                self.item, 87.1, b"photo", self.cursor)), patch("mono_review.display") as display:
            review.callback(self.db, self.secrets, query, Mock())
            review.callback(self.db, self.secrets, dict(query, data="mono:resume:" + self.cursor), Mock())
            display.assert_called_once()
            vote.assert_not_called()
