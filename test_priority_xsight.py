import json
import unittest
from urllib.error import HTTPError
import priority_xsight as w

A="https://xsightlabs.com/careers/jobs/04.577/softwareautomation-engineer"
B="https://xsightlabs.com/careers/jobs/08.770/senior-buyer"
def sitemap(*urls):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+
            "".join('<url><loc>'+u+'</loc><lastmod>2026-12-29T12:34:00Z</lastmod></url>' for u in urls)+'</urlset>').encode()

def detail(rid="04.577",country="Israel"):
    doc={"@type":"JobPosting","identifier":{"value":rid},
         "hiringOrganization":{"name":"Xsight Labs"},
         "jobLocation":{"address":{"addressCountry":country,"addressLocality":"Givatayim"}},
         "title":"Software Engineer","description":"<p>C++ development</p>",
         "datePosted":"2026-12-29"}
    return ('<script type="application/ld+json">'+json.dumps(doc)+'</script>').encode()

class XsightWatcherTests(unittest.TestCase):
    def test_held(self):
        self.assertFalse(w.READY)
        self.assertIn("429",w.BLOCKED_REASON)
    def test_exact_routes(self):
        self.assertTrue(w.allowed_url(A))
        self.assertTrue(w.allowed_url(w.SOURCE_URL))
        for u in (A+"?x=1",A.replace("xsightlabs.com","evil.example"),A.replace("04.577","fake"),A.replace("https","http"),A.replace("careers","internal")):
            self.assertFalse(w.allowed_url(u))
    def test_sitemap_known_and_duplicate(self):
        count,jobs=w.sitemap_jobs(sitemap(A,B,"https://xsightlabs.com/careers"))
        self.assertEqual(count,3);self.assertEqual(len(jobs),2)
        with self.assertRaises(ValueError):w.sitemap_jobs(sitemap(A,A))
    def test_parse_location_and_identity(self):
        row=w.parse_job(A,detail())
        self.assertEqual(row["requisition_id"],"04.577")
        self.assertEqual(row["locations"],["Givatayim, Israel"])
        self.assertEqual(row["description"],"C++ development")
        self.assertIsNone(w.parse_job(A,detail(country="US")))
        with self.assertRaises(ValueError):w.parse_job(A,detail(rid="08.770"))
    def test_known_ids_and_bounded_collect(self):
        calls=[]
        def read(url):
            calls.append(url)
            return sitemap(A,B) if url==w.SOURCE_URL else detail()
        report=w.collect(read,known_ids=["08.770"],limit=1)
        self.assertEqual(calls,[w.SOURCE_URL,A]);self.assertEqual(len(report["rows"]),1)
        self.assertFalse(report["complete_inventory"])
    def test_stop_after_429(self):
        calls=[]
        def read(url):
            calls.append(url)
            if url==w.SOURCE_URL:return sitemap(A,B)
            raise HTTPError(url,429,"Too Many Requests",{},None)
        report=w.collect(read)
        self.assertEqual(calls,[w.SOURCE_URL,A])
        self.assertFalse(report["rows"]);self.assertEqual(len(report["errors"]),1)

if __name__=="__main__":unittest.main()
