"""Offline Broadcom policy-hold regression."""
import unittest
from unittest.mock import Mock
import priority_broadcom as b


class BroadcomHoldTests(unittest.TestCase):
    def test_never_dispatch(self):
        read = Mock(side_effect=AssertionError("transport attempted"))
        with self.assertRaisesRegex(PermissionError, "HTTP 429"):
            b.collect(read, known_ids=("R027878",), limit=5)
        read.assert_not_called()

    def test_routes_held(self):
        self.assertEqual(b.STATUS, "blocked")
        for route in (b.SOURCE_URL, *b.POLICY_EVIDENCE):
            self.assertFalse(b.allowed_url(route))

    def test_policy_evidence(self):
        self.assertIn("https://broadcom.wd1.myworkdayjobs.com/robots.txt", b.POLICY_EVIDENCE)


if __name__ == "__main__":
    unittest.main()
