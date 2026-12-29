"""Local Freehire descriptions. Resume by saved identity, never by stale offset."""
import argparse
import json
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from aggregator import DEFAULT_DB, Store
from live_collect import LivePermit
from sources_live import FREEHIRE_SOURCE, doc, freehire_row

KEY = "freehire_il_location"
ECHO = "low-level-engineer-echo-thg624j7"
SCHEMA = """
CREATE TABLE IF NOT EXISTS israel_descriptions(
 source_key TEXT NOT NULL, listing_id TEXT NOT NULL, job_id TEXT NOT NULL,
 status TEXT NOT NULL, receipt_id TEXT NOT NULL, endpoint TEXT NOT NULL,
 checked_at REAL NOT NULL, PRIMARY KEY(source_key,listing_id));
CREATE TABLE IF NOT EXISTS israel_description_errors(
 receipt_id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, reason TEXT NOT NULL,
 checked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS israel_description_conflicts(
 receipt_id TEXT NOT NULL, listing_id TEXT NOT NULL, job_id TEXT NOT NULL,
 reason TEXT NOT NULL, evidence_json TEXT NOT NULL, PRIMARY KEY(receipt_id,listing_id));
"""
TARGETS = """SELECT l.listing_id,l.job_id,l.title,l.employer,l.location,l.description,
 json_extract(g.geography_json,'$.provider_source') AS provider,
 g.location_kind,l.status AS listing_status
 FROM listings l JOIN israel_listing_scope g USING(source_key,listing_id)
 WHERE l.source_key=? AND g.country_code='IL'
 AND g.location_kind IN ('local_address','multi_country')"""


def agent_url(url):
    return url.replace("/api/v1/jobs/search?", "/api/v1/agent/jobs/search?") + "&description_format=text"


def cooling_down(db, now):
    for stamp, status, error in db.execute("""
        SELECT terminal_at,http_status,error FROM live_attempts
        WHERE source_key=? AND (http_status=429 OR error LIKE '%Retry-After:%')
    """, (FREEHIRE_SOURCE["key"],)):
        value = (error or "").partition("Retry-After:")[2].strip()
        until = stamp + 60
        if value:
            try:
                if value.isdecimal():
                    until = stamp + int(value)
                else:
                    date = parsedate_to_datetime(value)
                    until = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
            except (ValueError, TypeError, OverflowError):
                until = stamp + 60
        if now < until:
            return True
    return False


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "li", "div", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("p", "li", "div", "tr"):
            self.parts.append("\n")


def save(db, row, text, receipt, endpoint, now, expected_job=None, status="missing"):
    current = db.execute(TARGETS + " AND l.listing_id=?", (KEY, row.listing_id)).fetchone()
    if not current or (expected_job and current["job_id"] != expected_job):
        raise ValueError("inventory changed")
    if current["description"].strip():
        return
    if text is not None and not isinstance(text,str):
        status = "error"
    if isinstance(text, str) and text.strip():
        if "\x00" in text:
            raise ValueError("invalid description")
        status = "saved"
        db.execute("UPDATE listings SET description=? WHERE source_key=? AND listing_id=? AND job_id=?",
                   (text.strip(), KEY, row.listing_id, current["job_id"]))
    db.execute("""INSERT INTO israel_descriptions VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(source_key,listing_id) DO UPDATE SET job_id=excluded.job_id,
        status=excluded.status,receipt_id=excluded.receipt_id,endpoint=excluded.endpoint,
        checked_at=excluded.checked_at""",
        (KEY,row.listing_id,current["job_id"],status,receipt,endpoint,now))


def match(db, target, row, kind, provider, receipt, endpoint, text, closed=False):
    fields = ("title","employer","location","location_kind","provider")
    observed = dict(title=row.title,employer=row.employer,location=row.location,
                    location_kind=kind,provider=provider)
    expected = {field:target[field] for field in fields}
    changed = [field for field in fields if observed[field] != expected[field]]
    if changed:
        db.execute("INSERT INTO israel_description_conflicts VALUES(?,?,?,?,?)",
                   (receipt,row.listing_id,target["job_id"],",".join(changed),
                    json.dumps(dict(saved=expected,observed=observed),ensure_ascii=False)))
        return False
    if closed:
        save(db,row,None,receipt,endpoint,time.time(),target["job_id"],"closed")
        return False
    save(db,row,text,receipt,endpoint,time.time(),target["job_id"])
    return isinstance(text,str) and bool(text.strip())


