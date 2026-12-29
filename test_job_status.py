from contextlib import closing
from functools import partial
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
from urllib.error import HTTPError

from aggregator import Store
import dashboard
import descriptions
import incremental
from israel_inventory import IsraelInventory, parse
import job_status
from sources_live import Response
from test_descriptions import job, page


class JobStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)/"jobs.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.now = 1800000000
        self.calls = []
        self.closed_at = "2026-12-20T13:00:00Z"
        self.item = dict(job(1),closed_at=self.closed_at)
        self.seed([job(1)])

    def seed(self,rows):
        inventory = IsraelInventory(self.store)
        inventory.accept(parse(page(rows),full=True),"baseline",self.now-200)
        with self.db:
            self.db.execute("""CREATE TABLE live_attempts(id TEXT PRIMARY KEY,endpoint TEXT,source_key TEXT,
                state TEXT,http_status INTEGER,terminal_at REAL,body_sha256 TEXT)""")
            self.db.execute("INSERT INTO live_attempts VALUES('baseline',?,'freehire_global','received',200,?,?)",
                            (self.db.execute("SELECT endpoint FROM israel_pages").fetchone()[0],self.now-200,"a"*64))

    def request(self,db,url):
        self.calls.append(url)
        receipt = str(len(self.calls))
        if "/agent/" in url:
            body = page([])
        else:
            body = json.dumps(dict(data=self.item)).encode()
        with db:
            db.execute("INSERT INTO live_attempts VALUES(?,?,'freehire_global','received',200,?,?)",
                       (receipt,url,self.now,"a"*64))
        return Response(url,200,body),receipt

    def cycle(self):
        self.now += 1800
        incremental.run(self.path,True,lambda:self.now,self.request)
        return incremental.state(self.path)

    def test_close_reopen_history_and_active_filters(self):
        with self.db:
            self.db.execute("UPDATE listings SET description='Preserve this text'")
        before = self.db.execute("SELECT * FROM listings").fetchall()
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_ISRAEL).filtered_unique,1)
        current = self.cycle()
        self.assertEqual((current["checked"],current["closed"],current["unverified"]),(1,1,0))
        self.assertEqual(self.calls[-1],"https://freehire.me/api/v1/jobs/j1")
        for options in (dict(geo=dashboard.GEO_ISRAEL),dict(career_filters=(False,False)),
                        dict(balanced=True),dict(stretch=True),dict(filters={"status":"Listed"})):
            snap = dashboard.load_snapshot(self.path,**options)
            self.assertEqual(snap.filtered_unique,0)
            if snap.career_counts:
                self.assertEqual(snap.career_counts["base"],0)
        history = dashboard.load_snapshot(self.path,geo=dashboard.GEO_CLOSED)
        self.assertEqual(history.rows[0]["status"],"closed")
        self.assertEqual(history.geo_counts["closed"]["unique_jobs"],1)
        self.assertEqual(history.counts["current_jobs"],0)
        self.item["title"] = "Different position"
        self.assertEqual(self.cycle()["unverified"],1)
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_CLOSED).filtered_unique,1)
        self.item = dict(job(1),closed_at=None)
        self.cycle()
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_CLOSED).filtered_unique,0)
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_ISRAEL).filtered_unique,1)
        self.assertEqual([row[0] for row in self.db.execute("SELECT outcome FROM israel_status_checks ORDER BY id")],
                         ["closed","unverified","open"])
        self.assertEqual(self.db.execute("SELECT * FROM listings").fetchall(),before)

    def test_identity_missing_status_and_404(self):
        for changes in (dict(public_slug="other"),dict(company="Other"),dict(location="Haifa"),
                        dict(countries=["US"]),dict(closed_at="bad")):
            self.item = dict(job(1),closed_at=self.closed_at)
            self.item.update(changes)
            self.assertEqual(self.cycle()["unverified"],1)
        self.item = job(1)
        self.assertEqual(self.cycle()["unverified"],1)
        job_status.check(self.db,self.now+1,lambda:self.now,lambda db,url:(Response(url,404,b""),"missing"))
        self.assertEqual(self.db.execute("SELECT outcome,reason FROM israel_status_checks ORDER BY id DESC").fetchone()[:],
                         ("unverified","HTTP 404"))
        self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_ISRAEL).filtered_unique,1)

    def test_fair_rotation_and_scope(self):
        with self.db:
            for i in range(2,54):
                slug = "j"+str(i)
                self.db.execute("INSERT INTO jobs VALUES(?,?)",(slug,self.now))
                self.db.execute("""INSERT INTO listings SELECT source_key,?, ?,employer,title,url,canonical_url,
                    location,employer_key,requisition_id,description,raw_json,first_seen,last_seen,last_run,status
                    FROM listings WHERE listing_id='j1'""",(slug,slug))
                self.db.execute("""INSERT INTO israel_listing_scope SELECT source_key,?,country_code,?,receipt_id,geography_json
                    FROM israel_listing_scope WHERE listing_id='j1'""",(slug,"remote_eligible" if i==53 else "local_address"))
        self.assertEqual(self.cycle()["checked"],50)
        self.assertEqual(self.cycle()["checked"],50)
        self.assertEqual(self.db.execute("SELECT count(DISTINCT listing_id) FROM israel_status_checks").fetchone()[0],52)
        self.assertNotIn("https://freehire.me/api/v1/jobs/j53",self.calls)

    def test_throttle_and_timeout_stop_cycle(self):
        for error in (RuntimeError("HTTP 429, stopped"),TimeoutError("Timed out")):
            def fail(db,url):
                if "/agent/" in url:
                    return self.request(db,url)
                raise error
            self.now += 1800
            with self.assertRaises(type(error)):
                incremental.run(self.path,True,lambda:self.now,fail)
            current = incremental.state(self.path)
            self.assertEqual((current["checked"],current["closed"],current["unverified"]),(1,0,1))
            self.assertEqual(current["watermark"],self.now)
            self.assertEqual(dashboard.load_snapshot(self.path,geo=dashboard.GEO_CLOSED).filtered_unique,0)

    def test_real_permit_backoff_and_spacing_without_network(self):
        with closing(Store(":memory:")) as store:
            IsraelInventory(store)
            clock = [1000.]
            opener = Mock()
            opener.open.side_effect = HTTPError("https://freehire.me/api/v1/jobs/j1",429,"limit",{"Retry-After":"120"},None)
            permit = partial(descriptions.LivePermit,clock=lambda:clock[0])
            with patch("descriptions.LivePermit",permit),patch("live_collect.build_opener",return_value=opener),patch("time.time",side_effect=lambda:clock[0]), \
                    patch("time.sleep",side_effect=lambda seconds:clock.__setitem__(0,clock[0]+seconds)):
                url = "https://freehire.me/api/v1/jobs/j1"
                with self.assertRaisesRegex(RuntimeError,"429"):
                    descriptions.fetch(store.db,url)
                with self.assertRaisesRegex(RuntimeError,"Retry-After"):
                    descriptions.fetch(store.db,url)
                self.assertEqual(opener.open.call_count,1)
                self.assertGreaterEqual(clock[0],1001)
                self.assertTrue(descriptions.cooling_down(store.db,1119))
                self.assertFalse(descriptions.cooling_down(store.db,1120))

    def test_timeout_is_terminal_for_this_probe_only(self):
        clock = [1000.]
        opener = Mock()
        opener.open.side_effect = TimeoutError("timeout")
        permit = partial(descriptions.LivePermit,clock=lambda:clock[0])
        with closing(Store(":memory:")) as store:
            IsraelInventory(store)
            with patch("descriptions.LivePermit",permit),patch("live_collect.build_opener",return_value=opener), \
                    patch("time.time",side_effect=lambda:clock[0]):
                with self.assertRaises(TimeoutError):
                    descriptions.fetch(store.db,"https://freehire.me/api/v1/jobs/j1",status_probe=True)
                self.assertEqual(store.db.execute("SELECT state FROM live_attempts").fetchone()[0],"timeout")
                clock[0] += 1800
                with self.assertRaises(TimeoutError):
                    descriptions.fetch(store.db,"https://freehire.me/api/v1/jobs/j2",status_probe=True)
                self.assertEqual(opener.open.call_count,2)
