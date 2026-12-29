import json
import unittest
from priority_nvidia import ROOT,SITEMAP,pilot,parse_job,sitemap_urls

URL=ROOT+"/job/Israel-Yokneam/Test-Engineer_JR123-1"
FOREIGN=ROOT+"/job/US-CA-Remote/Engineer_JR124"
XML=('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
     f'<url><loc>{URL}</loc></url><url><loc>{FOREIGN}</loc></url></urlset>').encode()

def detail(**overrides):
    row={"@type":"JobPosting","identifier":{"value":"JR123"},
         "hiringOrganization":{"name":"NVIDIA Corporation"},
         "jobLocation":{"address":{"addressCountry":"Israel","addressLocality":"Yokneam"}},
         "title":"Test Engineer","description":"<p>Full description</p><li>C++</li>",
         "datePosted":"2026-12-29",**overrides}
    return ('<script type="application/ld+json">'+json.dumps(row)+'</script>').encode()

class NvidiaPilotTests(unittest.TestCase):
    def test_metadata(self):
        self.assertEqual(sitemap_urls(XML),([URL,FOREIGN],[URL]))
        row=parse_job(URL,detail())
        self.assertEqual(row["requisition_id"],"JR123")
        self.assertEqual(row["description"],"Full description\nC++")
        self.assertEqual(row["locations"],["Yokneam"])
        subsidiary=parse_job(URL,detail(hiringOrganization={"name":"IL00 Mellanox Technologies, Ltd."}))
        self.assertEqual(subsidiary["legal_employer"],"IL00 Mellanox Technologies, Ltd.")
    def test_invalid_identity_scope_and_empty_description(self):
        for change in ({"identifier":{"value":"JR124"}},{"hiringOrganization":{"name":"Other"}},
                       {"jobLocation":{"address":{"addressCountry":"US","addressLocality":"Israel"}}},
                       {"description":""}):
            with self.assertRaises(ValueError):parse_job(URL,detail(**change))
    def test_exact_host_and_duplicates(self):
        with self.assertRaises(ValueError):sitemap_urls(XML.replace(b"nvidia.wd5.myworkdayjobs.com",b"other.example"))
        with self.assertRaises(ValueError):sitemap_urls(XML.replace(FOREIGN.encode(),URL.encode()))
    def test_pilot_scope_and_single_pass(self):
        calls=[];waits=[]
        def read(url):
            calls.append(url);return XML if url==SITEMAP else detail()
        result=pilot(1,read,waits.append)
        self.assertEqual(calls,[SITEMAP,URL]);self.assertEqual(waits,[2.0])
        self.assertEqual(result["parsed"],1);self.assertFalse(result["complete_inventory"])
    def test_no_retry(self):
        calls=[]
        def read(url):
            calls.append(url)
            if url==SITEMAP:return XML
            raise RuntimeError("unavailable")
        result=pilot(5,read,lambda _:None)
        self.assertEqual(calls,[SITEMAP,URL]);self.assertEqual(result["parsed"],0)
        self.assertEqual(len(result["errors"]),1)
