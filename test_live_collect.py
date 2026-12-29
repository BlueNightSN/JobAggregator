import json,socket,unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from aggregator import Store
import live_collect as live
def no_network(*a,**k):raise AssertionError("network denied")
socket.getaddrinfo=socket.socket.connect=socket.socket.connect_ex=no_network
class FakeResponse:
    def __init__(self,url,body,status=200):self.url=url;self.body=body;self.status=status
    def geturl(self):return self.url
    def read(self,n):return self.body[:n]
    def __enter__(self):return self
    def __exit__(self,*a):pass
def remotive_body():
    return json.dumps({"job-count":1,"jobs":[{"id":123,"company_name":"Fixture Co","title":"Engineer","candidate_required_location":"Worldwide","url":"https://remotive.com/remote-jobs/software-dev/engineer-123"}]}).encode()
class LiveTest(unittest.TestCase):
    def setUp(self):self.s=Store(":memory:");self.clock=lambda:1234567.;self.opener=Mock()
    def tearDown(self):self.s.close()
    def test_complete_provider_partial_employer_authority(self):
        self.opener.open.return_value=FakeResponse(live.REMOTIVE_URL,remotive_body())
        r=live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        self.assertEqual(r["status"],"complete");self.assertTrue(r["provider_scope_complete"])
        self.assertFalse(r["employer_current_verified"]);self.assertEqual(self.s.stats()["open_listings"],1)
        self.assertEqual(self.s.db.execute("SELECT state,http_status FROM live_attempts").fetchone()[:],("received",200))
        self.assertEqual(self.opener.open.call_count,1)
        request=self.opener.open.call_args.args[0];self.assertEqual(request.full_url,live.REMOTIVE_URL);self.assertEqual(request.get_method(),"GET")
    def test_rate_gate_does_not_repeat(self):
        self.opener.open.return_value=FakeResponse(live.REMOTIVE_URL,remotive_body())
        live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        result=live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        self.assertIsNone(result["attempt_id"]);self.assertEqual(self.opener.open.call_count,1)
        self.assertEqual(self.s.stats()["open_listings"],1)
    def test_uncertain_never_replays(self):
        self.opener.open.side_effect=TimeoutError("fixture")
        live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        result=live.collect_one(self.s,"remotive",clock=lambda:self.clock()+86401,opener_factory=lambda:self.opener)
        self.assertIsNone(result["attempt_id"]);self.assertEqual(self.opener.open.call_count,1)
        self.assertEqual(self.s.db.execute("SELECT state FROM live_attempts").fetchone()[0],"uncertain")
    def test_redirect_http_error_terminal(self):
        self.opener.open.side_effect=HTTPError(live.REMOTIVE_URL,302,"redirect",{},None)
        result=live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        self.assertEqual(result["status"],"partial");self.assertEqual(self.opener.open.call_count,1)
        self.assertEqual(self.s.db.execute("SELECT state,http_status FROM live_attempts").fetchone()[:],("http_error",302))
        self.assertIsNone(live.NoRedirect().redirect_request(None,None,302,"",{},"https://elsewhere.example"))
    def test_different_response_route_uncertain(self):
        self.opener.open.return_value=FakeResponse("https://example.net/",remotive_body())
        r=live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        self.assertEqual(r["status"],"partial");self.assertEqual(self.s.db.execute("SELECT state FROM live_attempts").fetchone()[0],"uncertain")
    def test_freehire_global_first_page_partial_no_filter(self):
        url=live.freehire_url(0)
        rows=[{"public_slug":"fixture-"+str(i),"company":"Fixture","title":"Role","countries":["US"],"location":"Remote"} for i in range(100)]
        body=json.dumps({"data":rows,"meta":{"total":200,"limit":100,"offset":0}}).encode()
        self.opener.open.return_value=FakeResponse(url,body)
        result=live.collect_one(self.s,"freehire",clock=self.clock,opener_factory=lambda:self.opener)
        self.assertEqual(result["status"],"partial");self.assertEqual(result["observed"],100)
        self.assertEqual(result["advertised_total"],200);self.assertEqual(self.opener.open.call_count,1)
        self.assertEqual(self.opener.open.call_args.args[0].full_url,"https://freehire.me/api/v1/jobs/search?limit=100&offset=0")
        self.assertIn("US",self.s.listings()[0]["location"])
    def test_provider_complete_never_marks_absent(self):
        self.opener.open.return_value=FakeResponse(live.REMOTIVE_URL,remotive_body())
        live.collect_one(self.s,"remotive",clock=self.clock,opener_factory=lambda:self.opener)
        self.opener.open.return_value=FakeResponse(live.REMOTIVE_URL,b'{"job-count":0,"jobs":[]}')
        result=live.collect_one(self.s,"remotive",clock=lambda:self.clock()+61,opener_factory=lambda:self.opener)
        self.assertEqual(result["status"],"complete");self.assertEqual(self.s.stats()["open_listings"],1)
    def test_exact_gate_no_wrong_url(self):
        permit=live.LivePermit(self.s.db,"fixture",live.REMOTIVE_URL,clock=self.clock,opener_factory=lambda:self.opener)
        self.assertFalse(permit.reserve("https://example.net"));self.assertTrue(permit.reserve(live.REMOTIVE_URL))
        with self.assertRaises(ValueError):permit.transport("https://example.net")
        self.opener.open.assert_not_called()
if __name__=="__main__":unittest.main()

