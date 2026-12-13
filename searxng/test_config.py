"""Offline TOML contract checks, using only the standard library."""

from pathlib import Path
import unittest

from config import parse_config

DEFAULT = (Path(__file__).resolve().parent.parent / "private-search.toml").read_text()


class ConfigTests(unittest.TestCase):
    def test_default_categories(self):
        config = parse_config(DEFAULT)
        self.assertEqual([category["id"] for category in config["category"]],
                         ["general", "tech", "programming", "images", "news", "science", "books"])
        self.assertTrue(config["category"][2]["programmer_boost"])

    def test_rejects_invalid_config(self):
        for old, new in (
            ("safe_search = 1", "safe_search = 3"),
            ("safe_search = 1", "safe_search = true"),
            ("safe_search = 1", "safe_serch = 1"),
            ('id = "books"', 'id = "general"'),
            ('id = "books"', 'id = "../books"'),
            ('id = "general"', 'id = "web"'),
            ('label = "Books"', 'label = "General"'),
            ('["openlibrary"]', '[]'),
            ('["openlibrary"]', '["openlibrary", "openlibrary"]'),
            ('language = "all"', 'language = "auto"'),
            ('kind = "images"', 'kind = "videos"'),
            ('time_range = ""', 'time_range = "today"'),
        ):
            with self.subTest(new=new), self.assertRaises(ValueError):
                parse_config(DEFAULT.replace(old, new))

    def test_custom_categories_keep_order(self):
        config = parse_config(DEFAULT + '\n[[category]]\nid = "docs"\nlabel = "Code docs"\nengines = ["mdn"]\n')
        self.assertEqual(config["category"][-1]["id"], "docs")
        self.assertEqual(config["category"][-1]["kind"], "text")


if __name__ == "__main__":
    unittest.main()
