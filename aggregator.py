"""Local, offline-first job inventory aggregator. No network or application actions."""
from __future__ import annotations
import argparse
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit, unquote_plus
import json
import sqlite3
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parent
DEFAULT_DB=ROOT/"data"/"jobs.sqlite3"
TRACKING = {"utm_source","utm_medium","utm_campaign","utm_content","utm_term","utm_id","fbclid","gclid"}

def canonical_url(value: str) -> str:
    u = urlsplit(value.strip())
    if u.scheme.lower() not in ("http","https") or not u.hostname or u.username or u.password:
        raise ValueError("valid public HTTP(S) job URL required")
    scheme=u.scheme.lower()
    host=u.hostname.lower()
    if ":" in host: host="["+host+"]"
    port=u.port
    if port and (scheme,port) not in (("https",443),("http",80)): host+=":"+str(port)
    # Do not normalize path or reorder unknown parameters; both can identify jobs.
    # Keep exact escaping of non-tracking query segments.
    pairs=[x for x in u.query.split("&") if x and unquote_plus(x.split("=",1)[0]).lower() not in TRACKING]
    return urlunsplit((scheme,host,u.path or "/", "&".join(pairs),""))

@dataclass(frozen=True)
class Listing:
    listing_id: str
    employer: str
    title: str
    url: str
    location: str = ""
    employer_key: str = ""
    requisition_id: str = ""
    description: str = ""
    def __post_init__(self):
        if not all(isinstance(x,str) for x in asdict(self).values()):
            raise ValueError("listing fields must be strings")
        if not all(x.strip() for x in (self.listing_id,self.employer,self.title,self.url)):
            raise ValueError("listing_id/employer/title/url required")
        canonical_url(self.url)
        if bool(self.employer_key)!=bool(self.requisition_id):
            raise ValueError("exact employer key and requisition must be supplied together")

@dataclass(frozen=True)
class Inventory:
    rows: tuple[Listing,...]
    terminal: bool = False
    advertised_total: int|None = None
    error: str = ""
    @property
    def complete(self):
        return (self.terminal is True and type(self.advertised_total) is int
                and self.advertised_total >= 0 and self.advertised_total==len(self.rows)
                and len({x.listing_id for x in self.rows})==len(self.rows) and not self.error)

class Adapter(Protocol):
    def collect(self) -> Inventory: ...

class JsonAdapter:
    """Local data export adapter; no network. Completeness depends on source config."""
    def __init__(self,path: Path): self.path=path
    def collect(self):
        doc=json.loads(self.path.read_text(encoding="utf-8-sig"))
        if isinstance(doc,list): doc={"rows":doc}
        rows=[]; errors=[]
        for i,row in enumerate(doc["rows"]):
            try: rows.append(Listing(**row))
            except (TypeError,ValueError,KeyError,IndexError): errors.append(str(i+1))
        return Inventory(tuple(rows),doc.get("terminal") is True,doc.get("advertised_total"),
                         "invalid rows: "+", ".join(errors) if errors else str(doc.get("error","")))

ADAPTERS={"json": JsonAdapter}

SCHEMA="""
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS sources(
 key TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL,
 authority INTEGER NOT NULL DEFAULT 0, snapshot_verified INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, source_key TEXT NOT NULL REFERENCES sources(key),
 captured_at REAL NOT NULL, status TEXT NOT NULL, observed INTEGER NOT NULL,
 advertised_total INTEGER, error TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS listings(
 source_key TEXT NOT NULL REFERENCES sources(key), listing_id TEXT NOT NULL,
 job_id TEXT NOT NULL REFERENCES jobs(id), employer TEXT NOT NULL, title TEXT NOT NULL,
 url TEXT NOT NULL, canonical_url TEXT NOT NULL, location TEXT NOT NULL,
 employer_key TEXT NOT NULL, requisition_id TEXT NOT NULL, description TEXT NOT NULL,
 raw_json TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
 last_run TEXT NOT NULL REFERENCES runs(id), status TEXT NOT NULL,
 PRIMARY KEY(source_key,listing_id));
CREATE TABLE IF NOT EXISTS observations(run_id TEXT NOT NULL REFERENCES runs(id), row_index INTEGER NOT NULL, source_key TEXT NOT NULL, listing_id TEXT NOT NULL, job_id TEXT REFERENCES jobs(id), raw_json TEXT NOT NULL, PRIMARY KEY(run_id,row_index));
CREATE INDEX IF NOT EXISTS listings_url ON listings(canonical_url);
CREATE INDEX IF NOT EXISTS listings_req ON listings(employer_key,requisition_id);
"""

