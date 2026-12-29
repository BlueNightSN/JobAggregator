import json
import unittest
from priority_marvell import SOURCE_URL, ROOT, allowed_url, collect, parse_job

IL = ROOT + "/job/Petah-Tikva/AI-Engineer_2605266"
IL2 = ROOT + "/job/IL---Yokneam/Engineer_2603477"
US = ROOT + "/job/California/Engineer_2601234"
def index(*urls):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
            ''.join('<url><loc>' + u + '</loc></url>' for u in urls) + '</urlset>').encode()
def detail(req="2605266", country="IL", org="Marvell Israel (MISL)"):
    return ('<script type="application/ld+json">' + json.dumps({
        "@type":"JobPosting","identifier":{"value":req},"hiringOrganization":{"name":org},
        "jobLocation":{"address":{"addressCountry":country,"addressLocality":"Petah Tikva"}},
        "title":"Engineer","description":"<p>Hello</p><p>World</p>","datePosted":"2026-12-01"
    }) + '</script>').encode()
class TestMarvell(unittest.TestCase):
    def test_route(self):
        self.assertTrue(allowed_url(IL))
        self.assertFalse(allowed_url(IL+"?q=1"))
        self.assertFalse(allowed_url(IL.replace("marvell","impostor")))
    def test_collect(self):
        calls=[]
        def reader(u):
            calls.append(u)
            return {SOURCE_URL:index(US, IL, IL2), IL2:detail("2603477")}[u]
        r=collect(reader,known_ids=["2605266"],limit=2)
        self.assertEqual(calls,[SOURCE_URL,IL2])
        self.assertEqual(r["rows"][0]["description"], "Hello\nWorld")
        self.assertFalse(r["complete_inventory"])
    def test_wrong_identity(self):
        with self.assertRaises(ValueError):
            parse_job(IL,detail("2603477"))
    def test_wrong_country(self):
        with self.assertRaises(ValueError):
            parse_job(IL,detail(country="US"))
    def test_bad_employer(self):
        with self.assertRaises(ValueError):
            parse_job(IL,detail(org="Not Marvell"))
    def test_no_retry(self):
        calls=[]
        def reader(u):
            calls.append(u)
            if u == SOURCE_URL: return index(IL,IL2)
            raise OSError("429")
        self.assertEqual(collect(reader)["parsed"],0)
        self.assertEqual(calls,[SOURCE_URL,IL])
if __name__ == "__main__":
    unittest.main()