def fetch(db, endpoint, *, status_probe=False):
    permit = LivePermit(db, FREEHIRE_SOURCE["key"], endpoint, company_bulk=True)
    last = db.execute("SELECT max(reserved_at) FROM live_attempts WHERE source_key=?",
                      (FREEHIRE_SOURCE["key"],)).fetchone()[0]
    if last:
        time.sleep(max(0, 1.05 + last - time.time()))
    if not permit.reserve(endpoint, resume=True):
        raise RuntimeError("pacing, Retry-After or unresolved reservation")
    try:
        response = permit.transport(endpoint,status_probe=status_probe)
        if response.status != 200 and not (response.status in (404,410) and "/agent/" not in endpoint):
            raise RuntimeError(f"HTTP {response.status}, stopped")
    except Exception as exc:
        record_error(db,permit.attempt,endpoint,str(exc))
        raise
    return response, permit.attempt


def record_error(db, receipt, endpoint, reason):
    with db:
        db.execute("INSERT OR IGNORE INTO israel_description_errors VALUES(?,?,?,?)",
                   (receipt,endpoint,reason,time.time()))


def detail(db, target, fetch_page, sample=False):
    from israel_inventory import classify
    slug = target["listing_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,250}",slug):
        raise ValueError("invalid saved slug")
    endpoint = "https://freehire.me/api/v1/jobs/" + slug
    response, receipt = fetch_page(db,endpoint)
    if response.status != 200:
        if sample:
            raise RuntimeError(f"Echo HTTP {response.status}")
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(TARGETS+" AND l.listing_id=?",(KEY,slug)).fetchone()
            if not current or current["job_id"] != target["job_id"]:
                raise ValueError("inventory changed")
            if not current["description"].strip():
                db.execute("""INSERT INTO israel_descriptions VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(source_key,listing_id) DO UPDATE SET status=excluded.status,
                    receipt_id=excluded.receipt_id,endpoint=excluded.endpoint,checked_at=excluded.checked_at
                    WHERE israel_descriptions.status!='saved'""",
                    (KEY,slug,target["job_id"],"closed" if response.status==410 else "missing",receipt,endpoint,time.time()))
        return
    item = doc(response.body)["data"]
    row = freehire_row(item)
    if row.listing_id != slug:
        raise ValueError("detail scope drift")
    parser = PlainText()
    description = item.get("description")
    if description is not None and not isinstance(description,str):
        raise ValueError("invalid detail description")
    parser.feed(description or "")
    parser.close()
    text = "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())
    if sample and not re.search(r"Required\s+5\+ years of experience",text):
        raise ValueError("Echo requirement missing")
    with db:
        db.execute("BEGIN IMMEDIATE")
        matched = match(db,target,row,classify(item)[0],item.get("source",""),receipt,endpoint,text,
                        closed=bool(item.get("closed_at")))
        if sample and not matched:
            raise ValueError("Echo identity conflict")


def pending_details(db, fetch_page=fetch):
    targets = db.execute(TARGETS+"""
        AND l.status='open' AND trim(l.description)=''
        AND NOT EXISTS (SELECT 1 FROM live_attempts a
            WHERE a.endpoint='https://freehire.me/api/v1/jobs/' || l.listing_id)
        ORDER BY l.listing_id""",(KEY,)).fetchall()
    for target in targets:
        detail(db,target,fetch_page)


