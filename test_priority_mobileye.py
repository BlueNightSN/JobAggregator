import json
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from priority_mobileye import BOARD_URL, SOURCE_URL, allowed_url, collect


def post(i, country="IL", loc="Jerusalem, Israel", workplace="hybrid", **extra):
    uuid = f"00000000-0000-4000-8000-{i:012d}"
    return {
        "id": uuid, "text": "Engineer", "country": country,
        "categories": {"location": loc, "allLocations": [loc]},
        "descriptionPlain": "Build applications", "lists": [
            {"text": "Requirements", "content": "<li>2+ years C++</li><li>Linux</li>"},
        ], "additionalPlain": "More info", "hostedUrl": f"{BOARD_URL}/{uuid}",
        "workplaceType": workplace, **extra,
    }


def reader(rows):
    return Mock(return_value=json.dumps(rows).encode())


class MobileyeWatcherTests(unittest.TestCase):
    def test_one_get_and_full_description(self):
        read = reader([post(1)])
        report = collect(read)
        read.assert_called_once_with(SOURCE_URL)
        row, = report["rows"]
        self.assertEqual(row["locations"], ["Jerusalem, Israel"])
        self.assertIn("2+ years C++", row["description"])
        self.assertIn("More info", row["description"])
        self.assertIsNone(row["date_posted"])
        self.assertFalse(report["complete_inventory"])

    def test_country_and_remote_rules(self):
        alternate = post(4, "US", "New York, United States")
        alternate["categories"]["allLocations"].append("Haifa, Israel")
        report = collect(reader([post(1, "US", "Springfield, IL"),
                                 post(2, "IL", "Tel Aviv, Israel", "remote"),
                                 post(3, "IL", "Tel Aviv, Israel"),
                                 alternate, post(5, "IL", "Paris, France")]))
        self.assertEqual([x["locations"] for x in report["rows"]],
                         [["Tel Aviv, Israel"], ["Haifa, Israel"]])

    def test_limit_skips_known_and_retains_pending(self):
        posts = [post(i) for i in range(1, 6)]
        got = collect(reader(posts), known_ids=[posts[0]["id"]], limit=2)
        self.assertEqual(len(got["rows"]), 2)
        self.assertEqual(got["pending"], 2)
        self.assertEqual(got["israel_links"], 5)

    def test_exact_tenant_and_duplicate(self):
        bad = post(2, hostedUrl="https://evil.example/123")
        got = collect(reader([post(1), post(1), bad]))
        self.assertEqual(len(got["rows"]), 1)
        self.assertEqual(len(got["errors"]), 2)
        self.assertTrue(allowed_url(SOURCE_URL))
        for u in [SOURCE_URL + "&x=1", BOARD_URL, "https://api.lever.co/v0/postings/mobileye"]:
            self.assertFalse(allowed_url(u))

    def test_html_fallback_and_missing_description(self):
        report = collect(reader([post(1, descriptionPlain="", description="<p>Hi</p>"),
                                 post(2, descriptionPlain="", lists=[], additionalPlain="")]))
        self.assertEqual(len(report["rows"]), 1)
        self.assertIn("Hi", report["rows"][0]["description"])
        self.assertEqual(len(report["errors"]), 1)

    def test_failure_no_retry(self):
        read = Mock(side_effect=HTTPError(SOURCE_URL, 429, "Too Many Requests", {}, None))
        with self.assertRaises(HTTPError):
            collect(read)
        read.assert_called_once_with(SOURCE_URL)


if __name__ == "__main__":
    unittest.main()
