import json,tempfile,unittest
from pathlib import Path
from contextlib import closing
from urllib.error import HTTPError
import sqlite3
import priority_watch as w
import priority_feed as f
import dashboard as d
from aggregator import Store
from test_priority_mobileye import post
from test_priority_cato import job,body

class FeedTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.path=Path(folder.name)/"jobs.sqlite3";self.now=1800000000
        with closing(Store(self.path)) as s:
            w.initialize(s.db,self.now);f.register(s.db,self.now)
    def run_feed(self,company,read):
        return f.run(self.path,company,clock=lambda:self.now,read=read)
    def test_registry_and_mobileye_scope(self):
        rows=w.state(self.path)
        self.assertEqual(len(rows),20)
        self.assertEqual(sum(r["enabled"] for r in rows),4) # includes baseline NVIDIA
        self.assertIsNone(self.run_feed("mobileye",lambda _:self.fail("too early")))
        self.now+=60
        payload=json.dumps([post(1),post(2),post(3,"US","Boston, United States")]).encode()
        self.assertEqual(self.run_feed("mobileye",lambda _:payload),2)
        snap=d.load_snapshot(self.path,geo=d.GEO_ISRAEL)
        self.assertEqual(snap.filtered_unique,2)
        self.assertTrue(all(r["source_key"]=="mobileye_priority" for r in snap.rows))
        self.now+=f.INTERVAL
        self.assertEqual(self.run_feed("mobileye",lambda _:json.dumps([post(2)]).encode()),0)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,2)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("update priority_feed_receipts set sha=NULL");db.commit()
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,0)
    def test_shared_host_and_cato_query_identity(self):
        self.now+=300
        self.assertTrue(f.exact("cato",f.APPROVED["cato"][2],job()["absolute_url"],"123"))
        self.assertFalse(f.exact("cato",f.APPROVED["cato"][2],job()["absolute_url"]+"&evil=1","123"))
        self.assertEqual(self.run_feed("cato",lambda _:body(job())),1)
        self.assertIsNone(self.run_feed("astera",lambda _:self.fail("shared host not paced")))
        with closing(sqlite3.connect(self.path)) as db:
            actual=db.execute("select status from priority_watchers where company='astera'").fetchone()[0]
            self.assertIn("shared host",actual)
        self.assertEqual(d.load_snapshot(self.path,geo=d.GEO_ISRAEL).filtered_unique,1)
    def test_rate_limit_pauses_shared_host(self):
        self.now+=300
        def blocked(url):raise HTTPError(url,429,"Too Many Requests",{"Retry-After":"600"},None)
        self.assertEqual(self.run_feed("cato",blocked),0)
        rows={r["company"]:r for r in w.state(self.path)}
        self.assertEqual(rows["cato"]["enabled"],0)
        self.assertEqual(rows["astera"]["enabled"],0)
        self.assertEqual(rows["mobileye"]["enabled"],1)
        self.assertIn("Retry-After: 600",rows["cato"]["error"])
