"""Bounded Israel-only collection for the local dashboard."""
from contextlib import closing
from datetime import datetime
from functools import partial
from urllib.parse import quote
import json
import math
import re
import sqlite3
import time
import uuid

from aggregator import Inventory, Store
from bulk_queue import process_lock
from descriptions import fetch, save
from israel_inventory import IsraelInventory, KEY, LIMIT, SOURCE, parse
from sources_live import doc
import job_status

MAX_PAGES = 5
# Tested moderate source exclusion; unclassified roles intentionally remain.
CATEGORY_EXCLUDE = (
    "sales", "marketing", "recruiting", "hr", "finance", "financial_services",
    "legal", "retail", "hospitality", "personal_services", "healthcare",
    "education", "social_services", "customer_success", "support", "it_support",
    "skilled_trades", "occupational_safety", "public_safety", "administration",
    "learning_development", "instructional_design", "digital_learning",
    "learning_strategy", "design", "creative", "product", "project_management",
    "logistics", "business_analysis", "operations", "technical_writing",
    "manufacturing",
)
CATEGORY_QUERY = "&category_exclude=" + quote(",".join(CATEGORY_EXCLUDE), safe="")
OVERLAP = 3600
SCHEMA = """CREATE TABLE IF NOT EXISTS dashboard_fetch(
 id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
 minutes INTEGER NOT NULL DEFAULT 30, due REAL, last REAL, status TEXT NOT NULL DEFAULT 'Idle',
 added INTEGER NOT NULL DEFAULT 0, watermark REAL)"""


def endpoint(offset, days, *, filtered=True):
    base = ("https://freehire.me/api/v1/agent/jobs/search?countries=IL"
            f"&limit={LIMIT}&offset={offset}&sort=created_at&order=desc"
            f"&open_within_days={days}&description_format=text")
    return base + CATEGORY_QUERY if filtered else base


def exact_endpoint(url, offset, scope):
    if not isinstance(scope,str) or not re.fullmatch(r"israel_incremental:[a-f0-9]{32}",scope):
        return False
    if offset not in range(0,MAX_PAGES*LIMIT,LIMIT):
        return False
    # Historical receipts remain visible; new collection always uses the filtered route.
    return any(url == endpoint(offset,days,filtered=filtered)
               for days in range(1,32) for filtered in (True,False))


def state(path):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_fetch'").fetchone():
            current = dict(db.execute("SELECT * FROM dashboard_fetch WHERE id=1").fetchone())
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='israel_status_checks'").fetchone():
                current.update(db.execute("""SELECT count(*) AS checked,
                    count(CASE WHEN outcome='closed' THEN 1 END) AS closed,
                    count(CASE WHEN outcome='unverified' THEN 1 END) AS unverified
                    FROM israel_status_checks WHERE cycle=?""",(current["last"],)).fetchone())
            return current
    return None


def initialize(db):
    with db:
        db.execute(SCHEMA)
        db.execute("INSERT OR IGNORE INTO dashboard_fetch(id) VALUES(1)")


def configure(path, enabled, minutes, now):
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("Enter whole minutes from 1 to 1440")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=1)) as db:
        initialize(db)
        with db:
            db.execute("UPDATE dashboard_fetch SET enabled=?,minutes=?,due=? WHERE id=1",
                       (int(enabled),minutes,now+minutes*60 if enabled else None))


