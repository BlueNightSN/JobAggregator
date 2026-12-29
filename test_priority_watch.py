import json,sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
from urllib.error import HTTPError
import dashboard as d
import priority_watch as w
from aggregator import Store
from priority_nvidia import ROOT,SITEMAP

def url(i):return ROOT+f"/job/Israel-Yokneam/Engineer_JR{i}"
def sitemap(ids):
    return ("<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"+
            "".join(f"<url><loc>{url(i)}</loc></url>" for i in ids)+"</urlset>").encode()
def detail(i):
    obj={"@type":"JobPosting","identifier":{"value":f"JR{i}"},
         "hiringOrganization":{"name":"IL00 Mellanox Technologies, Ltd."},
         "jobLocation":{"address":{"addressCountry":"Israel","addressLocality":"Yokneam"}},
         "title":"Junior Software Engineer","description":"<p>C++ software development.</p>",
         "datePosted":"2026-12-29"}
    return ('<script type="application/ld+json">'+json.dumps(obj)+'</script>').encode()

class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"jobs.sqlite3";self.now=1800000000
        self.calls=[];self.ids=list(range(1,8))
    def read(self,u):
        self.calls.append(u)
        return sitemap(self.ids) if u==SITEMAP else detail(int(u.rsplit("JR",1)[1]))
    def run_watch(self,read=None):
        return w.run(self.path,clock=lambda:self.now,read=read or self.read,sleep=lambda _:None)
    def test_bounded_queue_and_dashboard_identity(self):
        self.assertEqual(self.run_watch(),5)
        self.assertEqual(len(self.calls),6)
        r=w.state(self.path)[0]
        self.assertEqual((r["collected"],r["pending"],r["added"]),(5,2,5))
        snap=d.load_snapshot(self.path,geo=d.GEO_ISRAEL)
        self.assertEqual(snap.filtered_unique,5)
        self.assertTrue(all(x["source_key"]==w.KEY for x in snap.rows))
        self.assertIsNone(self.run_watch())
        self.now+=w.INTERVAL;self.ids=[6,7]
        self.assertEqual(self.run_watch(),2)
        self.assertEqual(w.state(self.path)[0]["pending"],0)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,7)
        self.now+=w.INTERVAL
        self.assertEqual(self.run_watch(),0)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,7)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("select count(*) from listings").fetchone()[0],7)
            self.assertEqual(db.execute("select count(*) from observations").fetchone()[0],7)
    def test_receipt_scope_required(self):
        self.ids=[1];self.run_watch()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE priority_receipts SET body_sha256=NULL WHERE kind='detail'");db.commit()
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,0)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_UNKNOWN).filtered_unique,1)
    def test_access_limit_pauses_and_no_retry(self):
        def blocked(u):
            self.calls.append(u)
            raise HTTPError(u,429,"throttled",{},None)
        self.assertEqual(self.run_watch(blocked),0)
        self.assertEqual(w.state(self.path)[0]["enabled"],0)
        self.now+=w.INTERVAL*2
        self.assertIsNone(self.run_watch())
        self.assertEqual(self.calls,[SITEMAP])
    def test_invalid_detail_not_ingested(self):
        def bad(u):
            return sitemap([1]) if u==SITEMAP else b"<html>no listing</html>"
        self.assertEqual(self.run_watch(bad),0)
        self.assertEqual(w.state(self.path)[0]["held"],1)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,0)
    def test_uncertain_reservation_pauses(self):
        s=Store(self.path);w.initialize(s.db,self.now)
        with s.db:s.db.execute("INSERT INTO priority_receipts VALUES('old','nvidia',?,?,'sitemap','reserved',NULL,'')",(SITEMAP,self.now))
        s.close()
        self.assertIsNone(self.run_watch())
        self.assertEqual(self.calls,[])
        self.assertEqual(w.state(self.path)[0]["enabled"],0)