def backfill(db, fetch_page=fetch):
    from israel_inventory import Scope
    confirmed = {(row[0],row[1]) for row in db.execute("""
        SELECT c.listing_id,c.job_id FROM israel_description_conflicts c
        JOIN live_attempts a ON a.id=c.receipt_id
        WHERE a.endpoint='https://freehire.me/api/v1/jobs/' || c.listing_id
    """)} if db.execute("SELECT 1 FROM sqlite_master WHERE name='live_attempts'").fetchone() else set()
    targets = {r["listing_id"]:r for r in db.execute(TARGETS,(KEY,))
               if not r["description"].strip() and r["listing_status"]=="open"
               and (r["listing_id"],r["job_id"]) not in confirmed}
    plans = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='israel_partition_plan'").fetchone():
        for entry in db.execute("SELECT source_in,source_out FROM israel_partition_plan ORDER BY estimated_total"):
            plans.append(Scope(tuple(json.loads(entry[0])),tuple(json.loads(entry[1]))))
    groups = {}
    for slug,target in targets.items():
        provider = target["provider"]
        applicable = [scope for scope in plans if provider and
                      (provider in scope.source_in or (scope.source_out and provider not in scope.source_out))]
        if len(applicable)>1:
            raise ValueError("overlapping source partitions")
        scope = applicable[0] if applicable else None
        groups.setdefault(scope,{})[slug] = target
    for scope,group in groups.items():
        if scope is not None or not plans:
            batch(db,group,scope or Scope(),fetch_page)
        for target in group.values():
            detail(db,target,fetch_page)


def batch(db, targets, scope, fetch_page):
    from israel_inventory import parse, LIMIT, MAX_OFFSET
    seen = set()
    total = None
    for offset in range(0,MAX_OFFSET+1,LIMIT):
        if not targets:
            return
        endpoint = agent_url(scope.endpoint(offset))
        response, receipt = fetch_page(db,endpoint)
        page = parse(response.body,offset,scope=scope,full=True)
        ids = {row.listing_id for row,_,_ in page.rows}
        if page.reason or (total is not None and total != page.total) or ids & seen:
            reason = f"pagination drift at {offset}: {page.reason or 'total or overlap changed'}"
            if not page.reason:
                reason += f" (previous total {total}, current {page.total}, overlap {len(ids & seen)})"
            record_error(db,receipt,endpoint,reason)
            raise ValueError(reason)
        total = page.total
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                for row,kind,evidence in page.rows:
                    target = targets.get(row.listing_id)
                    if target is None:
                        continue
                    text = page.descriptions[row.listing_id]
                    if match(db,target,row,kind,evidence["provider_source"],receipt,endpoint,text):
                        targets.pop(row.listing_id)
        except ValueError as exc:
            record_error(db,receipt,endpoint,str(exc))
            raise
        seen.update(ids)
        if len(seen)==total:
            break
    else:
        raise ValueError("pagination ceiling reached")


def main():
    from bulk_queue import process_lock
    from israel_inventory import IsraelInventory
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command",choices=("sample","backfill","details"))
    args = cli.parse_args()
    with process_lock(DEFAULT_DB.parent/"israel-collect.lock"):
        store = Store(DEFAULT_DB)
        db = store.db
        try:
            IsraelInventory(store)
            if args.command=="sample":
                target = db.execute(TARGETS+" AND l.listing_id=?",(KEY,ECHO)).fetchone()
                if not target or (target["employer"],target["title"]) != ("Echo","Low Level Engineer"):
                    raise ValueError("Echo identity missing")
                if not target["description"].strip():
                    detail(db,target,fetch,sample=True)
                saved = db.execute(TARGETS+" AND l.listing_id=?",(KEY,ECHO)).fetchone()
                if not re.search(r"Required\s+5\+ years of experience",saved["description"]):
                    raise ValueError("saved Echo requirement missing")
                print("Echo: required 5+ years verified")
            elif args.command=="details":
                pending_details(db)
            else:
                backfill(db)
        finally:
            rows = db.execute(TARGETS,(KEY,)).fetchall()
            print("Saved",sum(bool(r["description"].strip()) for r in rows),"of",len(rows))
            print("Unresolved conflicts",db.execute("""SELECT count(DISTINCT c.listing_id)
                FROM israel_description_conflicts c JOIN listings l ON l.listing_id=c.listing_id
                AND l.job_id=c.job_id WHERE l.source_key=? AND trim(l.description)=''""",(KEY,)).fetchone()[0])
            store.close()


if __name__=="__main__":
    main()
