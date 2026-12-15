import sqlite3
import unittest
from unittest.mock import patch

from monochrome import similarity

from special_traits import apply_special_bases, beautiful_number, cached_monochrome_score


class SpecialTraitsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.item = {"name": "Scared Cat", "gift_num": 12121}
        self.result = {
            "basis": "модель: Weedcat",
            "basis_scope": "model",
            "basis_trait": "Weedcat",
        }

    def tearDown(self):
        self.db.close()

    def test_beautiful_number_uses_distinct_digits(self):
        config = {
            "beautiful_number_enabled": True,
            "beautiful_number_max_distinct_digits": 3,
        }
        self.assertEqual(beautiful_number(self.item, config), (12121, 2))
        self.assertIsNone(beautiful_number(
            {"gift_num": 12345}, config
        ))

    def test_beautiful_number_can_be_disabled(self):
        self.assertIsNone(beautiful_number(
            self.item,
            {"beautiful_number_enabled": False, "beautiful_number_max_distinct_digits": 3},
        ))

    def test_model_palette_shared_across_numbers_and_backgrounds(self):
        item = dict(self.item, model="Weedcat", backdrop="Black")
        with patch("monochrome.model_colors", return_value=[((54, 55, 56), 40)]) as load:
            self.assertEqual(cached_monochrome_score(item, self.db, {}), 100)
            other = dict(item, gift_num=3, backdrop="Tomato")
            self.assertLess(cached_monochrome_score(other, self.db, {}), 80)
            load.assert_called_once_with("Scared Cat", "Weedcat")

    def test_weighted_color_match(self):
        red, blue = (255, 0, 0), (0, 0, 255)
        self.assertEqual(similarity([(red, 3), (blue, 1)], [red]), 75)
        self.assertEqual(similarity([(blue, 1)], [red]), 0)

    def test_missing_image_never_counts_as_zero_percent_match(self):
        pending = dict(self.result, _requires_monochrome_basis=True)
        config = {"monochrome_enabled": True, "monochrome_min_score": 0}
        item = dict(self.item, model="Weedcat", backdrop="Black")
        with patch("monochrome.model_colors", side_effect=ValueError("no image")) as load:
            for _ in range(2):
                self.assertIsNone(apply_special_bases(item, pending, config, self.db))
            load.assert_called_once()
        with patch("monochrome.model_colors", return_value=[((54, 55, 56), 40)]):
            config.update(monochrome_retry_seconds=0, monochrome_min_score=100)
            match = apply_special_bases(item, pending, config, self.db)
            self.assertIn("монохром ≈100%", match["basis"])

    def test_enabled_reasons_are_added_without_losing_model_floor_scope(self):
        config = {
            "beautiful_number_enabled": True,
            "beautiful_number_max_distinct_digits": 3,
            "monochrome_enabled": True,
            "monochrome_min_score": 80,
        }
        enriched = apply_special_bases(
            dict(self.item, monochrome_score=86), self.result, config, self.db
        )
        self.assertIn("красивый номер #12121", enriched["basis"])
        self.assertIn("монохром 86%", enriched["basis"])
        self.assertIn("floor: модель: Weedcat", enriched["basis"])
        self.assertEqual(enriched["basis_scope"], "model")
        self.assertEqual(enriched["monochrome_score"], 86)

    def test_partial_monochrome_is_recorded_but_not_used_as_basis(self):
        config = {
            "beautiful_number_enabled": False,
            "monochrome_enabled": True,
            "monochrome_min_score": 80,
        }
        enriched = apply_special_bases(
            dict(self.item, monochrome_score=79), self.result, config, self.db
        )
        self.assertEqual(enriched["basis"], "модель: Weedcat")
        self.assertEqual(enriched["monochrome_score"], 79)

    def test_special_basis_can_validate_model_floor_when_model_basis_is_off(self):
        pending = dict(self.result, _requires_special_basis=True)
        config = {
            "beautiful_number_enabled": True,
            "beautiful_number_max_distinct_digits": 3,
            "monochrome_enabled": False,
        }
        enriched = apply_special_bases(self.item, pending, config, self.db)
        self.assertIn("красивый номер #12121", enriched["basis"])
        self.assertNotIn("_requires_special_basis", enriched)

        ordinary = {"name": "Scared Cat", "gift_num": 12345}
        self.assertIsNone(apply_special_bases(
            ordinary, pending, config, self.db
        ))

    def test_relaxed_monochrome_candidate_requires_monochrome_match(self):
        pending = dict(
            self.result,
            _requires_monochrome_basis=True,
            monochrome_relaxed=True,
        )
        config = {
            "beautiful_number_enabled": True,
            "beautiful_number_max_distinct_digits": 3,
            "monochrome_enabled": True,
            "monochrome_min_score": 80,
        }
        self.assertIsNone(apply_special_bases(
            dict(self.item, monochrome_score=79), pending, config, self.db
        ))
        matched_item = {"name": "Scared Cat", "gift_num": 12122}
        matched = apply_special_bases(
            dict(matched_item, monochrome_score=85), pending, config, self.db
        )
        self.assertIn("монохром 85%", matched["basis"])


if __name__ == "__main__":
    unittest.main()
