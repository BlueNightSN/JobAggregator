import json
import unittest
import priority_cisco as c

BASE = "https://careers.cisco.com/global/en/"
CHILD = BASE+"sitemap1.xml"
JOB = BASE+"job/CISCISGLOBAL123EXTERNALENGLOBAL/Engineer-Israel"
OTHER = BASE+"job/CISCISGLOBAL456EXTERNALENGLOBAL/Engineer-USA"

def xml(tag,item,urls):
    return ('<'+tag+' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+
            ''.join(f"<{item}><loc>{u}</loc></{item}>" for u in urls)+
            f"</{tag}>").encode()

def job(**updates):
    j={"@type":"JobPosting","identifier":{"value":"123"},"title":"Engineer",
       "hiringOrganization":{"name":"Cisco"},"url":JOB,"description":"<p>Details</p>",
       "jobLocation":{"address":{"addressCountry":"IL","addressLocality":"Haifa"}},
       "datePosted":"2026-12-29"}
    j.update(updates)
    return ('<script type="application/ld+json">'+json.dumps(j)+'</script>').encode()

class CiscoTest(unittest.TestCase):
    def read(self,b=None):
        self.calls=[]
        data={c.SOURCE_URL:xml("sitemapindex","sitemap",[CHILD]),
              CHILD:xml("urlset","url",[JOB,OTHER]),JOB:b or job()}
        def read(url):
            self.calls.append(url)
            return data[url]
        return read
    def test_success(self):
        r=c.collect(self.read())
        self.assertEqual(r["accepted"],1)
        self.assertEqual(r["rows"][0]["locations"],["Haifa, Israel"])
        self.assertEqual(r["rows"][0]["description"],"Details")
        self.assertFalse(r["complete_inventory"])
        self.assertEqual(self.calls,[c.SOURCE_URL,CHILD,JOB])
    def test_known(self):
        self.assertEqual(c.collect(self.read(),known_ids=["123"])["accepted"],0)
        self.assertNotIn(JOB,self.calls)
    def test_identity(self):
        self.assertTrue(c.collect(self.read(job(identifier="999")))["errors"])
    def test_country(self):
        self.assertEqual(c.collect(self.read(job(jobLocation={"address":{"addressCountry":"US"}})))["accepted"],0)
    def test_remote(self):
        self.assertEqual(c.collect(self.read(job(jobLocationType="TELECOMMUTE")))["accepted"],0)
    def test_allowed(self):
        self.assertTrue(c.allowed_url(JOB))
        for url in (JOB+"?x=1", JOB+"#apply", "https://evil.com/"+JOB, BASE+"apply"):
            self.assertFalse(c.allowed_url(url))
    def test_transport(self):
        def read(url):
            if url == c.SOURCE_URL:
                raise PermissionError("429")
            self.fail("request after error")
        with self.assertRaises(PermissionError):
            c.collect(read)

if __name__=="__main__":
    unittest.main()
