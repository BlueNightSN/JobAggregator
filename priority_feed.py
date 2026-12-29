"""Shared priority runner for independently validated documented single-GET ATS feeds.
Only reviewed exact endpoint/board pairs are enabled. No source deletion or applications.
"""
from contextlib import closing
import hashlib,importlib,re,sqlite3,time,uuid
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request,build_opener
from urllib.error import HTTPError
from aggregator import Store, Inventory, Listing
from bulk_queue import process_lock
from priority_nvidia import NoRedirect

# Review gates: exact one-request source and employer-owned board path.
# Company key: (label, module, ATS URL, posting host/path prefix, reason).
APPROVED={
 "mobileye":("Mobileye","priority_mobileye","https://api.eu.lever.co/v0/postings/mobileye?mode=json",("jobs.eu.lever.co",),"/mobileye/"),
 "astera":("Astera Labs","priority_astera","https://boards-api.greenhouse.io/v1/boards/asteralabs/jobs?content=true",("job-boards.greenhouse.io","boards.greenhouse.io"),"/asteralabs/jobs/"),
 "cato":("Cato Networks","priority_cato","https://boards-api.greenhouse.io/v1/boards/catonetworks/jobs?content=true",("www.catonetworks.com",),"/careers/careers-post/"),
}
# Remaining statuses are explicit and never imply certified or recurring access.
HELD={
 "aws":("AWS / Annapurna Labs","https://atoz.amazon/en-us/jobs/search","Blocked - terms prohibit automated extraction"),
 "apple":("Apple","https://jobs.apple.com/en-il/search?location=israel-ISR","Blocked - no authorized API; site terms restrict automation"),
 "ceva":("CEVA","https://www.ceva-ip.com/career/location/israel/","Blocked - site terms; Comeet token required"),
 "drivenets":("DriveNets","https://drivenets.com/careers/","Blocked - site terms; Comeet token required"),
 "vast":("VAST Data","https://www.vastdata.com/careers","Blocked - site terms; Comeet token required"),
 "intel":("Intel","https://jobs.intel.com/","Blocked - written permission required"),
 "broadcom":("Broadcom","https://broadcom.wd1.myworkdayjobs.com/External_Career","Held - HTTP 429 on source policy check"),
 "marvell":("Marvell","https://marvell.wd1.myworkdayjobs.com/MarvellCareers/siteMap.xml","Held - HTTP 429 on sitemap"),
 "hailo":("Hailo","https://hailo.ai/company-overview/careers/","Blocked - written permission required"),
 "xsight":("Xsight Labs","https://xsightlabs.com/sitemap.xml","Held - detail returned HTTP 429"),
 "checkpoint":("Check Point","https://careers.checkpoint.com/jobs","Held - SmartRecruiters public API route not verified"),
 "cisco":("Cisco","https://careers.cisco.com/global/en/sitemap_index.xml","Held - sitemap OK; detail unverified"),
 "sentinel":("SentinelOne","https://www.sentinelone.com/jobs/","Blocked - no verified authorized tenant"),
 "kla":("KLA","https://kla.wd1.myworkdayjobs.com/Israel/siteMap.xml","Pilot passed - recurring terms review pending"),
 "applied":("Applied Materials","https://careers.appliedmaterials.com/careers","Held - HTTP 403 on source policy check"),
 "elbit":("Elbit Systems","https://www.elbitsystems.com/legal-terms","Blocked - prior written consent required"),
}
INTERVAL=1800; HOST_SPACING=60; MAX_BYTES=30_000_000
SCHEMA="""
CREATE TABLE IF NOT EXISTS priority_feed_receipts(id TEXT PRIMARY KEY,company TEXT NOT NULL,
 host TEXT NOT NULL,url TEXT NOT NULL,checked_at REAL NOT NULL,state TEXT NOT NULL,sha TEXT,error TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS priority_feed_host ON priority_feed_receipts(host,checked_at);
CREATE TABLE IF NOT EXISTS priority_feed_scope(source_key TEXT NOT NULL,listing_id TEXT NOT NULL,
 job_id TEXT NOT NULL,company TEXT NOT NULL,receipt_id TEXT NOT NULL,posted TEXT,
 PRIMARY KEY(source_key,listing_id));
CREATE TABLE IF NOT EXISTS priority_feed_stats(company TEXT PRIMARY KEY,pending INTEGER NOT NULL DEFAULT 0,
 held INTEGER NOT NULL DEFAULT 0);
"""
PROOF_SQL="""EXISTS(SELECT 1 FROM priority_feed_scope f JOIN priority_feed_receipts r ON r.id=f.receipt_id
 WHERE f.source_key=l.source_key AND f.listing_id=l.listing_id AND f.job_id=l.job_id
 AND f.company=r.company AND f.source_key=f.company||'_priority'
 AND l.employer_key=f.company AND l.requisition_id=f.listing_id
 AND r.state='received' AND length(r.sha)=64
 AND priority_feed_exact(f.company,r.url,l.url,l.requisition_id)=1)"""
