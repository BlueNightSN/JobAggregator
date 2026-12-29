import json
import unittest
from priority_cato import collect, allowed_url, SOURCE_URL


def job(i=123, loc="Tel Aviv, Israel", **overrides):
    out = dict(id=i, internal_job_id=1, title="Engineer", location={"name": loc},
               absolute_url=f"https://www.catonetworks.com/careers/careers-post/{i}?gh_jid={i}",
               content="&lt;p&gt;Hello &amp;amp; world&lt;/p&gt;&lt;script&gt;bad&lt;/script&gt;",
               updated_at="2026-01-01T13:00:00Z")
    out.update(overrides)
    return out


def body(*jobs, total=None):
    return json.dumps({"jobs": jobs, "meta": {"total": len(jobs) if total is None else total}}).encode()


class TestCato(unittest.TestCase):
    def test_contract(self):
        self.assertTrue(allowed_url(SOURCE_URL))
        self.assertFalse(allowed_url(SOURCE_URL + "&x=1"))
        self.assertFalse(allowed_url("https://evil.com"))
        calls = []
        def read(url):
            calls.append(url)
            return body(job(), job(124, "Santa Clara, CA"), job(125, "Remote, Israel"))
        res = collect(read)
        self.assertEqual(calls, [SOURCE_URL])
        self.assertEqual(res["accepted"], 1)
        row = res["rows"][0]
        self.assertEqual(row["description"], "Hello & world")
        self.assertEqual(row["requisition_id"], "123")
        self.assertIsNone(row["date_posted"])
        self.assertFalse(res["complete_inventory"])

    def test_limit_and_known(self):
        res = collect(lambda _: body(job(), job(124), job(125)), known_ids=["123"], limit=1)
        self.assertEqual(res["rows"][0]["requisition_id"], "124")
        self.assertEqual(res["pending"], 1)

    def test_malformed(self):
        with self.assertRaises(ValueError):
            collect(lambda _: body(job(), total=2))
        res = collect(lambda _: body(job(), job(), job(4, absolute_url="https://evil.com")))
        self.assertEqual(len(res["errors"]), 2)
        self.assertEqual(res["status"], "Partial")

    def test_prospect(self):
        res = collect(lambda _: body(job(internal_job_id=None)))
        self.assertEqual(res["accepted"], 0)

    def test_exact_first_party_url_and_multisite(self):
        res = collect(lambda _: body(job(4951235101, "Amsterdam, Netherlands; Tel Aviv District, Israel"),
                                     job(123, absolute_url="https://www.catonetworks.com/careers/careers-post/123?gh_jid=124")))
        self.assertEqual(res["rows"][0]["locations"], ["Tel Aviv District, Israel"])
        self.assertEqual(res["rows"][0]["url"], "https://www.catonetworks.com/careers/careers-post/4951235101?gh_jid=4951235101")
        self.assertEqual(len(res["errors"]), 1)

    def test_network_error_not_retried(self):
        calls = []
        def read(url):
            calls.append(url)
            raise PermissionError("429")
        with self.assertRaises(PermissionError):
            collect(read)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
