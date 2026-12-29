"""Append-only Freehire status checks for verified Israel listings."""
from datetime import datetime
import json
import re

from israel_inventory import KEY, classify
from sources_live import doc, freehire_row

LIMIT = 50
SCHEMA = """
CREATE TABLE IF NOT EXISTS israel_status_checks(
 id INTEGER PRIMARY KEY, cycle REAL NOT NULL, checked_at REAL NOT NULL,
 listing_id TEXT NOT NULL, job_id TEXT NOT NULL, receipt_id TEXT,
 outcome TEXT NOT NULL CHECK(outcome IN ('open','closed','unverified')),
 reason TEXT NOT NULL, closed_at TEXT, evidence_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS israel_status_rotation ON israel_status_checks(listing_id,job_id,id);
CREATE INDEX IF NOT EXISTS israel_status_cycle ON israel_status_checks(cycle,outcome);
CREATE VIEW IF NOT EXISTS israel_closed AS
 SELECT c.listing_id,c.job_id,c.closed_at,c.checked_at
 FROM israel_status_checks c
 WHERE c.outcome='closed' AND NOT EXISTS (
   SELECT 1 FROM israel_status_checks newer WHERE newer.listing_id=c.listing_id
     AND newer.job_id=c.job_id AND newer.id>c.id AND newer.outcome IN ('open','closed'));
"""


def candidates(db):
    return db.execute("""SELECT l.listing_id,l.job_id,l.title,l.employer,l.location,
        g.location_kind,json_extract(g.geography_json,'$.provider_source') AS provider
        FROM listings l JOIN israel_listing_scope g USING(source_key,listing_id)
        WHERE l.source_key=? AND g.country_code='IL' AND g.location_kind IN ('local_address','multi_country')
        ORDER BY (SELECT max(c.id) FROM israel_status_checks c
                  WHERE c.listing_id=l.listing_id AND c.job_id=l.job_id),l.listing_id
        LIMIT ?""",(KEY,LIMIT)).fetchall()


def verify(target, response, endpoint):
    if response.endpoint!=endpoint or response.status!=200:
        return "unverified",f"HTTP {response.status}" if response.endpoint==endpoint else "Unexpected endpoint",None,{}
    try:
        body = doc(response.body)
        if "error" in body:
            raise ValueError("Provider error")
        item = body["data"]
        row = freehire_row(item)
        evidence = dict(listing_id=row.listing_id,title=row.title,employer=row.employer,
                        location=row.location,location_kind=classify(item)[0],provider=item.get("source",""))
        changed = [key for key,value in evidence.items() if value!=target[key]]
        if changed:
            return "unverified","Identity mismatch: "+", ".join(changed),None,evidence
        if "closed_at" not in item:
            return "unverified","Missing closed_at",None,evidence
        stamp = item["closed_at"]
        if stamp is None:
            return "open","Verified open",None,evidence
        if not isinstance(stamp,str):
            return "unverified","Invalid closed_at",None,evidence
        closed = datetime.fromisoformat(stamp.replace("Z","+00:00"))
        if closed.tzinfo is None or closed.timestamp()<=0:
            return "unverified","Invalid closed_at",None,evidence
        return "closed","Verified closed",stamp,evidence
    except (TypeError,KeyError,ValueError,AttributeError,OverflowError,RecursionError,OSError):
        return "unverified","Invalid detail response",None,{}


def check(db, cycle, clock, request):
    db.executescript(SCHEMA)
    for target in candidates(db):
        slug = target["listing_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,250}",slug):
            raise ValueError("Invalid saved slug")
        endpoint = "https://freehire.me/api/v1/jobs/"+slug
        receipt = None
        failure = None
        try:
            response,receipt = request(db,endpoint)
            result = verify(target,response,endpoint)
            if result[0]!="unverified" and not db.execute("""SELECT 1 FROM live_attempts
                WHERE id=? AND endpoint=? AND source_key='freehire_global' AND state='received'
                AND http_status=200 AND terminal_at IS NOT NULL AND length(body_sha256)=64""",
                (receipt,endpoint)).fetchone():
                result = "unverified","Missing exact detail receipt",None,{}
            if response.status not in (200,404,410):
                failure = RuntimeError(f"HTTP {response.status}, stopped")
        except (OSError,RuntimeError,ValueError) as exc:
            failure = exc
            result = "unverified",str(exc)[:140] or type(exc).__name__,None,{}
            attempt = db.execute("""SELECT id FROM live_attempts WHERE endpoint=? AND source_key='freehire_global'
                                 AND terminal_at>=? ORDER BY terminal_at DESC LIMIT 1""",(endpoint,cycle)).fetchone()
            if attempt:
                receipt = attempt[0]
        outcome,reason,closed_at,evidence = result
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT job_id FROM listings WHERE source_key=? AND listing_id=?",(KEY,slug)).fetchone()
            if not current or current[0]!=target["job_id"]:
                raise ValueError("Listing changed during status check")
            db.execute("""INSERT INTO israel_status_checks
                (cycle,checked_at,listing_id,job_id,receipt_id,outcome,reason,closed_at,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (cycle,clock(),slug,target["job_id"],receipt,outcome,reason,closed_at,json.dumps(evidence,ensure_ascii=False)))
        if failure:
            raise failure
