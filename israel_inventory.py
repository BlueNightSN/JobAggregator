"""Strict Israel-location collection, independent of the archived worldwide queue."""
from __future__ import annotations
import argparse,json,re,time,hashlib
from dataclasses import dataclass
from urllib.parse import urlencode
from aggregator import Store,DEFAULT_DB,Inventory
from company_catalogue import envelope,EnvelopeFailure
from sources_live import freehire_row,FREEHIRE_SOURCE
from live_collect import LivePermit
from descriptions import agent_url, save, SCHEMA as DESCRIPTION_SCHEMA
BASE="https://freehire.me/api/v1/jobs/search"
KEY="freehire_il_location"
LIMIT=100; MAX_OFFSET=9900
SOURCE={"key":KEY,"label":"FreeHire exact Israel location scope","kind":"aggregator","authoritative_snapshot":False,"verified_provider_snapshot":True}
SCHEMA="""
CREATE TABLE IF NOT EXISTS israel_collections(scope_key TEXT PRIMARY KEY,status TEXT NOT NULL,next_offset INTEGER,
 advertised_total INTEGER,received INTEGER NOT NULL,reason TEXT NOT NULL,updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS israel_pages(scope_key TEXT NOT NULL REFERENCES israel_collections(scope_key),offset INTEGER NOT NULL,
 receipt_id TEXT NOT NULL UNIQUE,endpoint TEXT NOT NULL,observed INTEGER NOT NULL,advertised_total INTEGER,
 valid INTEGER NOT NULL,diagnostic_json TEXT NOT NULL,captured_at REAL NOT NULL,PRIMARY KEY(scope_key,offset));
CREATE TABLE IF NOT EXISTS israel_page_items(scope_key TEXT NOT NULL,item_id TEXT NOT NULL,offset INTEGER NOT NULL,
 PRIMARY KEY(scope_key,item_id),FOREIGN KEY(scope_key,offset) REFERENCES israel_pages(scope_key,offset));
CREATE TABLE IF NOT EXISTS israel_listing_scope(
 source_key TEXT NOT NULL,listing_id TEXT NOT NULL,country_code TEXT NOT NULL,location_kind TEXT NOT NULL,
 receipt_id TEXT NOT NULL,geography_json TEXT NOT NULL,PRIMARY KEY(source_key,listing_id),
 FOREIGN KEY(source_key,listing_id) REFERENCES listings(source_key,listing_id));
CREATE INDEX IF NOT EXISTS israel_listing_kind ON israel_listing_scope(location_kind,source_key,listing_id);
"""
def url(offset=0,*,source_in=(),source_out=()):
    if type(offset) is not int or not 0<=offset<=MAX_OFFSET or offset%LIMIT:raise ValueError("invalid offset")
    if source_in and source_out:raise ValueError("source include/exclude cannot mix")
    values=tuple(source_in or source_out)
    if len(set(values))!=len(values) or any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",v) for v in values):raise ValueError("invalid source partition")
    params=[("countries","IL"),("limit",LIMIT),("offset",offset),("sort","created_at"),("order","asc")]
    params.extend(("source" if source_in else "source_exclude",v) for v in values)
    return BASE+"?"+urlencode(params)
@dataclass(frozen=True)
class Scope:
    source_in:tuple=();source_out:tuple=()
    @property
    def key(self):
        if not self.source_in and not self.source_out:return KEY
        return "israel_partition:"+hashlib.sha256(self.endpoint(0).encode()).hexdigest()[:24]
    def endpoint(self,offset=0):return url(offset,source_in=self.source_in,source_out=self.source_out)
