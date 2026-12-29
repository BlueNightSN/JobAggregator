import json
import unittest
from priority_kla import SOURCE_URL, ROOT, allowed_url, collect, parse_job

IL = ROOT + "/job/Yavne-Israel/Engineer_2645167-1"
IL2 = ROOT + "/job/Migdal-Haemek-Israel/Engineer_2645105"
US = ROOT + "/job/Milpitas-United-States/Engineer_2645109"

def index(*urls):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
            ''.join('<url><loc>' + u + '</loc></url>' for u in urls) + '</urlset>').encode()

def detail(req="2645167", country="IL", org="4050 ORBK LTD Israel", title="Engineer"):
    return ('<script type="application/ld+json">' + json.dumps({
        "@type":"JobPosting","identifier":{"value":req},"hiringOrganization":{"name":org},
        "jobLocation":{"address":{"addressCountry":country,"addressLocality":"ISR-Center District-Yavne-Orbotech LTD"}},
        "title":title,"description":"<p>Hello</p><p>World</p>","datePosted":"2026-12-28"
    }) + '</script>').encode()

class TestKLA(unittest.TestCase):
    def test_route(self):
        self.assertTrue(allowed_url(IL))
        self.assertTrue(allowed_url(SOURCE_URL))
        self.assertFalse(allowed_url(IL+"?q=1"))
        self.assertFalse(allowed_url(IL.replace("kla.", "impostor.")))
        self.assertFalse(allowed_url(IL.replace("Yavne", "..")))
    def test_collect(self):
        calls=[]
        def reader(u):
            calls.append(u)
            return {SOURCE_URL:index(US, IL, IL2), IL2:detail("2645105")}[u]
        r=collect(reader,known_ids=["2645167"],limit=2)
        self.assertEqual(calls,[SOURCE_URL,IL2])
        self.assertEqual(r["rows"][0]["description"], "Hello\nWorld")
        self.assertFalse(r["complete_inventory"])
    def test_identity_country_employer(self):
        for bad in (detail("2645105"), detail(country="US"), detail(org="Not KLA"),
                    detail(title="Engineer - Relocation to Germany")):
            with self.assertRaises(ValueError):
                parse_job(IL,bad)
    def test_canonical_suffix(self):
        self.assertEqual(parse_job(IL,detail())["requisition_id"],"2645167")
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