RAW_SQL="EXISTS(SELECT 1 FROM priority_feed_scope f WHERE f.source_key=l.source_key AND f.listing_id=l.listing_id)"


def exact(company,feed_url,posting_url,req):
    spec=APPROVED.get(company)
    if not spec or feed_url!=spec[2] or not isinstance(req,str) or not req or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}",req):return 0
    try:
        u=urlsplit(posting_url)
        return int(u.scheme=="https" and u.netloc in spec[3] and u.query==("gh_jid="+req if company=="cato" else "") and not u.fragment and u.path==spec[4]+req)
    except (TypeError,ValueError):return 0


def register(db,now):
    db.executescript(SCHEMA)
    with db:
        for offset,(key,(label,mod,feed,hosts,prefix)) in enumerate(APPROVED.items()):
            # Stagger first runs after pilot checks; shared hosts also have a durable spacing guard.
            db.execute("""INSERT OR IGNORE INTO priority_watchers(company,label,source_url,enabled,due,status)
             VALUES(?,?,?,1,?,'Ready - live pilot passed')""",(key,label,feed,now+60+offset*120))
            db.execute("INSERT OR IGNORE INTO priority_feed_stats(company) VALUES(?)",(key,))
        for key,(label,url,status) in HELD.items():
            if key not in APPROVED:
                db.execute("""INSERT OR IGNORE INTO priority_watchers(company,label,source_url,enabled,due,status)
                 VALUES(?,?,?,0,NULL,?)""",(key,label,url,status))
                # Previously pending only, not an existing operator pause.
                db.execute("UPDATE priority_watchers SET status=?,source_url=? WHERE company=? AND status='Pending source test'",
                           (status,url,key))


def read_public(url):
    request=Request(url,headers={"User-Agent":"JobAggregator/1.0 (personal documented priority feed)","Accept":"application/json"})
    with build_opener(NoRedirect()).open(request,timeout=30) as response:
        if response.status!=200 or response.geturl()!=url:raise ValueError("Unexpected response route")
        body=response.read(MAX_BYTES+1)
        if not 0<len(body)<=MAX_BYTES:raise ValueError("Feed body outside budget")
        return body


