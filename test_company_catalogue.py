import json,socket,unittest
from unittest.mock import Mock
from aggregator import Store
from company_catalogue import *
from company_collect import collect_page
def deny(*a,**k):raise AssertionError("network denied")
socket.getaddrinfo=socket.socket.connect=socket.socket.connect_ex=deny
def raw(rows,total=None,offset=0):
    return json.dumps({"data":rows,"meta":{"total":len(rows) if total is None else total,"offset":offset,"limit":100}}).encode()
def co(slug,hq="IL",jobs=2):
    return {"slug":slug,"name":"Example "+slug,"website":"https://example.com","hq_country":hq,"job_count":jobs}
def job(i,slug,location="Germany"):
    return {"public_slug":"job-"+str(i),"company":"Example "+slug,"company_slug":slug,"title":"Role "+str(i),"location":location,"countries":["DE"]}
class Resp:
    def __init__(self,url,body):self.url=url;self.body=body;self.status=200
    def geturl(self):return self.url
    def read(self,n):return self.body
    def __enter__(self):return self
    def __exit__(self,*a):pass
class T(unittest.TestCase):
    def setUp(self):self.s=Store(":memory:");self.c=Catalogue(self.s)
    def tearDown(self):self.s.close()
    def test_discovery_union_distinct_evidence(self):
        h=parse_discovery(raw([co("a","US"),co("b","IL")]),"hiring_il")
        self.c.accept("hiring_il",h,"r1",now=1)
        q=parse_discovery(raw([co("b"),co("c")]),"hq_il")
        self.c.accept("hq_il",q,"r2",now=2)
        self.assertEqual(self.c.eligible(),("a","b","c"))
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM company_catalog").fetchone()[0],3)
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM company_evidence").fetchone()[0],4)
    def test_no_hq_inference_for_remote_hiring(self):
        self.c.accept("hiring_il",parse_discovery(raw([co("a","US")]),"hiring_il"),"r1")
        self.assertEqual(self.c.eligible(),("a",))
        self.assertEqual(self.c.plan("jobs",("a",))[2],jobs_url(("a",)))
        self.assertEqual(self.s.db.execute("SELECT israel_status FROM company_catalog WHERE slug='a'").fetchone()[0],"candidate")
    def test_exact_routes(self):
        self.assertEqual(discovery_url("hq_il"),"https://freehire.me/api/v1/companies?hq_country=IL&limit=100&offset=0")
        self.assertEqual(discovery_url("hiring_il"),"https://freehire.me/api/v1/companies?countries=IL&limit=100&offset=0")
        self.assertEqual(jobs_url(("b","a")),"https://freehire.me/api/v1/jobs/search?company_slug=a&company_slug=b&limit=100&offset=0&sort=created_at&order=asc")
    def test_progress_and_no_replay(self):
        a=parse_discovery(raw([co(str(i)) for i in range(100)],101),"hq_il")
        r=self.c.accept("hq_il",a,"r1",now=1)
        self.assertEqual(r["next_offset"],100)
        with self.assertRaises(ValueError):self.c.accept("hq_il",a,"r1")
        b=parse_discovery(raw([co("last")],101,100),"hq_il",100)
        self.assertEqual(self.c.accept("hq_il",b,"r2")["status"],"complete")
    def test_group_all_geographies_and_scope(self):
        self.c.accept("hq_il",parse_discovery(raw([co("a"),co("b")]),"hq_il"),"r1")
        p=parse_jobs(raw([job(1,"a","Germany"),job(2,"b","Israel")]),("a","b"))
        self.assertEqual(self.c.accept("jobs",p,"r2",slugs=("a","b"))["status"],"complete")
        self.assertEqual(self.s.stats()["open_listings"],2)
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM company_listing_scope").fetchone()[0],2)
        self.assertIn("Germany",repr(self.s.listings()))
    def test_unbound_slug_held(self):
        self.c.accept("hq_il",parse_discovery(raw([co("a")]),"hq_il"),"r1")
        p=parse_jobs(raw([job(1,"unrelated")]),("a",))
        self.assertFalse(p.valid)
        self.assertEqual(self.c.accept("jobs",p,"r2",slugs=("a",))["status"],"held")
        self.assertEqual(self.s.stats()["open_listings"],0)
    def test_total_drift_held(self):
        p=parse_discovery(raw([co(str(i)) for i in range(100)],101),"hq_il")
        self.c.accept("hq_il",p,"r1")
        p=parse_discovery(raw([co("new"),co("other")],102,100),"hq_il",100)
        self.assertEqual(self.c.accept("hq_il",p,"r2")["status"],"held")
    def test_atomic_failure(self):
        self.c.accept("hq_il",parse_discovery(raw([co("a")]),"hq_il"),"r1")
        self.s.db.execute("CREATE TRIGGER fail_scope BEFORE INSERT ON company_listing_scope BEGIN SELECT RAISE(ABORT,'fixture'); END;")
        with self.assertRaises(Exception):self.c.accept("jobs",parse_jobs(raw([job(1,"a")]),("a",)),"r2",slugs=("a",))
        self.assertEqual(self.s.stats()["open_listings"],0)
        self.assertIsNone(self.c.state(group_key(("a",))))
    def test_live_mock_exact_page_and_shared_pacing(self):
        opener=Mock();opener.open.return_value=Resp(discovery_url("hiring_il"),raw([co("a","US")]))
        r=collect_page(self.s,"hiring_il",clock=lambda:1000.,opener_factory=lambda:opener)
        self.assertEqual(r["status"],"complete");self.assertEqual(opener.open.call_count,1)
        opener.open.return_value=Resp(discovery_url("hq_il"),raw([co("a")]))
        held=collect_page(self.s,"hq_il",clock=lambda:1000.2,opener_factory=lambda:opener)
        self.assertEqual(held["status"],"held");self.assertEqual(opener.open.call_count,1)
        ok=collect_page(self.s,"hq_il",clock=lambda:1001.2,opener_factory=lambda:opener)
        self.assertEqual(ok["status"],"complete");self.assertEqual(opener.open.call_count,2)
        self.assertEqual(self.c.eligible(),("a",))
    def test_structural_failure_reason_and_safe_metadata(self):
        for body,code in [
            (b'not json',"body_encoding_or_json"),
            (b'{"data":[],"meta":{},"meta":{}}',"duplicate_json_key"),
            (b'{"error":"not retained raw text"}',"provider_error_field"),
            (b'{"data":[]}',"missing_shape"),
            (raw([],0,100),"pagination_contract"),
            (raw([],1,0),"page_count_mismatch")]:
            p=parse_jobs(body,("a",))
            self.assertFalse(p.valid);self.assertEqual(p.diagnostic["code"],code)
            self.assertNotIn("not retained raw text",repr(p.diagnostic))
    def test_bad_envelope_preserves_expected_total_and_diagnostics(self):
        self.c.accept("hq_il",parse_discovery(raw([co("a")]),"hq_il"),"r1")
        a=parse_jobs(raw([job(i,"a") for i in range(100)],101),("a",))
        self.c.accept("jobs",a,"r2",slugs=("a",))
        b=parse_jobs(b'{"message":"opaque"}',("a",),100)
        result=self.c.accept("jobs",b,"r3",slugs=("a",))
        self.assertEqual((result["status"],result["received"],result["advertised_total"]),("held",100,101))
        self.assertEqual(self.s.db.execute("SELECT advertised_total FROM company_pages WHERE receipt_id='r3'").fetchone()[0],None)
        diag=json.loads(self.s.db.execute("SELECT diagnostic_json FROM company_page_diagnostics WHERE receipt_id='r3'").fetchone()[0])
        self.assertEqual(diag["code"],"missing_shape")
if __name__=="__main__":unittest.main()



