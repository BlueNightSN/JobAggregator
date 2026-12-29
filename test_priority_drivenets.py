"""Offline regression checks for the DriveNets policy hold."""
import unittest
from unittest.mock import Mock
import priority_drivenets as d


class DriveNetsPolicyTests(unittest.TestCase):
    def test_never_dispatch(self):
        read = Mock(side_effect=AssertionError("transport was attempted"))
        with self.assertRaisesRegex(PermissionError, "prohibit automated"):
            d.collect(read, known_ids=("abc",), limit=5)
        read.assert_not_called()

    def test_routes_held(self):
        self.assertEqual(d.STATUS, "blocked")
        for route in (
            d.SOURCE_URL,
            "https://drivenets.com/robots.txt",
            "https://www.comeet.com/jobs/drivenets/72.006",
            "https://www.comeet.co/careers-api/2.0/company/72.006/positions",
        ):
            self.assertFalse(d.allowed_url(route))

    def test_policy_evidence(self):
        self.assertIn("https://drivenets.com/terms-of-use/", d.POLICY_EVIDENCE)


if __name__ == "__main__":
    unittest.main()
