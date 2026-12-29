from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dashboard
import incremental as inc
from aggregator import Store
from israel_inventory import IsraelInventory, parse
from sources_live import Response
from test_descriptions import job, page


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)/"jobs.sqlite3"
        self.now = 1800000000
        with closing(Store(self.path)) as store:
            IsraelInventory(store).accept(parse(page([job(1)])),"baseline",self.now-1800)
            store.db.execute("""CREATE TABLE live_attempts(id TEXT PRIMARY KEY,endpoint TEXT,
                source_key TEXT,state TEXT,http_status INTEGER,terminal_at REAL,body_sha256 TEXT)""")
            store.db.commit()
        self.requests = []

    def item(self,i,age=60,**changes):
        stamp = datetime.fromtimestamp(self.now-age,timezone.utc).isoformat()
        return dict(job(i,"Full description"),created_at=stamp,**changes)

    def request(self,db,url):
        self.requests.append(url)
        receipt = str(len(self.requests))
        with db:
            db.execute("INSERT INTO live_attempts VALUES(?,?,'freehire_global','received',200,?,?)",
                       (receipt,url,self.now,"a"*64))
        body = self.body
        if "/api/v1/jobs/" in url:
            import json
            body = json.dumps(dict(data=dict(job(int(url.rsplit("/j",1)[1])),closed_at=None))).encode()
        return Response(url,200,body),receipt

    def run_fetch(self):
        return inc.run(self.path,True,lambda:self.now,self.request)

    def test_new_only_and_dashboard_receipt(self):
        self.body = page([self.item(1), self.item(2), self.item(3,work_mode="remote"),
                          self.item(4,location="Chicago, IL"), self.item(5,closed_at="2026-01-01"),
                          self.item(6,age=6000)])
        self.assertEqual(self.run_fetch(),1)
        self.assertEqual(self.requests,[inc.endpoint(0,1),"https://freehire.me/api/v1/jobs/j1",
                                        "https://freehire.me/api/v1/jobs/j2"])
        self.assertEqual(self.run_fetch(),0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT listing_id,description,status FROM listings ORDER BY listing_id").fetchall(),
                             [("j1","","open"),("j2","Full description","open")])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0],2)
        snapshot = dashboard.load_snapshot(self.path,geo=dashboard.GEO_ISRAEL)
        self.assertEqual(snapshot.filtered_unique,1)
        self.assertTrue(snapshot.rows[0]["url"].endswith("/j2"))

    def test_specialization_filter_and_historical_receipt(self):
        from urllib.parse import parse_qs, urlsplit
        current = inc.endpoint(0,1)
        old = inc.endpoint(0,1,filtered=False)
        scope = "israel_incremental:" + "a"*32
        params = parse_qs(urlsplit(current).query)
        self.assertEqual(params["category_exclude"], [",".join(inc.CATEGORY_EXCLUDE)])
        self.assertIn("sales",inc.CATEGORY_EXCLUDE)
        self.assertIn("it_support",inc.CATEGORY_EXCLUDE)
        self.assertNotIn("architecture",inc.CATEGORY_EXCLUDE)
        self.assertNotIn("security",inc.CATEGORY_EXCLUDE)
        self.assertTrue(dashboard.exact_il_endpoint(current,0,scope))
        self.assertTrue(dashboard.exact_il_endpoint(old,0,scope))
        self.assertFalse(dashboard.exact_il_endpoint(current+"&category=backend",0,scope))
        self.body = page([self.item(2,category=None),self.item(3,category="architecture")])
        self.assertEqual(self.run_fetch(),2)
        self.assertEqual(self.requests[0],current)
        with closing(sqlite3.connect(self.path)) as db:
            saved = db.execute("SELECT listing_id, json_extract(geography_json,'$.provider_category') FROM israel_listing_scope WHERE listing_id IN ('j2','j3') ORDER BY listing_id").fetchall()
            self.assertEqual(saved,[("j2",None),("j3","architecture")])

    def test_provider_exclusion_drift_rejects_page_without_data_loss(self):
        self.body = page([self.item(2,category="security"),self.item(3,category="sales")])
        with self.assertRaisesRegex(ValueError,"excluded specialization"):
            self.run_fetch()
        self.assertIsNone(inc.state(self.path)["watermark"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM listings").fetchone()[0],1)

    def test_partial_overlap_preserves_watermark(self):
        self.body = page([self.item(2)])
        self.run_fetch()
        self.now += 120
        self.body = page([self.item(i) for i in range(10,110)],101)
        def overlap(db,url):
            if "offset=100" in url:
                self.body = page([self.item(10)],101,100)
            return self.request(db,url)
        with self.assertRaisesRegex(ValueError,"overlap"):
            inc.run(self.path,True,lambda:self.now,overlap)
        self.assertEqual(inc.state(self.path)["watermark"],self.now-120)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM listings").fetchone()[0],2)

    def test_schedule_intervals_and_no_overlap(self):
        schedule = inc.Schedule(self.path,lambda:self.now,lambda path,manual:self.run_fetch())
        self.body = page([self.item(2)])
        self.assertFalse(schedule.start())
        for invalid in (0,1441,1.5,True):
            with self.assertRaises(ValueError):
                inc.configure(self.path,True,invalid,self.now)
        inc.configure(self.path,True,30,self.now)
        self.assertEqual(inc.state(self.path)["due"],self.now+1800)
        inc.configure(self.path,True,5,self.now)
        self.now += 299
        self.assertFalse(schedule.start())
        self.now += 1
        with patch("threading.Thread") as thread:
            self.assertTrue(schedule.start())
            self.assertFalse(schedule.start(True))
            thread.call_args.kwargs["target"]()
            self.assertFalse(schedule.start())
        self.assertEqual(len(self.requests),3)
        inc.configure(self.path,False,5,self.now)
        self.now += 3600
        self.assertFalse(schedule.start())

    def test_throttle_stops_and_schedules_no_immediate_retry(self):
        inc.configure(self.path,True,30,self.now)
        def limited(db,url):
            raise RuntimeError("HTTP 429, stopped")
        with self.assertRaisesRegex(RuntimeError,"429"):
            inc.run(self.path,True,lambda:self.now,limited)
        current = inc.state(self.path)
        self.assertIsNone(current["watermark"])
        self.assertEqual(current["due"],self.now+1800)
        self.assertIn("429",current["status"])

    def test_lock_and_two_page_boundary(self):
        with inc.process_lock(self.path.parent/"israel-collect.lock"):
            with self.assertRaisesRegex(RuntimeError,"already running"):
                self.run_fetch()
        self.assertEqual(self.requests,[])
        self.body = page([self.item(i,work_mode="remote") for i in range(10,110)],201)
        def request(db,url):
            if "offset=100" in url:
                self.body = page([self.item(2),self.item(3,age=6000)]+
                                 [self.item(i,age=6000) for i in range(110,208)],201,100)
            return self.request(db,url)
        self.assertEqual(inc.run(self.path,True,lambda:self.now,request),1)
        self.assertEqual(self.requests[:2],[inc.endpoint(0,1),inc.endpoint(100,1)])
        self.assertEqual(inc.state(self.path)["watermark"],self.now)
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_ISRAEL).filtered_unique,1)

    def test_page_limit_does_not_commit_partial_inventory(self):
        def request(db,url):
            offset = len(self.requests)*100
            self.body = page([self.item(i) for i in range(offset+10,offset+110)],501,offset)
            return self.request(db,url)
        with self.assertRaisesRegex(ValueError,"Page limit"):
            inc.run(self.path,True,lambda:self.now,request)
        self.assertEqual(len(self.requests),inc.MAX_PAGES)
        self.assertIsNone(inc.state(self.path)["watermark"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM listings").fetchone()[0],1)