class Store:
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        if "snapshot_verified" not in {x[1] for x in self.db.execute("PRAGMA table_info(sources)") }:
            self.db.execute("ALTER TABLE sources ADD COLUMN snapshot_verified INTEGER NOT NULL DEFAULT 0")
            self.db.commit()
    def close(self): self.db.close()
    def _job_for(self,source,row,url,now):
        old=self.db.execute("SELECT job_id,employer_key,requisition_id FROM listings WHERE source_key=? AND listing_id=?",(source,row.listing_id)).fetchone()
        old_conflict=old and row.employer_key and old["employer_key"] and (row.employer_key,row.requisition_id)!=(old["employer_key"],old["requisition_id"])
        if old and not old_conflict:return old["job_id"]
        hits=self.db.execute("""SELECT DISTINCT job_id,employer_key,requisition_id
            FROM listings WHERE canonical_url=? OR
            (?<>'' AND employer_key=? AND requisition_id=?)""",
            (url,row.employer_key,row.employer_key,row.requisition_id)).fetchall()
        candidates=set(); conflicted=set()
        for h in hits:
            # An explicit disagreement in trusted requisition identities makes
            # URL equality inconclusive; preserve instead of false merge.
            if row.employer_key and h["employer_key"] and (row.employer_key,row.requisition_id)!=(h["employer_key"],h["requisition_id"]):
                conflicted.add(h["job_id"]);continue
            candidates.add(h["job_id"])
        if row.employer_key:
            for jid in candidates:
                identities=self.db.execute("SELECT employer_key,requisition_id FROM listings WHERE job_id=? AND employer_key<>''",(jid,)).fetchall()
                if any((h["employer_key"],h["requisition_id"])!=(row.employer_key,row.requisition_id) for h in identities):conflicted.add(jid)
        candidates-=conflicted
        if old_conflict:candidates.discard(old["job_id"])
        if len(candidates)==1:return candidates.pop()
        jid=uuid.uuid4().hex
        self.db.execute("INSERT INTO jobs VALUES(?,?)",(jid,now))
        return jid
    def ingest(self,source,inventory,*,now=None,_in_transaction=False):
        now=time.time() if now is None else now
        key=source["key"]; label=source["label"]; kind=source["kind"]
        if not isinstance(key,str) or not key or not isinstance(label,str) or not label:
            raise ValueError("source key and label required")
        authority=source.get("authoritative_snapshot") is True
        provider_verified=source.get("verified_provider_snapshot") is True
        rid=uuid.uuid4().hex
        complete=(authority or provider_verified) and inventory.complete
        status="complete" if complete else "partial"
        duplicates=len({r.listing_id for r in inventory.rows})!=len(inventory.rows)
        error=inventory.error or ("duplicate listing IDs" if duplicates else "" if complete else "completeness not established")
        if _in_transaction and not self.db.in_transaction:raise RuntimeError("caller transaction required")
        if not _in_transaction:self.db.execute("BEGIN IMMEDIATE")
        try:
            existing=self.db.execute("SELECT kind,authority,snapshot_verified FROM sources WHERE key=?",(key,)).fetchone()
            if existing and (existing["kind"]!=kind or bool(existing["authority"])!=authority or bool(existing["snapshot_verified"])!=provider_verified):
                raise ValueError("source identity/policy changed; use a new source key")
            self.db.execute("INSERT OR IGNORE INTO sources(key,label,kind,authority,snapshot_verified) VALUES(?,?,?,?,?)",(key,label,kind,int(authority),int(provider_verified)))
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)",(rid,key,now,status,len(inventory.rows),inventory.advertised_total,error))
            seen=set()
            for row_index,row in enumerate(inventory.rows):
                if row.listing_id in seen:
                    self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)",(rid,row_index,key,row.listing_id,None,json.dumps(asdict(row),ensure_ascii=False)))
                    continue
                seen.add(row.listing_id); url=canonical_url(row.url)
                job=self._job_for(key,row,url,now)
                self.db.execute("""INSERT INTO listings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(source_key,listing_id) DO UPDATE SET job_id=excluded.job_id,employer=excluded.employer,title=excluded.title,
                  url=excluded.url,canonical_url=excluded.canonical_url,location=excluded.location,
                  employer_key=excluded.employer_key,requisition_id=excluded.requisition_id,
                  description=CASE WHEN listings.source_key='freehire_il_location' AND trim(listings.description)<>''
                    THEN listings.description ELSE excluded.description END,raw_json=excluded.raw_json,last_seen=excluded.last_seen,
                  last_run=excluded.last_run,status='open'""",
                  (key,row.listing_id,job,row.employer,row.title,row.url,url,row.location,row.employer_key,
                   row.requisition_id,row.description,json.dumps(asdict(row),ensure_ascii=False),now,now,rid,"open"))
                self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)",(rid,row_index,key,row.listing_id,job,json.dumps(asdict(row),ensure_ascii=False)))
            if complete and authority:
                self.db.execute("UPDATE listings SET status='not_listed' WHERE source_key=? AND last_run<>?",(key,rid))
            if not _in_transaction:self.db.commit()
        except BaseException:
            if not _in_transaction:self.db.rollback()
            raise
        return {"source":key,"run_id":rid,"status":status,"observed":len(inventory.rows),"error":error}
    def listings(self,include_missing=False):
        sql="""SELECT l.*,s.label AS source_label FROM listings l JOIN sources s ON l.source_key=s.key"""
        if not include_missing:sql+=" WHERE l.status='open'"
        sql+=" ORDER BY l.employer,l.title,l.source_key,l.listing_id"
        return [dict(x) for x in self.db.execute(sql)]
    def stats(self):
        return dict(self.db.execute("""SELECT
          (SELECT count(*) FROM sources) AS sources,
          (SELECT count(*) FROM listings WHERE status='open') AS open_listings,
          (SELECT count(DISTINCT job_id) FROM listings WHERE status='open') AS unique_open_jobs,
          (SELECT count(*) FROM listings WHERE status='not_listed') AS not_listed,
          (SELECT count(*) FROM runs WHERE status='complete') AS complete_runs,
          (SELECT count(*) FROM runs WHERE status='partial') AS partial_runs,
          (SELECT count(*) FROM observations WHERE job_id IS NULL) AS unresolved_observations""").fetchone())

