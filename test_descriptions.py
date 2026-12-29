import json
import unittest

from aggregator import Store
from descriptions import backfill, cooling_down, pending_details
from israel_inventory import IsraelInventory, parse
from sources_live import Response


def job(i, text=""):
    return dict(public_slug=f"j{i}", title="Engineer", company="Example",
                countries=["IL"], location="Tel Aviv", work_mode="onsite", description=text)


def page(rows, total=None, offset=0):
    meta = dict(limit=100, offset=offset, total=len(rows) if total is None else total)
    return json.dumps(dict(data=rows, meta=meta)).encode()


class DescriptionTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.db = self.store.db
        rows = [job(1), job(2), dict(job(3), work_mode="remote")]
        IsraelInventory(self.store).accept(parse(page(rows)), "inventory", 1)

    def test_resume_and_fallback(self):
        calls = []
        def fake(db, url):
            calls.append(url)
            if url.endswith("/j2"):
                body = json.dumps(dict(data=job(2,"<p>Required</p><p>5+ years</p>"))).encode()
            else:
                body = page([job(1,"Full role"), job(2), job(3,"Remote"), job(4,"New")])
            return Response(url,200,body), "receipt"
        before = self.db.execute("SELECT job_id,raw_json FROM listings").fetchall()
        backfill(self.db,fake)
        backfill(self.db,fake)
        self.assertEqual(len(calls),2)
        self.assertIn("description_format=text",calls[0])
        self.assertEqual(before,self.db.execute("SELECT job_id,raw_json FROM listings").fetchall())
        self.assertEqual([r[0] for r in self.db.execute("SELECT description FROM listings ORDER BY listing_id")],
                         ["Full role","Required\n5+ years",""])

    def test_page_drift_stops_and_preserves_first_page(self):
        def fake(db, url):
            body = page([job(1,"Saved")]+[job(i) for i in range(10,109)],101)
            if "offset=100" in url:
                body = page([job(1,"Replacement")],101,100)
            return Response(url,200,body), "receipt"
        with self.assertRaisesRegex(ValueError,"drift"):
            backfill(self.db,fake)
        self.assertEqual(self.db.execute("SELECT description FROM listings WHERE listing_id='j1'").fetchone()[0],"Saved")

    def test_retry_after(self):
        self.db.execute("CREATE TABLE live_attempts(source_key,terminal_at,http_status,error)")
        self.db.execute("INSERT INTO live_attempts VALUES('freehire_global',100,429,'Retry-After: 120')")
        self.assertTrue(cooling_down(self.db,219))
        self.assertFalse(cooling_down(self.db,220))

    def test_quarantine_and_detail(self):
        def fake(db,url):
            changed = dict(job(1,"Wrong text"),title="Different title")
            body = json.dumps(dict(data=changed)).encode() if url.endswith("/j1") else page([changed,job(2,"Good")])
            return Response(url,200,body),url
        backfill(self.db,fake)
        self.assertEqual([r[0] for r in self.db.execute("SELECT description FROM listings ORDER BY listing_id")],
                         ["","Good",""])
        self.assertEqual(self.db.execute("SELECT count(*) FROM israel_description_conflicts WHERE reason='title'").fetchone()[0],2)

    def test_detail_only_no_replay(self):
        self.db.execute("CREATE TABLE live_attempts(endpoint)")
        calls = []
        def fake(db,url):
            calls.append(url)
            db.execute("INSERT INTO live_attempts VALUES(?)",(url,))
            db.commit()
            if url.endswith("/j1"):
                body = json.dumps(dict(data=dict(job(1,"Old posting"),closed_at="2026-01-01"))).encode()
                return Response(url,200,body),url
            return Response(url,404,b""),url
        pending_details(self.db,fake)
        pending_details(self.db,fake)
        self.assertEqual(len(calls),2)
        self.assertTrue(all("/api/v1/jobs/j" in url for url in calls))
        self.assertEqual([r[0] for r in self.db.execute("SELECT status FROM israel_descriptions ORDER BY listing_id")],
                         ["closed","missing"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM listings WHERE status='open' AND description=''").fetchone()[0],3)
