import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from runtime_settings import (
    activate_settings,
    active_config,
    active_profiles,
    apply_settings_dict,
    authorize_chat,
    effective_config,
    feature_enabled,
    item_allowed,
    replace_filters,
    set_feature_enabled,
    set_number_setting,
    set_listing_backdrops,
    set_setting,
    set_source_enabled,
    set_upgrade_backdrops,
    source_enabled,
    sync_remote_settings,
)


class RuntimeSettingsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.config = {
            "budget_rub": 5000,
            "reserve_rub": 1000,
            "max_lot_rub": 2000,
            "min_floor_rub": 1000,
        }

    def tearDown(self):
        activate_settings(None)
        self.db.close()

    def test_overrides_are_persistent_and_leave_source_config_unchanged(self):
        set_setting(self.db, "max_lot_rub", 3000)
        set_setting(self.db, "min_floor_rub", 1500)
        current = effective_config(self.config, self.db)
        self.assertEqual(current["max_lot_rub"], 3000)
        self.assertEqual(current["min_floor_rub"], 1500)
        self.assertEqual(self.config["max_lot_rub"], 2000)

    def test_maximum_purchase_has_no_budget_cap(self):
        set_setting(self.db, "max_lot_rub", 25000)
        self.assertEqual(effective_config(self.config, self.db)["max_lot_rub"], 25000)

    def test_ton_threshold_is_stored_without_conversion(self):
        set_setting(self.db, "max_lot_rub", "20.5", currency="ton")
        current = effective_config(self.config, self.db)
        self.assertEqual(current["max_lot_ton"], Decimal("20.5"))

    def test_floor_can_be_disabled_with_zero(self):
        set_setting(self.db, "min_floor_rub", 0)
        self.assertEqual(effective_config(self.config, self.db)["min_floor_rub"], 0)

    def test_market_switches_are_persistent_and_default_on(self):
        current = effective_config(self.config, self.db)
        self.assertTrue(all(source_enabled(current, source) for source in ("tonnel", "portals", "mrkt")))
        set_source_enabled(self.db, "portals", False)
        self.assertFalse(source_enabled(effective_config(self.config, self.db), "portals"))

    def test_special_bases_and_thresholds_are_persistent(self):
        current = effective_config(self.config, self.db)
        self.assertTrue(feature_enabled(current, "collection_basis"))
        self.assertTrue(feature_enabled(current, "model_basis"))
        self.assertTrue(feature_enabled(current, "backdrop_basis"))
        self.assertTrue(feature_enabled(current, "beautiful_number"))
        self.assertTrue(feature_enabled(current, "monochrome"))
        self.assertTrue(feature_enabled(current, "dark_upgrades"))
        self.assertTrue(feature_enabled(current, "valuable_upgrades"))
        set_feature_enabled(self.db, "monochrome", False)
        set_feature_enabled(self.db, "collection_basis", False)
        set_number_setting(self.db, "beautiful_number_max_distinct_digits", 2)
        set_number_setting(self.db, "monochrome_min_score", 85)
        set_number_setting(self.db, "monochrome_max_floor_premium_percent", 15)
        current = effective_config(self.config, self.db)
        self.assertFalse(feature_enabled(current, "monochrome"))
        self.assertFalse(feature_enabled(current, "collection_basis"))
        self.assertEqual(current["beautiful_number_max_distinct_digits"], 2)
        self.assertEqual(current["monochrome_min_score"], 85)
        self.assertEqual(current["monochrome_max_floor_premium_percent"], 15)

    def test_upgrade_threshold_and_backdrops_are_persistent_per_user(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        set_setting(
            self.db, "upgrade_min_floor_rub", "10.5",
            currency="ton", chat_id="owner",
        )
        set_upgrade_backdrops(
            self.db, ["Azure Blue", "Black"], chat_id="owner"
        )
        set_upgrade_backdrops(self.db, ["Coral Red"], chat_id="guest")
        profiles = dict(active_profiles(self.config))
        self.assertEqual(profiles["owner"]["upgrade_min_floor_ton"], Decimal("10.5"))
        self.assertEqual(profiles["owner"]["upgrade_backdrops"], ["Azure Blue", "Black"])
        self.assertEqual(profiles["guest"]["upgrade_backdrops"], ["Coral Red"])

    def test_listing_backdrops_are_persistent_and_separate_from_upgrades(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        set_listing_backdrops(
            self.db, ["Azure Blue", "Coral Red"], chat_id="owner"
        )
        set_listing_backdrops(self.db, ["Black"], chat_id="guest")
        set_upgrade_backdrops(self.db, ["Onyx Black"], chat_id="owner")
        profiles = dict(active_profiles(self.config))
        self.assertEqual(
            profiles["owner"]["listing_backdrops"], ["Azure Blue", "Coral Red"]
        )
        self.assertEqual(profiles["guest"]["listing_backdrops"], ["Black"])
        self.assertEqual(profiles["owner"]["upgrade_backdrops"], ["Onyx Black"])

    def test_special_threshold_ranges_are_validated(self):
        with self.assertRaisesRegex(ValueError, "от 1 до 10"):
            set_number_setting(self.db, "beautiful_number_max_distinct_digits", 0)
        with self.assertRaisesRegex(ValueError, "от 0 до 100"):
            set_number_setting(self.db, "monochrome_min_score", 101)
        with self.assertRaisesRegex(ValueError, "от 0 до 100"):
            set_number_setting(self.db, "monochrome_max_floor_premium_percent", 101)

    def test_active_config_reads_dedicated_settings_connection(self):
        set_setting(self.db, "max_lot_rub", 2750)
        activate_settings(self.db)
        self.assertEqual(active_config(self.config)["max_lot_rub"], 2750)

    def test_first_read_releases_schema_lock_for_other_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            with sqlite3.connect(path, timeout=0.1) as first:
                effective_config(self.config, first)
                with sqlite3.connect(path, timeout=0.1) as second:
                    set_setting(second, "min_floor_rub", 1500)
            with sqlite3.connect(path) as reopened:
                self.assertEqual(effective_config(self.config, reopened)["min_floor_rub"], 1500)

    def test_authorized_users_have_independent_settings(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        set_setting(self.db, "max_lot_rub", 3000, chat_id="owner")
        set_setting(self.db, "max_lot_rub", 9000, chat_id="guest")
        set_source_enabled(self.db, "portals", False, chat_id="guest")

        profiles = dict(active_profiles(self.config))
        self.assertEqual(profiles["owner"]["max_lot_rub"], 3000)
        self.assertEqual(profiles["guest"]["max_lot_rub"], 9000)
        self.assertTrue(source_enabled(profiles["owner"], "portals"))
        self.assertFalse(source_enabled(profiles["guest"], "portals"))

    def test_offer_pause_preserves_source_preferences_and_other_profiles(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        set_source_enabled(self.db, "portals", True, chat_id="owner")
        cfg = dict(self.config, owner_offers_paused=True, dark_upgrades_enabled=True)
        profiles = dict(active_profiles(cfg))
        self.assertTrue(profiles["owner"]["portals_enabled"])
        self.assertTrue(feature_enabled(profiles["owner"], "dark_upgrades"))
        self.assertFalse(any(source_enabled(profiles["owner"], source)
                             for source in ("portals", "mrkt", "tonnel")))
        self.assertTrue(source_enabled(profiles["guest"], "portals"))
        self.assertTrue(source_enabled(active_config(self.config), "portals"))

    def test_white_and_black_lists_are_case_insensitive_and_per_user(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        replace_filters(self.db, {
            "collections": {"allow": ["Plush Pepe"], "deny": []},
            "models": {"allow": [], "deny": ["Pumpkin"]},
            "backdrops": {"allow": [], "deny": []},
        }, chat_id="guest")
        profiles = dict(active_profiles(self.config))
        self.assertTrue(item_allowed({
            "name": "plush pepe", "model": "Frog", "backdrop": "Black",
        }, profiles["guest"]))
        self.assertFalse(item_allowed({
            "name": "Plush Pepe", "model": "PUMPKIN", "backdrop": "Black",
        }, profiles["guest"]))
        self.assertFalse(item_allowed({
            "name": "Durov's Cap", "model": "Frog", "backdrop": "Black",
        }, profiles["guest"]))
        self.assertTrue(item_allowed({
            "name": "Durov's Cap", "model": "Pumpkin", "backdrop": "Black",
        }, profiles["owner"]))

    def test_legacy_settings_are_migrated_only_to_owner(self):
        self.db.execute(
            "CREATE TABLE runtime_settings "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL)"
        )
        self.db.execute(
            "INSERT INTO runtime_settings VALUES ('max_lot_rub', '3500', 1)"
        )
        self.db.commit()
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        self.assertEqual(
            effective_config(self.config, self.db, "owner")["max_lot_rub"], 3500
        )
        self.assertEqual(
            effective_config(self.config, self.db, "guest")["max_lot_rub"], 2000
        )

    def test_profile_update_is_atomic_and_monochrome_threshold_is_personal(self):
        activate_settings(self.db, "owner")
        authorize_chat(self.db, "guest")
        for chat, score in (("owner", 0), ("guest", 100)):
            apply_settings_dict({"numbers": {"monochrome_min_score": score}}, self.db, chat)
        with self.assertRaises(ValueError):
            apply_settings_dict({
                "prices": {"max_lot": {"value": "77", "currency": "ton"}},
                "numbers": {"monochrome_min_score": 101},
            }, self.db, "owner")
        profiles = dict(active_profiles(self.config))
        self.assertNotIn("max_lot_ton", profiles["owner"])
        self.assertEqual(profiles["owner"]["monochrome_min_score"], 0)
        self.assertEqual(profiles["guest"]["monochrome_min_score"], 100)

    def test_remote_mini_app_settings_are_applied_once_per_version(self):
        activate_settings(self.db, "owner")
        remote = {
            "chat_id": "owner",
            "history_api_url": "https://example.test/settings",
            "history_writer_token": "writer-secret-which-is-long-enough",
        }
        rows = [{
            "chat_id": "owner",
            "updated_at": "2026-10-26T15:00:00Z",
            "settings": {
                "prices": {"max_lot": {"value": "25", "currency": "ton"}},
                "sources": {"portals": False},
                "features": {"dark_upgrades": False},
                "numbers": {
                    "daily_report_hour": 18,
                    "beautiful_number_max_distinct_digits": 2,
                },
                "upgrade_backdrops": ["Azure Blue"],
            },
        }]
        with (
            patch("history_store.register_settings_profile", return_value=True),
            patch("history_store.pull_settings_profiles", return_value=rows),
        ):
            self.assertEqual(sync_remote_settings(self.db, remote, force=True), 1)
            self.assertEqual(sync_remote_settings(self.db, remote, force=True), 0)
        current = effective_config(self.config, self.db, "owner")
        self.assertEqual(current["max_lot_ton"], Decimal("25"))
        self.assertFalse(current["portals_enabled"])
        self.assertFalse(current["dark_upgrades_enabled"])
        self.assertEqual(current["daily_report_hour"], 18)
        self.assertEqual(current["beautiful_number_max_distinct_digits"], 2)
        self.assertEqual(current["upgrade_backdrops"], ["Azure Blue"])


if __name__ == "__main__":
    unittest.main()
