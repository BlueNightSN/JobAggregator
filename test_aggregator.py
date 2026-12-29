import json,sqlite3,tempfile,unittest
from pathlib import Path
from aggregator import Listing,Inventory,Store,JsonAdapter,canonical_url,main
def source(key,authority=True):return {"key":key,"label":key,"kind":"json","authoritative_snapshot":authority}
def row(id,url=None,req="",title="Job"):
    return Listing(id,"Example",title,url or "https://example.com/jobs/"+id,"Anywhere","example" if req else "",req)
def complete(*rows):return Inventory(tuple(rows),True,len(rows))
class AggregatorTest(unittest.TestCase):
    def setUp(self):self.s=Store(":memory:")
    def tearDown(self):self.s.close()
    def test_exact_url_dedupe(self):
        self.s.ingest(source("a"),complete(row("1")))
        self.s.ingest(source("b"),complete(row("other","https://EXAMPLE.com/jobs/1?utm_source=abc#top")))
        self.assertEqual(self.s.stats()["open_listings"],2)
        self.assertEqual(self.s.stats()["unique_open_jobs"],1)
    def test_req_id_dedupe_across_urls(self):
        self.s.ingest(source("a"),complete(row("1",req="R1")))
        self.s.ingest(source("b"),complete(row("different","https://example.net/posting/2",req="R1")))
        self.assertEqual(self.s.stats()["unique_open_jobs"],1)
    def test_uncertain_title_no_merge(self):
        self.s.ingest(source("a"),complete(row("1")))
        self.s.ingest(source("b"),complete(row("2")))
        self.assertEqual(self.s.stats()["unique_open_jobs"],2)
    def test_conflicting_requisition_same_url(self):
        self.s.ingest(source("a"),complete(row("1",req="R1")))
        self.s.ingest(source("b"),complete(row("b","https://example.com/jobs/1",req="R2")))
        self.assertEqual(self.s.stats()["unique_open_jobs"],2)
        self.s.ingest(source("c"),complete(row("c","https://example.com/jobs/1")))
        self.assertEqual(self.s.stats()["unique_open_jobs"],3) # ambiguous exact URL
    def test_source_id_reuse_exact_conflict(self):
        self.s.ingest(source("a"),complete(row("1",req="R1")))
        first=self.s.listings()[0]["job_id"]
        self.s.ingest(source("a"),complete(row("1",req="R2")))
        self.assertNotEqual(first,self.s.listings()[0]["job_id"])
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM observations").fetchone()[0],2)
    def test_partial_does_not_close(self):
        self.s.ingest(source("a"),complete(row("1"),row("2")))
        run=self.s.ingest(source("a"),Inventory((row("1"),),False,2))
        self.assertEqual(run["status"],"partial")
        self.assertEqual(self.s.stats()["open_listings"],2)
    def test_complete_missing_source_only(self):
        self.s.ingest(source("a"),complete(row("1"),row("2")))
        self.s.ingest(source("b"),complete(row("b","https://example.com/jobs/2")))
        self.s.ingest(source("a"),complete(row("1")))
        self.assertEqual(self.s.stats()["not_listed"],1)
        self.assertEqual(self.s.stats()["unique_open_jobs"],2)
    def test_authoritative_empty_and_reopen(self):
        self.s.ingest(source("a"),complete(row("1")))
        job=self.s.listings()[0]["job_id"]
        self.s.ingest(source("a"),complete())
        self.assertEqual(self.s.stats()["open_listings"],0)
        self.s.ingest(source("a"),complete(row("1")))
        self.assertEqual(self.s.listings()[0]["job_id"],job)
    def test_non_authoritative_complete_shape_no_close(self):
        self.s.ingest(source("a",False),complete(row("1")))
        run=self.s.ingest(source("a",False),complete())
        self.assertEqual(run["status"],"partial")
        self.assertEqual(self.s.stats()["open_listings"],1)
    def test_duplicate_id_no_close(self):
        self.s.ingest(source("a"),complete(row("1"),row("2")))
        run=self.s.ingest(source("a"),complete(row("1"),row("1")))
        self.assertEqual(run["status"],"partial")
        self.assertEqual(self.s.stats()["open_listings"],2)
    def test_unknown_query_identity_preserved(self):
        self.assertNotEqual(canonical_url("https://example.com/jobs?id=1"),canonical_url("https://example.com/jobs?id=2"))
        self.assertEqual(canonical_url("https://EXAMPLE.com:443/job?x=1&utm_medium=q#x"),"https://example.com/job?x=1")
    def test_append_history(self):
        self.s.ingest(source("a"),complete(row("1",title="Old")))
        self.s.ingest(source("a"),complete(row("1",title="New")))
        history=[json.loads(r[0])["title"] for r in self.s.db.execute("SELECT raw_json FROM observations ORDER BY rowid")]
        self.assertEqual(history,["Old","New"]);self.assertEqual(self.s.listings()[0]["title"],"New")
    def test_source_policy_not_silently_changed(self):
        self.s.ingest(source("a",False),complete(row("1")))
        with self.assertRaises(ValueError):self.s.ingest(source("a",True),complete())
        self.assertEqual(self.s.stats()["open_listings"],1)
    def test_malformed_row_partial(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"x.json"
            p.write_text(json.dumps({"terminal":True,"advertised_total":2,"rows":[{"listing_id":"x","employer":"X","title":"T","url":"https://example.net/x"},{"title":"bad"}]}))
            inv=JsonAdapter(p).collect()
            self.assertEqual(len(inv.rows),1);self.assertFalse(inv.complete)
    def test_cli_fixture(self):
        with tempfile.TemporaryDirectory() as t:
            db=Path(t)/"fresh.sqlite3";config=Path(__file__).parent/"sources.json"
            self.assertEqual(main(["--db",str(db),"run","--config",str(config)]),0)
            s=Store(db)
            try:self.assertEqual(s.stats()["unique_open_jobs"],4)
            finally:s.close()
if __name__=="__main__":unittest.main()