def load_config(path):
    doc=json.loads(path.read_text(encoding="utf-8-sig"))
    sources=doc["sources"]
    if len({x["key"] for x in sources})!=len(sources):raise ValueError("duplicate source keys")
    return sources

def emit(value):print(json.dumps(value,ensure_ascii=False,indent=2))
def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,default=DEFAULT_DB)
    sub=p.add_subparsers(dest="command",required=True)
    rd=sub.add_parser("run");rd.add_argument("--config",type=Path,default=ROOT/"sources.json");rd.add_argument("--source")
    imp=sub.add_parser("import");imp.add_argument("path",type=Path);imp.add_argument("--source",required=True);imp.add_argument("--label",required=True)
    li=sub.add_parser("list");li.add_argument("--all",action="store_true")
    sub.add_parser("stats")
    a=p.parse_args(argv)
    a.db.parent.mkdir(parents=True,exist_ok=True)
    s=Store(a.db)
    try:
        if a.command=="run":
            sources=load_config(a.config)
            selected=[x for x in sources if not a.source or a.source==x["key"]]
            if not selected:raise ValueError("no matching configured source")
            if a.db.resolve()==DEFAULT_DB.resolve() and any(x["key"].startswith("fixture-") for x in selected):
                raise ValueError("synthetic fixtures require a separate --db path")
            result=[]
            for source in selected:
                if source["kind"] not in ADAPTERS:raise ValueError("unsupported adapter kind: "+source["kind"])
                try: inv=ADAPTERS[source["kind"]](a.config.parent/source["path"]).collect()
                except (OSError,ValueError,TypeError,KeyError) as e: inv=Inventory((),error=type(e).__name__)
                result.append(s.ingest(source,inv))
            emit(result)
        elif a.command=="import":
            source={"key":a.source,"label":a.label,"kind":"json","authoritative_snapshot":False}
            emit(s.ingest(source,JsonAdapter(a.path).collect()))
        elif a.command=="list":emit(s.listings(a.all))
        else:emit(s.stats())
        return 0
    except (ValueError,OSError,TypeError,KeyError,sqlite3.Error) as e:
        print(str(e),file=sys.stderr);return 2
    finally:s.close()
if __name__=="__main__":raise SystemExit(main())