def created(item):
    value = item.get("created_at")
    if not isinstance(value,str):
        raise ValueError("Missing creation time")
    stamp = datetime.fromisoformat(value.replace("Z","+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Creation time has no timezone")
    return stamp.timestamp()


def collect(store, now, request=fetch):
    db = store.db
    IsraelInventory(store)
    initialize(db)
    watermark = db.execute("SELECT watermark FROM dashboard_fetch").fetchone()[0]
    if watermark is None:
        watermark = db.execute("SELECT max(first_seen) FROM listings WHERE source_key=?",(KEY,)).fetchone()[0]
    if watermark is None or watermark > now:
        raise ValueError("No valid Israel inventory baseline")
    cutoff = watermark - OVERLAP
    days = min(31,max(1,math.ceil((now-cutoff)/86400)))
    pages = []
    seen = set()
    total = None
    previous = now+300
    for offset in range(0,MAX_PAGES*LIMIT,LIMIT):
        url = endpoint(offset,days)
        response, receipt = request(db,url)
        if response.status != 200 or response.endpoint != url:
            raise ValueError("Unexpected search response")
        page = parse(response.body,offset,full=True)
        if page.reason:
            raise ValueError(page.reason)
        if total is not None and total != page.total:
            raise ValueError("Search total changed")
        total = page.total
        candidates = []
        for item,(row,kind,evidence) in zip(doc(response.body)["data"],page.rows,strict=True):
            category = item.get("category")
            if category is not None and not isinstance(category,str):
                raise ValueError("Invalid specialization metadata")
            if category in CATEGORY_EXCLUDE:
                raise ValueError("Provider returned an excluded specialization")
            evidence["provider_category"] = category
            stamp = created(item)
            if stamp > previous or row.listing_id in seen:
                raise ValueError("Search order or page overlap changed")
            if "IL" not in evidence["countries"]:
                raise ValueError("Unexpected country scope")
            previous = stamp
            seen.add(row.listing_id)
            if stamp >= cutoff and kind in ("local_address","multi_country") and not item.get("closed_at"):
                candidates.append((row,kind,evidence))
        pages.append((url,receipt,offset,page,candidates))
        if previous < cutoff or len(seen)==total:
            break
    else:
        raise ValueError("Page limit reached before watermark")
    if days==31 and now-cutoff>31*86400 and previous>=cutoff:
        raise ValueError("Watermark outside search window")
    return commit(store,pages,now,total)


def commit(store,pages,now,total):
    db = store.db
    scope = "israel_incremental:"+uuid.uuid4().hex
    count = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        for url,receipt,offset,page,candidates in pages:
            proof = db.execute("""SELECT 1 FROM live_attempts WHERE id=? AND endpoint=?
                AND source_key='freehire_global' AND state='received' AND http_status=200
                AND terminal_at IS NOT NULL AND length(body_sha256)=64""",(receipt,url)).fetchone()
            if not proof:
                raise ValueError("Missing exact search receipt")
            fresh = [(row,kind,evidence) for row,kind,evidence in candidates
                     if not db.execute("SELECT 1 FROM listings WHERE source_key=? AND listing_id=?",
                                       (KEY,row.listing_id)).fetchone()]
            if not fresh:
                continue
            if not count:
                db.execute("INSERT INTO israel_collections VALUES(?,?,?,?,?,?,?)",
                           (scope,"incremental",None,total,0,"Bounded recent search",now))
            db.execute("INSERT INTO israel_pages VALUES(?,?,?,?,?,?,?,?,?)",
                       (scope,offset,receipt,url,len(page.rows),total,1,json.dumps(page.diagnostic),now))
            inventory = Inventory(tuple(row for row,_,_ in fresh),False,total,"Incremental Israel search")
            store.ingest(SOURCE,inventory,now=now,_in_transaction=True)
            for row,kind,evidence in fresh:
                db.execute("INSERT INTO israel_page_items VALUES(?,?,?)",(scope,row.listing_id,offset))
                db.execute("INSERT INTO israel_listing_scope VALUES(?,?,?,?,?,?)",
                           (KEY,row.listing_id,"IL",kind,receipt,json.dumps(evidence,ensure_ascii=False)))
                save(db,row,page.descriptions[row.listing_id],receipt,url,now)
            count += len(fresh)
        if count:
            db.execute("UPDATE israel_collections SET received=? WHERE scope_key=?",(count,scope))
        db.execute("UPDATE dashboard_fetch SET watermark=?,added=?,status='Complete' WHERE id=1",(now,count))
    return count


def run(path, manual, clock=time.time, request=fetch):
    with process_lock(path.parent/"israel-collect.lock"), closing(Store(path)) as store:
        db = store.db
        initialize(db)
        now = clock()
        current = db.execute("SELECT enabled,due FROM dashboard_fetch").fetchone()
        if not manual and (not current["enabled"] or current["due"]>now):
            return
        with db:
            db.execute("UPDATE dashboard_fetch SET status='Fetching',last=?,added=0 WHERE id=1",(now,))
        try:
            count = collect(store,now,request)
            with db:
                db.execute("UPDATE dashboard_fetch SET status='Checking job status' WHERE id=1")
            detail_request = partial(fetch,status_probe=True) if request is fetch else request
            job_status.check(db,now,clock,detail_request)
            with db:
                db.execute("UPDATE dashboard_fetch SET status='Complete' WHERE id=1")
            return count
        except Exception as exc:
            with db:
                db.execute("UPDATE dashboard_fetch SET status=? WHERE id=1",("Stopped – "+str(exc)[:120],))
            raise
        finally:
            with db:
                db.execute("UPDATE dashboard_fetch SET due=CASE WHEN enabled THEN ?+minutes*60 END WHERE id=1",
                           (clock(),))


class Schedule:
    """One worker per dashboard, with the shared collector lock across processes."""
    def __init__(self,path,clock=time.time,worker=run):
        self.path = path
        self.clock = clock
        self.worker = worker
        self.busy = False
        self.error = ""
        self.retry_at = 0

    def start(self,manual=False):
        from threading import Thread
        if self.busy:
            return False
        if not manual:
            current = state(self.path)
            if not current or not current["enabled"] or self.clock()<max(current["due"],self.retry_at):
                return False
        self.busy = True
        self.error = ""
        def work():
            try:
                self.worker(self.path,manual)
            except Exception as exc:
                self.error = str(exc)[:120]
                self.retry_at = self.clock()+60
            finally:
                self.busy = False
        Thread(target=work,name="Israel job fetch").start()
        return True
