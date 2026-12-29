import json,unittest
from sources_live import *
def raw(x):return json.dumps(x).encode()
def f(i,countries=None,**kw):
    return {"public_slug":f"test-{i}","title":f"Role {i}","company":"Example","countries":countries if countries is not None else ["il"],"location":"Tel Aviv","apply_url":"https://freehire.me/api/v1/go/ignored","description":"<p>ignored</p>",**kw}
def fp(data,total=None,offset=0,**meta):
    return raw({"data":data,"meta":{"total":len(data) if total is None else total,"limit":100,"offset":offset,**meta}})
def r(i,loc="Worldwide",**kw):
    return {"id":i,"url":f"https://remotive.com/remote-jobs/software-dev/test-{i}","title":f"Role {i}","company_name":"Example","candidate_required_location":loc,**kw}
def rp(rows,total=None):return raw({"job-count":len(rows) if total is None else total,"jobs":rows})
class Tests(unittest.TestCase):
    def test_freehire_complete_and_attribution(self):
        p=parse_freehire(fp([f(1,["il","us"]),f(2)]))
        self.assertTrue(p.inventory.complete);self.assertIn("US",p.inventory.rows[0].location)
        self.assertEqual(p.inventory.rows[0].url,"https://freehire.me/jobs/test-1")
        self.assertEqual(p.inventory.rows[0].employer_key,"");self.assertFalse(FREEHIRE_SOURCE["authoritative_snapshot"])
    def test_freehire_global_foreign_unknown_retained(self):
        p=parse_freehire(fp([f(1,["gb"]),f(2,[]),f(3)]))
        self.assertEqual(len(p.inventory.rows),3);self.assertTrue(p.inventory.complete);self.assertIsNone(p.next_offset)
    def test_freehire_100_exact(self):
        self.assertTrue(parse_freehire(fp([f(i) for i in range(100)])).inventory.complete)
    def test_freehire_pagination_and_resume(self):
        a=parse_freehire(fp([f(i) for i in range(100)],101));b=parse_freehire(fp([f(100)],101,100),100)
        self.assertEqual(a.next_offset,100);self.assertFalse(a.inventory.complete);self.assertFalse(b.inventory.complete)
        self.assertTrue(assemble_freehire_pages((a,b)).complete)
    def test_freehire_noncontiguous_and_duplicate(self):
        a=parse_freehire(fp([f(i) for i in range(100)],101));b=parse_freehire(fp([f(0)],101,100),100)
        self.assertFalse(assemble_freehire_pages((a,b)).complete);self.assertEqual(len(assemble_freehire_pages((a,b)).rows),99)
        self.assertFalse(assemble_freehire_pages((b,)).complete)
    def test_freehire_drift(self):
        a=parse_freehire(fp([f(i) for i in range(100)],101));b=parse_freehire(fp([f(100),f(101)],102,100),100)
        self.assertFalse(assemble_freehire_pages((a,b)).complete)
    def test_freehire_cap(self):
        p=parse_freehire(fp([f(i) for i in range(100)],10001,9900),9900)
        self.assertFalse(p.inventory.complete);self.assertIsNone(p.next_offset)
        with self.assertRaises(ValueError):freehire_url(10000)
    def test_freehire_bad_meta(self):
        for x in (fp([f(1)],100),fp([f(1)],ignored_params=["countries"]),fp([f(1)],total_is_lower_bound=True),fp([f(1)],offset=1)):
            self.assertFalse(parse_freehire(x).inventory.complete)
    def test_freehire_invalid_and_duplicate(self):
        x=parse_freehire(fp([f(1),f(1),f(2)]));self.assertEqual(len(x.inventory.rows),1);self.assertFalse(x.inventory.complete)
        self.assertFalse(parse_freehire(fp([{"company":"x"}])).inventory.complete)
        self.assertFalse(parse_freehire(b'{"data":[],"meta":{"total":0,"total":1}}').inventory.complete)
    def test_freehire_zero(self):self.assertTrue(parse_freehire(fp([])).inventory.complete)
    def test_remotive_country_and_credit(self):
        x=parse_remotive(rp([r(1,"Worldwide"),r(2,"US"),r(3,"Israel")]))
        self.assertTrue(x.complete);self.assertEqual(len(x.rows),3);self.assertEqual(x.rows[1].location,"US")
        self.assertFalse(REMOTIVE_SOURCE["authoritative_snapshot"]);self.assertIn("24h",REMOTIVE_SOURCE["label"])
    def test_remotive_counts_dupes(self):
        self.assertFalse(parse_remotive(rp([r(1)],2)).complete)
        self.assertEqual(parse_remotive(rp([r(1),r(1),r(2)])).rows[0].listing_id,"2")
        self.assertFalse(parse_remotive(rp([dict(r(1),url="https://evil.example/job-1")])).complete)
    def test_remotive_zero(self):self.assertTrue(parse_remotive(rp([])).complete)
    def test_one_call(self):
        calls=[];gate=[]
        def fetch(url):calls.append(url);return Response(url,200,fp([f(1)]))
        a=FreeHireAdapter(fetch,lambda url:gate.append(url) or True)
        self.assertTrue(a.collect().complete);self.assertFalse(a.collect().complete)
        self.assertEqual(calls,["https://freehire.me/api/v1/jobs/search?limit=100&offset=0"]);self.assertEqual(gate,calls)
    def test_denied_uncertain_wrong_response_no_replay(self):
        calls=[]
        def fetch(url):calls.append(url);return Response("https://evil.example",200,rp([r(1)]))
        denied=RemotiveAdapter(fetch,lambda _:False)
        self.assertFalse(denied.collect().complete);self.assertFalse(denied.collect().complete);self.assertEqual(calls,[])
        bad=RemotiveAdapter(fetch,lambda _:True)
        self.assertFalse(bad.collect().complete);self.assertFalse(bad.collect().complete);self.assertEqual(calls,[REMOTIVE_URL])
    def test_rate_error(self):
        a=RemotiveAdapter(lambda url:Response(url,429,b"not JSON"),lambda _:True)
        self.assertIn("429",a.collect().error);self.assertIn("no replay",a.collect().error)
if __name__=="__main__":unittest.main()