# Country code, not the similar US state abbreviation, is the primary evidence.
US_CONFLICT=re.compile(r"\b(?:illinois|united states(?: of america)?|usa|canada|chicago|springfield|texas|california|new york|florida|wisconsin|indiana|michigan)\b|,\s*(?:IL|US|CA|TX|NY|FL|WI|IN|MI)\b|(?:^|[;|])\s*IL\s*[-:]",re.I)
FOREIGN_CONFLICT=re.compile(r"\b(?:united kingdom|germany|france|india|singapore|australia|poland|netherlands|philippines|mexico|brazil|spain|italy|japan|china)\b",re.I)
ISRAEL_TEXT=re.compile(r"\b(?:israel|tel[ -]aviv|jerusalem|haifa|herzliya|rehovot|ramat[ -]gan|petah[ -]tikva|be['’]?er[ -]sheva|yavne|netanya|ra'anana|rishon[ -]lezion|holon|ashdod|kfar[ -]saba|yokneam|nazareth|lod|ramla)\b|ישראל|תל אביב|ירושלים|חיפה|הרצליה|רחובות|רמת גן|פתח תקווה|באר שבע|נתניה",re.I)
REMOTE_TEXT=re.compile(r"\b(?:remote|worldwide|anywhere|work from home|global)\b",re.I)
def text(x):return x[:4000] if isinstance(x,str) else ""
def strings(x):return tuple(v[:500] for v in x[:100] if isinstance(v,str)) if isinstance(x,list) else ()
def classify(item):
    raw_codes=item.get("countries")
    valid_codes=isinstance(raw_codes,list) and all(isinstance(c,str) and re.fullmatch(r"[A-Za-z]{2}",c) for c in raw_codes)
    countries=tuple(sorted({c.upper() for c in raw_codes})) if valid_codes else ()
    location=text(item.get("location"));work=text(item.get("work_mode")).lower()
    regions=strings(item.get("regions"));cities=strings(item.get("cities"))
    combined=" | ".join((location,*regions,*cities))
    local=bool(ISRAEL_TEXT.search(combined));foreign=bool(US_CONFLICT.search(combined) or FOREIGN_CONFLICT.search(combined))
    evidence={"countries":countries,"countries_reported":strings(raw_codes),"country_codes_valid":valid_codes,"location":location,"work_mode":work,"regions":regions,"cities":cities,
              "explicit_israel_text":local,"foreign_text_conflict":foreign}
    if not countries:return "ambiguous",evidence
    if "IL" not in countries:return "foreign_only",evidence
    if foreign and not (local and len(countries)>1 and not US_CONFLICT.search(location)):
        return "ambiguous",evidence
    if work=="remote" or (REMOTE_TEXT.search(combined) and work not in ("onsite","hybrid")):
        return "remote_eligible",evidence
    if len(countries)>1:
        return ("multi_country" if local and work in ("onsite","hybrid") else "ambiguous"),evidence
    if local:
        return "local_address",evidence
    return "ambiguous",evidence
@dataclass(frozen=True)
class Page:
    endpoint:str;offset:int;total:int|None;rows:tuple;reason:str;diagnostic:dict
    descriptions:dict|None=None

