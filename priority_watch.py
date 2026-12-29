"""Persistent, bounded priority-employer watcher. No applications or inventory deletion."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import time
import uuid
from urllib.error import HTTPError
from threading import Thread

from aggregator import Store,Listing,Inventory
from bulk_queue import process_lock
import priority_nvidia as nv
import priority_feed

KEY="nvidia_priority"
SOURCE={"key":KEY,"label":"NVIDIA official priority watcher","kind":"employer",
        "authoritative_snapshot":False,"verified_provider_snapshot":False}
INTERVAL=1800
SCHEMA="""
CREATE TABLE IF NOT EXISTS priority_watchers(
 company TEXT PRIMARY KEY, label TEXT NOT NULL, source_url TEXT NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 due REAL, last REAL, status TEXT NOT NULL,
 sitemap_total INTEGER NOT NULL DEFAULT 0, israel_links INTEGER NOT NULL DEFAULT 0,
 added INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS priority_receipts(
 id TEXT PRIMARY KEY, company TEXT NOT NULL, url TEXT NOT NULL, checked_at REAL NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('sitemap','detail')), state TEXT NOT NULL,
 body_sha256 TEXT, error TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS priority_queue(
 company TEXT NOT NULL, req TEXT NOT NULL,url TEXT NOT NULL,sitemap_receipt TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','done','held')),
 error TEXT NOT NULL DEFAULT '',PRIMARY KEY(company,req));
CREATE TABLE IF NOT EXISTS priority_listing_scope(
 source_key TEXT NOT NULL, listing_id TEXT NOT NULL, job_id TEXT NOT NULL,
 sitemap_receipt TEXT NOT NULL, detail_receipt TEXT NOT NULL,
 posted TEXT NOT NULL, legal_employer TEXT NOT NULL,
 PRIMARY KEY(source_key,listing_id));
"""
# Scope proof in the same ledger, bound to exact receipt, source, job and URL.
# Legacy rows have no proof table and continue using their original rules.
PROOF_SQL="""EXISTS(SELECT 1 FROM priority_listing_scope ps
 JOIN priority_receipts d ON d.id=ps.detail_receipt
 JOIN priority_receipts m ON m.id=ps.sitemap_receipt
 JOIN priority_queue q ON q.company=d.company AND q.req=ps.listing_id
 WHERE ps.source_key=l.source_key AND ps.listing_id=l.listing_id
 AND ps.job_id=l.job_id AND ps.source_key='nvidia_priority'
 AND l.employer_key='nvidia' AND l.requisition_id=l.listing_id
 AND d.company='nvidia' AND m.company='nvidia' AND d.kind='detail' AND m.kind='sitemap'
 AND d.state='received' AND m.state='received' AND d.url=l.url
 AND m.url='https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/siteMap.xml'
 AND q.url=l.url AND q.sitemap_receipt=m.id AND q.state='done'
 AND length(d.body_sha256)=64 AND length(m.body_sha256)=64
 AND priority_exact_job(d.url,l.requisition_id)=1)"""
RAW_SQL="EXISTS(SELECT 1 FROM priority_listing_scope ps WHERE ps.source_key=l.source_key AND ps.listing_id=l.listing_id)"


def exact_job(url,req):
    return int(nv.valid_job_url(url) and nv.REQ.search(url).group(1)==req)


def initialize(db, now):
    db.executescript(SCHEMA)
    with db:
        db.execute("""INSERT OR IGNORE INTO priority_watchers
         (company,label,source_url,enabled,due,status) VALUES('nvidia','NVIDIA',?,1,?,'Waiting')""",
         (nv.SITEMAP,now))


def state(path):
    if not Path(path).is_file():return ()
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        db.row_factory=sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='priority_watchers'").fetchone():return ()
        rows=[dict(r) for r in db.execute("""SELECT w.*,
           (SELECT count(*) FROM priority_queue q WHERE q.company=w.company AND q.state='pending') pending,
           (SELECT count(*) FROM priority_queue q WHERE q.company=w.company AND q.state='held') held,
           (SELECT count(*) FROM priority_queue q WHERE q.company=w.company AND q.state='done') collected
           FROM priority_watchers w ORDER BY label""")]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='priority_feed_stats'").fetchone():
            for row in rows:
                extra=db.execute("SELECT pending,held,(SELECT count(*) FROM priority_feed_scope f WHERE f.company=?) collected FROM priority_feed_stats WHERE company=?",
                                 (row["company"],row["company"])).fetchone()
                if extra:row.update(dict(extra))
        return tuple(rows)


def configure(path,enabled,now,company="nvidia"):
    if company!="nvidia" and company not in priority_feed.APPROVED:raise ValueError("Watcher is not approved")
    with closing(Store(path)) as store:
        initialize(store.db,now)
        with store.db:
            store.db.execute("""UPDATE priority_watchers SET enabled=?,due=?,status=?,error='' WHERE company=?""",
                (int(enabled),now+INTERVAL if enabled else None,"Waiting" if enabled else "Paused",company))


def receipt(db,url,kind,read,clock):
    # Durably reserve the exact request before I/O, then store terminal receipt.
    rid=uuid.uuid4().hex
    with db:
        db.execute("INSERT INTO priority_receipts VALUES(?,?,?,?,?,'reserved',NULL,'')",
                   (rid,"nvidia",url,clock(),kind))
    try:
        body=read(url)
        if not isinstance(body,bytes) or not 0<len(body)<=nv.MAX_BYTES:raise ValueError("Malformed response")
    except Exception as e:
        with db:
            db.execute("UPDATE priority_receipts SET state='error',error=? WHERE id=?",
                       (type(e).__name__+": "+str(e)[:140],rid))
        raise
    with db:
        db.execute("UPDATE priority_receipts SET state='received',body_sha256=? WHERE id=?",
                   (hashlib.sha256(body).hexdigest(),rid))
    return body,rid


def run(path,clock=time.time,read=nv.read_public,sleep=time.sleep):
    with process_lock(Path(path).parent/"priority-watch.lock"),closing(Store(path)) as store:
        db=store.db
        now=clock();initialize(db,now)
        current=db.execute("SELECT * FROM priority_watchers WHERE company='nvidia'").fetchone()
        if not current["enabled"] or current["due"] is None or current["due"]>now:return None
        # Unknown prior dispatch is not retried automatically.
        if db.execute("SELECT 1 FROM priority_receipts WHERE company='nvidia' AND state='reserved'").fetchone():
            with db:
                db.execute("UPDATE priority_watchers SET enabled=0,due=NULL,status='Paused - uncertain request' WHERE company='nvidia'")
            return None
        with db:
            db.execute("UPDATE priority_watchers SET status='Checking sitemap',last=?,added=0,error='' WHERE company='nvidia'",(now,))
        added=0
        try:
            body,m=receipt(db,nv.SITEMAP,"sitemap",read,clock)
            all_urls,il=nv.sitemap_urls(body)
            with db:
                for url in il:
                    req=nv.REQ.search(url).group(1)
                    db.execute("INSERT OR IGNORE INTO priority_queue(company,req,url,sitemap_receipt,state) VALUES('nvidia',?,?,?,'pending')",
                               (req,url,m))
                db.execute("UPDATE priority_watchers SET sitemap_total=?,israel_links=?,status='Collecting details' WHERE company='nvidia'",(len(all_urls),len(il)))
            # Preserve feeds observed earlier (even if the sitemap rolls over);
            # each exact requisition is captured once, newest discovered first.
            pending=db.execute("SELECT * FROM priority_queue WHERE company='nvidia' AND state='pending' ORDER BY rowid LIMIT ?",(nv.MAX_DETAILS,)).fetchall()
            for q in pending:
                sleep(nv.SPACING)
                try:
                    body,d=receipt(db,q["url"],"detail",read,clock)
                    r=nv.parse_job(q["url"],body)
                    if r["requisition_id"]!=q["req"]:raise ValueError("Queue identity changed")
                    row=Listing(q["req"],"NVIDIA",r["title"],r["url"],"; ".join(r["locations"]),
                                "nvidia",q["req"],r["description"])
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        store.ingest(SOURCE,Inventory((row,),False,None,"Recent sitemap, not complete inventory"),
                                     now=clock(),_in_transaction=True)
                        job_id=db.execute("SELECT job_id FROM listings WHERE source_key=? AND listing_id=?",(KEY,q["req"])).fetchone()[0]
                        db.execute("INSERT INTO priority_listing_scope VALUES(?,?,?,?,?,?,?)",
                                   (KEY,q["req"],job_id,q["sitemap_receipt"],d,r["date_posted"],r["legal_employer"]))
                        db.execute("UPDATE priority_queue SET state='done' WHERE company='nvidia' AND req=?",(q["req"],))
                        added+=1
                        db.execute("UPDATE priority_watchers SET added=? WHERE company='nvidia'",(added,))
                except Exception as e:
                    with db:
                        db.execute("UPDATE priority_queue SET state='held',error=? WHERE company='nvidia' AND req=?",
                                   (type(e).__name__+": "+str(e)[:140],q["req"]))
                    raise
            with db:
                db.execute("UPDATE priority_watchers SET status='Complete - recent window' WHERE company='nvidia'")
        except Exception as e:
            blocked=isinstance(e,HTTPError) and e.code in (403,429)
            if isinstance(e,HTTPError):e.close()
            with db:
                db.execute("UPDATE priority_watchers SET status=?,error=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END WHERE company='nvidia'",
                           ("Paused - access limit" if blocked else "Stopped - see details",type(e).__name__+": "+str(e)[:140],blocked))
        finally:
            with db:
                db.execute("UPDATE priority_watchers SET due=CASE WHEN enabled THEN ? ELSE NULL END WHERE company='nvidia'",
                           (clock()+INTERVAL,))
        return added


def run_due(path):
    rows=state(path)
    if not rows:return run(path)
    due=[row for row in rows if row["enabled"] and row["due"] is not None and row["due"]<=time.time()]
    if not due:return None
    company=min(due,key=lambda r:r["due"])["company"]
    return run(path) if company=="nvidia" else priority_feed.run(path,company)


class Schedule:
    def __init__(self,path,worker=run_due,clock=time.time):
        self.path=path;self.worker=worker;self.clock=clock;self.busy=False;self.error="";self.retry_at=0
    def start(self):
        if self.busy:return False
        rows=state(self.path)
        if rows and not any(r["enabled"] and r["due"] is not None and self.clock()>=max(r["due"],self.retry_at) for r in rows):return False
        if self.clock()<self.retry_at:return False
        self.busy=True
        def work():
            try:self.worker(self.path)
            except Exception as e:self.error=str(e)[:140];self.retry_at=self.clock()+60
            finally:self.busy=False
        Thread(target=work,name="Priority watcher").start()
        return True