def run(path,company,clock=time.time,read=read_public):
    if company not in APPROVED:return None
    label,mod,feed,*_=APPROVED[company]
    module=importlib.import_module(mod);host=urlsplit(feed).hostname
    if module.COMPANY!=label or module.SOURCE_URL!=feed or not module.allowed_url(feed):raise ValueError("Reviewed feed contract drift")
    with process_lock(Path(path).parent/"priority-watch.lock"),closing(Store(path)) as store:
        db=store.db;now=clock()
        current=db.execute("SELECT * FROM priority_watchers WHERE company=?",(company,)).fetchone()
        if not current or not current["enabled"] or current["due"] is None or current["due"]>now:return None
        if db.execute("SELECT 1 FROM priority_feed_receipts WHERE host=? AND state='reserved'",(host,)).fetchone():
            with db:db.execute("UPDATE priority_watchers SET enabled=0,due=NULL,status='Paused - uncertain request' WHERE company=?",(company,))
            return None
        last=db.execute("SELECT max(checked_at) FROM priority_feed_receipts WHERE host=?",(host,)).fetchone()[0]
        if last is not None and now-last<HOST_SPACING:
            with db:db.execute("UPDATE priority_watchers SET due=?,status='Waiting - shared host pacing' WHERE company=?",(last+HOST_SPACING,company))
            return None
        receipt=uuid.uuid4().hex
        calls=0;body_sha=None
        def reader(url):
            nonlocal calls,body_sha
            if calls or url!=feed or not module.allowed_url(url):raise ValueError("Only one reviewed exact feed request allowed")
            calls+=1
            with db:db.execute("INSERT INTO priority_feed_receipts VALUES(?,?,?,?,?,'reserved',NULL,'')",(receipt,company,host,url,clock()))
            try:
                body=read(url)
                if not isinstance(body,bytes) or not 0<len(body)<=MAX_BYTES:raise ValueError("Invalid feed body")
                body_sha=hashlib.sha256(body).hexdigest()
            except Exception as e:
                # Persist error before propagating; no retry inside a run.
                with db:db.execute("UPDATE priority_feed_receipts SET state='error',error=? WHERE id=?",(type(e).__name__+": "+str(e)[:140],receipt))
                raise
            with db:db.execute("UPDATE priority_feed_receipts SET state='received',sha=? WHERE id=?",(body_sha,receipt))
            return body
        with db:db.execute("UPDATE priority_watchers SET status='Collecting feed',last=?,added=0,error='' WHERE company=?",(now,company))
        count=0
        try:
            known=tuple(r[0] for r in db.execute("SELECT listing_id FROM priority_feed_scope WHERE company=?",(company,)))
            result=module.collect(reader,known_ids=known,limit=100)
            if calls!=1 or not body_sha or result.get("company")!=label or result.get("source_url")!=feed:
                raise ValueError("Missing bound feed result")
            rows=[];seen=set()
            for r in result["rows"]:
                req=r["requisition_id"];locations=r["locations"]
                if r["employer"]!=label or not exact(company,feed,r["url"],req) or req in seen or req in known:
                    raise ValueError("Posting identity mismatch")
                if not isinstance(locations,list) or not locations or not all(isinstance(loc,str) and loc.strip() for loc in locations):
                    raise ValueError("Missing location proof")
                if not isinstance(r["description"],str) or not r["description"].strip():raise ValueError("Missing full description")
                seen.add(req)
                rows.append((Listing(req,label,r["title"],r["url"],"; ".join(locations),company,req,r["description"]),r.get("date_posted")))
            with db:
                db.execute("BEGIN IMMEDIATE")
                if rows:
                    source={"key":company+"_priority","label":label+" official priority watcher","kind":"employer",
                            "authoritative_snapshot":False,"verified_provider_snapshot":False}
                    store.ingest(source,Inventory(tuple(row for row,_ in rows),False,None,"Documented priority feed; closure not inferred"),
                                 now=clock(),_in_transaction=True)
                    for row,posted in rows:
                        jid=db.execute("SELECT job_id FROM listings WHERE source_key=? AND listing_id=?",(source["key"],row.listing_id)).fetchone()[0]
                        db.execute("INSERT INTO priority_feed_scope VALUES(?,?,?,?,?,?)",(source["key"],row.listing_id,jid,company,receipt,posted))
                count=len(rows)
                errors=result.get("errors") or []
                db.execute("UPDATE priority_watchers SET sitemap_total=?,israel_links=?,added=?,status=?,error=? WHERE company=?",
                           (result["total"],result["israel_links"],count,"Partial - inspect errors" if errors else "Complete - documented feed",
                            str(errors[:2])[:180] if errors else "",company))
                db.execute("UPDATE priority_feed_stats SET pending=?,held=? WHERE company=?",(result.get("pending",0),len(errors),company))
        except Exception as e:
            blocked=isinstance(e,HTTPError) and e.code in (403,429)
            retry=e.headers.get("Retry-After","") if isinstance(e,HTTPError) and e.headers else ""
            error=type(e).__name__+": "+str(e)[:140]+(" | Retry-After: "+retry if retry else "")
            if isinstance(e,HTTPError):e.close()
            with db:
                db.execute("UPDATE priority_watchers SET status=?,error=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END WHERE company=?",
                           ("Paused - access limit" if blocked else "Stopped - inspect errors",error,blocked,company))
                if blocked:
                    for peer,peer_spec in APPROVED.items():
                        if peer!=company and urlsplit(peer_spec[2]).hostname==host:
                            db.execute("UPDATE priority_watchers SET status='Paused - shared host access limit',error=?,enabled=0,due=NULL WHERE company=? AND enabled=1",(error,peer))
        finally:
            with db:db.execute("UPDATE priority_watchers SET due=CASE WHEN enabled THEN ? ELSE NULL END WHERE company=?",(clock()+INTERVAL,company))
        return count