def parse(raw,offset=0,*,scope=Scope(),full=False):
    endpoint=scope.endpoint(offset);rows=[];errors=[];diag={};total=None
    descriptions={}
    if full:endpoint=agent_url(endpoint)
    try:
        items,total,diag=envelope(raw,offset)
        for item in items:
            try:
                if not isinstance(item,dict):raise ValueError("invalid row")
                kind,evidence=classify(item)
                provider_source=item.get("source")
                if (scope.source_in or scope.source_out) and (not isinstance(provider_source,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",provider_source)):raise ValueError("unbound partition source")
                if scope.source_in and provider_source not in scope.source_in:raise ValueError("unbound partition source")
                if scope.source_out and provider_source in scope.source_out:raise ValueError("unbound residual source")
                evidence["provider_source"]=text(provider_source)
                # Invalid/missing structured codes remain ambiguous. Preserve
                # source title and link if the rest of metadata is valid.
                normalized=dict(item)
                if not isinstance(normalized.get("countries"),list) or not all(isinstance(c,str) and re.fullmatch(r"[A-Za-z]{2}",c) for c in normalized["countries"]):normalized["countries"]=[]
                row=freehire_row(normalized)
                rows.append((row,kind,evidence))
                if full:descriptions[row.listing_id]=item.get("description")
            except (TypeError,ValueError,AttributeError):errors.append("invalid listing metadata")
        if len({x[0].listing_id for x in rows})!=len(rows):errors.append("duplicate listing IDs")
    except EnvelopeFailure as e:errors.append(e.reason);diag=e.diagnostic;total=diag.get("total")
    except (TypeError,ValueError,KeyError,AttributeError,UnicodeError):errors.append("invalid response envelope");diag={"code":"unknown_parser_failure"}
    return Page(endpoint,offset,total,tuple(rows),"; ".join(dict.fromkeys(errors)),diag,descriptions if full else None)

class IsraelInventory:
    def __init__(self,store,scope=Scope()):
        self.s=store;self.db=store.db;self.scope=scope;self.db.executescript(SCHEMA)
        self.db.executescript(DESCRIPTION_SCHEMA)
    def state(self):
        row=self.db.execute("SELECT * FROM israel_collections WHERE scope_key=?",(self.scope.key,)).fetchone()
        return dict(row) if row else None
    def plan(self):
        state=self.state()
        if state and (state["status"]!="partial" or state["next_offset"] is None):raise ValueError("Israel collection not resumable")
        return state["next_offset"] if state else 0
    def accept(self,page,receipt,now):
        from collections import Counter
        self.db.execute("BEGIN IMMEDIATE")
        try:
            offset=self.plan()
            expected=self.scope.endpoint(offset)
            if page.descriptions is not None:expected=agent_url(expected)
            if page.offset!=offset or page.endpoint!=expected:raise ValueError("page is not next exact Israel route")
            old=self.state()
            if not old:self.db.execute("INSERT INTO israel_collections VALUES(?,?,?,?,?,?,?)",(self.scope.key,"partial",0,None,0,"",now))
            existing={r[0] for r in self.db.execute("SELECT item_id FROM israel_page_items WHERE scope_key=?",(self.scope.key,))}
            ids=[x[0].listing_id for x in page.rows];counts=Counter(ids)
            fresh={i for i,n in counts.items() if n==1 and i not in existing}
            stable=not old or old["advertised_total"]==page.total
            valid=not page.reason and stable and len(fresh)==len(ids)
            received=(old["received"] if old else 0)+len(fresh)
            total=old["advertised_total"] if old and old["advertised_total"] is not None else page.total
            complete=valid and page.total==offset+len(ids)==received
            next_offset=offset+LIMIT if valid and not complete and offset<MAX_OFFSET else None
            reason=page.reason or ("total changed" if not stable else "overlapping page IDs" if len(fresh)!=len(ids) else "")
            if not complete and next_offset is None and not reason:reason="public paging depth cap; partition required"
            status="complete" if complete else "partial" if next_offset is not None else "held"
            # Store all provider returns as local metadata, but only exact
            # physical-Israel classification enters the dashboard default.
            inv=Inventory(tuple(r for r,_,_ in page.rows if r.listing_id in fresh),False,page.total,reason or "Israel inventory page")
            self.s.ingest(SOURCE,inv,now=now,_in_transaction=True)
            self.db.execute("INSERT INTO israel_pages VALUES(?,?,?,?,?,?,?,?,?)",(self.scope.key,offset,receipt,page.endpoint,len(ids),page.total,int(valid),json.dumps(page.diagnostic,sort_keys=True),now))
            for row,kind,evidence in page.rows:
                if row.listing_id not in fresh:continue
                self.db.execute("INSERT INTO israel_page_items VALUES(?,?,?)",(self.scope.key,row.listing_id,offset))
                self.db.execute("INSERT INTO israel_listing_scope VALUES(?,?,?,?,?,?) ON CONFLICT(source_key,listing_id) DO UPDATE SET country_code=excluded.country_code,location_kind=excluded.location_kind,receipt_id=excluded.receipt_id,geography_json=excluded.geography_json",(KEY,row.listing_id,"IL" if "IL" in evidence["countries"] else "",kind,receipt,json.dumps(evidence,ensure_ascii=False)))
            if page.descriptions is not None:
                for row,kind,_ in page.rows:
                    if row.listing_id in fresh and kind in ("local_address","multi_country"):
                        save(self.db,row,page.descriptions[row.listing_id] if valid else None,receipt,page.endpoint,now)
            self.db.execute("UPDATE israel_collections SET status=?,next_offset=?,advertised_total=?,received=?,reason=?,updated_at=? WHERE scope_key=?",(status,next_offset,total,received,reason,now,self.scope.key))
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return self.state()

def collect_page(store,*,clock=time.time,opener_factory=None,scope=Scope()):
    c=IsraelInventory(store,scope);offset=c.plan();endpoint=agent_url(scope.endpoint(offset))
    permit=LivePermit(store.db,FREEHIRE_SOURCE["key"],endpoint,clock=clock,opener_factory=opener_factory,company_bulk=True)
    if not permit.reserve(endpoint):return {"status":"held","reason":"provider pacing, prior attempt or uncertain reservation"}
    try:r=permit.transport(endpoint)
    except Exception:return {"status":"held","reason":"transport uncertain; no replay","attempt_id":permit.attempt}
    if r.status!=200:return {"status":"held","reason":"HTTP "+str(r.status)+"; no replay","attempt_id":permit.attempt}
    saved=store.db.execute("SELECT endpoint,state,http_status FROM live_attempts WHERE id=?",(permit.attempt,)).fetchone()
    if not saved or tuple(saved)!=(endpoint,"received",200):raise RuntimeError("exact terminal receipt missing")
    p=parse(r.body,offset,scope=scope,full=True)
    out=c.accept(p,permit.attempt,clock());out.update(attempt_id=permit.attempt,endpoint=endpoint,page_diagnostic=p.diagnostic)
    out["classification_counts"]={x[0]:x[1] for x in store.db.execute("SELECT location_kind,count(*) FROM israel_listing_scope GROUP BY location_kind")}
    return out

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--approved-one-get",action="store_true",required=True)
    p.parse_args(argv)
    from bulk_queue import process_lock
    with process_lock(DEFAULT_DB.parent/"israel-collect.lock"):
        s=Store(DEFAULT_DB)
        try:print(json.dumps(collect_page(s),indent=2));return 0
        finally:s.close()
if __name__=="__main__":raise SystemExit(main())




