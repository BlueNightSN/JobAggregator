"""Company-level Israel scope, durable bulk page progress. No network by default."""
from __future__ import annotations
from dataclasses import dataclass,field
from collections import Counter
from urllib.parse import urlencode,urlsplit
import hashlib,json,re,time
from aggregator import Inventory,Store
from sources_live import doc,txt,integer,freehire_row,require
BASE="https://freehire.me/api/v1/"
LIMIT=100
MAX_OFFSET=9900
DISCOVERY={"hiring_il":("countries","IL"),"hq_il":("hq_country","IL")}
SCHEMA="""
CREATE TABLE IF NOT EXISTS company_catalog(
 company_key TEXT PRIMARY KEY,provider TEXT NOT NULL,slug TEXT NOT NULL,
 name TEXT NOT NULL,domain TEXT NOT NULL,israel_status TEXT NOT NULL,
 evidence_kind TEXT NOT NULL,evidence_url TEXT NOT NULL,evidence_note TEXT NOT NULL,
 updated_at REAL NOT NULL,advertised_jobs INTEGER NOT NULL,UNIQUE(provider,slug));
CREATE TABLE IF NOT EXISTS company_evidence(
 company_key TEXT NOT NULL REFERENCES company_catalog(company_key),kind TEXT NOT NULL,
 endpoint TEXT NOT NULL,receipt_id TEXT NOT NULL,observed_at REAL NOT NULL,
 PRIMARY KEY(company_key,kind,receipt_id));
CREATE TABLE IF NOT EXISTS company_listing_scope(
 source_key TEXT NOT NULL,listing_id TEXT NOT NULL,company_key TEXT NOT NULL REFERENCES company_catalog(company_key),
 PRIMARY KEY(source_key,listing_id),FOREIGN KEY(source_key,listing_id) REFERENCES listings(source_key,listing_id));
CREATE TABLE IF NOT EXISTS company_collections(
 collection_key TEXT PRIMARY KEY,kind TEXT NOT NULL,slugs_json TEXT NOT NULL,
 status TEXT NOT NULL,next_offset INTEGER,advertised_total INTEGER,received INTEGER NOT NULL,
 updated_at REAL NOT NULL,reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS company_pages(
 collection_key TEXT NOT NULL REFERENCES company_collections(collection_key),offset INTEGER NOT NULL,
 receipt_id TEXT NOT NULL UNIQUE,endpoint TEXT NOT NULL,observed INTEGER NOT NULL,
 advertised_total INTEGER,valid INTEGER NOT NULL,captured_at REAL NOT NULL,run_id TEXT,
 PRIMARY KEY(collection_key,offset));
CREATE TABLE IF NOT EXISTS company_page_diagnostics(receipt_id TEXT PRIMARY KEY REFERENCES company_pages(receipt_id), diagnostic_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS company_page_items(
 collection_key TEXT NOT NULL, item_id TEXT NOT NULL, offset INTEGER NOT NULL,
 PRIMARY KEY(collection_key,item_id),FOREIGN KEY(collection_key,offset) REFERENCES company_pages(collection_key,offset));
CREATE INDEX IF NOT EXISTS company_scope_company ON company_listing_scope(company_key);
CREATE INDEX IF NOT EXISTS company_status ON company_catalog(israel_status,slug);
CREATE INDEX IF NOT EXISTS listing_status_job ON listings(status,job_id);
CREATE INDEX IF NOT EXISTS listing_recent ON listings(last_seen DESC,source_key,listing_id);
CREATE INDEX IF NOT EXISTS listing_employer ON listings(employer COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS listing_title ON listings(title COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS listing_location ON listings(location COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS runs_source_recent ON runs(source_key,captured_at DESC);
"""
def slug_ok(x):return isinstance(x,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,250}",x) is not None
def offset_ok(x):return integer(x) and x%LIMIT==0 and x<=MAX_OFFSET
def company_key(slug):
    require(slug_ok(slug),"invalid company slug")
    return "freehire:"+slug
def discovery_url(kind,offset=0):
    require(kind in DISCOVERY and offset_ok(offset),"invalid discovery scope")
    return BASE+"companies?"+urlencode([DISCOVERY[kind],("limit",LIMIT),("offset",offset)])
def group_slugs(slugs):
    s=tuple(sorted(set(slugs)))
    require(0<len(s)<=20 and all(slug_ok(x) for x in s),"invalid company group")
    return s
def jobs_url(slugs,offset=0,*,stable_order=True):
    require(offset_ok(offset),"invalid jobs offset")
    params=[("company_slug",s) for s in group_slugs(slugs)]+[("limit",LIMIT),("offset",offset)]
    if stable_order:params += [("sort","created_at"),("order","asc")]
    return BASE+"jobs/search?"+urlencode(params)
def group_key(slugs):
    return "companies:"+hashlib.sha256(json.dumps(group_slugs(slugs),separators=(",",":")).encode()).hexdigest()[:24]
@dataclass(frozen=True)
class Company:
    slug:str;name:str;domain:str;hq_country:str;job_count:int
@dataclass(frozen=True)
class Page:
    endpoint:str;offset:int;total:int|None;items:tuple
    error:str=""
    diagnostic:dict=field(default_factory=dict)
    @property
    def valid(self):return not self.error
    @property
    def terminal(self):return self.valid and self.total==self.offset+len(self.items)
class EnvelopeFailure(ValueError):
    def __init__(self,code,reason,diagnostic=None):
        super().__init__(reason);self.reason=reason;self.diagnostic={"code":code,**(diagnostic or {})}
def envelope(raw,offset):
    """Preserve only structural diagnostics, never untrusted body values."""
    try:x=doc(raw)
    except (TypeError,ValueError,UnicodeError,RecursionError) as e:
        code="duplicate_json_key" if str(e)=="duplicate JSON key" else "body_encoding_or_json"
        raise EnvelopeFailure(code,"invalid response JSON or encoding",{"bytes":len(raw) if isinstance(raw,bytes) else None}) from None
    meta=x.get("meta");items=x.get("data")
    shape={"meta_object":type(meta) is dict,"data_array":type(items) is list,
           "provider_error_field":"error" in x}
    if "error" in x:raise EnvelopeFailure("provider_error_field","provider error envelope",shape)
    if type(meta) is not dict or type(items) is not list:
        raise EnvelopeFailure("missing_shape","missing response data/meta",shape)
    total=meta.get("total");limit=meta.get("limit");returned_offset=meta.get("offset")
    structure={**shape,"data_count":len(items),"total":total if integer(total) else None,
               "limit":limit if integer(limit) else None,"offset":returned_offset if integer(returned_offset) else None,
               "requested_offset":offset,"ignored_filter":bool(meta.get("ignored_params") or meta.get("ignored_values")),
               "lower_bound":meta.get("total_is_lower_bound") if type(meta.get("total_is_lower_bound")) is bool else None}
    if not (integer(total) and type(limit) is int and limit==LIMIT and type(returned_offset) is int and returned_offset==offset):
        raise EnvelopeFailure("pagination_contract","invalid pagination metadata",structure)
    flag=meta.get("total_is_lower_bound")
    if structure["ignored_filter"] or flag is True or type(flag) not in (type(None),bool):
        raise EnvelopeFailure("scope_or_total_unknown","scope or exact total not established",structure)
    if not (offset<=total and len(items)==min(LIMIT,total-offset)):
        raise EnvelopeFailure("page_count_mismatch","page count inconsistent with exact pagination",structure)
    return items,total,{"code":"valid_envelope",**structure}
def parse_discovery(raw,kind,offset=0):
    endpoint=discovery_url(kind,offset);rows=[];total=None;errors=[];diagnostic={}
    try:
        items,total,diagnostic=envelope(raw,offset)
        for item in items:
            try:
                slug=item.get("slug");require(slug_ok(slug),"invalid slug")
                name=txt(item.get("name"))
                website=txt(item.get("website"),False)
                domain=""
                if website:
                    u=urlsplit(website if "://" in website else "https://"+website)
                    require(u.scheme in ("http","https") and u.hostname and not u.username and not u.password,"invalid company website")
                    domain=u.hostname.lower()
                count=item.get("job_count");require(integer(count),"invalid advertised job count")
                hq=txt(item.get("hq_country"),False).upper()
                require(kind!="hq_il" or hq=="IL","HQ scope not corroborated")
                rows.append(Company(slug,name,domain,hq,count))
            except (TypeError,ValueError,AttributeError):errors.append("invalid company metadata")
        if len({x.slug for x in rows})!=len(rows):errors.append("duplicate company slug")
    except EnvelopeFailure as e:errors.append(e.reason);diagnostic=e.diagnostic;total=diagnostic.get("total")
    except (TypeError,ValueError,KeyError,AttributeError,UnicodeError):errors.append("invalid discovery envelope");diagnostic={"code":"unknown_parser_failure"}
    return Page(endpoint,offset,total,tuple(rows),"; ".join(dict.fromkeys(errors)),diagnostic)
def parse_jobs(raw,slugs,offset=0,*,stable_order=True):
    slugs=group_slugs(slugs);endpoint=jobs_url(slugs,offset,stable_order=stable_order);rows=[];total=None;errors=[];diagnostic={}
    try:
        items,total,diagnostic=envelope(raw,offset)
        for item in items:
            try:
                slug=item.get("company_slug");require(slug in slugs,"unbound company slug")
                row=freehire_row(item);rows.append((slug,row))
            except (TypeError,ValueError,AttributeError):errors.append("invalid or unbound job metadata")
        if len({r.listing_id for _,r in rows})!=len(rows):errors.append("duplicate listing id")
    except EnvelopeFailure as e:errors.append(e.reason);diagnostic=e.diagnostic;total=diagnostic.get("total")
    except (TypeError,ValueError,KeyError,AttributeError,UnicodeError):errors.append("invalid jobs envelope");diagnostic={"code":"unknown_parser_failure"}
    return Page(endpoint,offset,total,tuple(rows),"; ".join(dict.fromkeys(errors)),diagnostic)

class Catalogue:
    def __init__(self,store):
        self.store=store;self.db=store.db;self.db.executescript(SCHEMA)
    def state(self,key):
        row=self.db.execute("SELECT * FROM company_collections WHERE collection_key=?",(key,)).fetchone()
        return dict(row) if row else None
    def plan(self,kind,slugs=()):
        if kind in DISCOVERY:key=kind;slugs=()
        else:
            require(kind=="jobs","invalid collection kind")
            slugs=group_slugs(slugs);key=group_key(slugs)
            for s in slugs:
                require(self.db.execute("SELECT 1 FROM company_catalog WHERE company_key=? AND israel_status IN ('verified','candidate')",(company_key(s),)).fetchone(),"company scope evidence missing")
        old=self.state(key)
        if old:
            require(old["status"]=="partial" and old["next_offset"] is not None,"collection not resumable")
            offset=old["next_offset"]
        else:offset=0
        stable_order=True
        if kind=="jobs" and old:
            first=self.db.execute("SELECT endpoint FROM company_pages WHERE collection_key=? AND offset=0",(key,)).fetchone()
            require(first and first[0] in (jobs_url(slugs,0),jobs_url(slugs,0,stable_order=False)),"existing group ordering evidence missing")
            stable_order=first[0]==jobs_url(slugs,0)
        endpoint=jobs_url(slugs,offset,stable_order=stable_order) if kind=="jobs" else discovery_url(kind,offset)
        return key,offset,endpoint
    def eligible(self,limit=20):
        require(type(limit) is int and 1<=limit<=20,"invalid group size")
        # Exclude companies already part of a submitted jobs group, including held.
        groups=self.db.execute("SELECT slugs_json FROM company_collections WHERE kind='jobs'").fetchall()
        used={x for g in groups for x in json.loads(g[0])}
        slugs=[r[0] for r in self.db.execute("SELECT slug FROM company_catalog WHERE israel_status IN ('verified','candidate') ORDER BY slug") if r[0] not in used]
        return tuple(slugs[:limit])
    def _record_company(self,item,kind,receipt,endpoint,now):
        key=company_key(item.slug)
        # HQ in Israel is strong provider evidence. Hiring in Israel alone is a
        # candidate, not proof of local operations (may be remote or agency).
        verified=item.hq_country=="IL"
        status="verified" if verified else "candidate"
        evidence="provider_hq_il" if verified else "provider_open_il_jobs"
        observed_evidence=evidence
        note="Provider reports HQ in Israel" if verified else "Provider advertises jobs in Israel; operating presence not established"
        old=self.db.execute("SELECT * FROM company_catalog WHERE company_key=?",(key,)).fetchone()
        if old and old["israel_status"]=="verified" and not verified:
            status=old["israel_status"];evidence=old["evidence_kind"];endpoint_for_company=old["evidence_url"];note=old["evidence_note"]
        else:endpoint_for_company=endpoint
        self.db.execute("""INSERT INTO company_catalog VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(company_key) DO UPDATE SET name=excluded.name,domain=CASE WHEN excluded.domain<>'' THEN excluded.domain ELSE domain END,
              israel_status=excluded.israel_status,evidence_kind=excluded.evidence_kind,evidence_url=excluded.evidence_url,
              evidence_note=excluded.evidence_note,updated_at=excluded.updated_at,advertised_jobs=excluded.advertised_jobs""",
            (key,"freehire",item.slug,item.name,item.domain,status,evidence,endpoint_for_company,note,now,item.job_count))
        self.db.execute("INSERT OR IGNORE INTO company_evidence VALUES(?,?,?,?,?)",(key,observed_evidence,endpoint,receipt,now))
    def accept(self,kind,page,receipt,*,slugs=(),now=None):
        """Atomic durable page + normalized listing ingestion. No implicit replay."""
        now=time.time() if now is None else now
        require(isinstance(receipt,str) and bool(receipt),"receipt required")
        key,offset,endpoint=self.plan(kind,slugs)
        require((page.offset,page.endpoint)==(offset,endpoint),"page not next exact collection")
        slugs=group_slugs(slugs) if kind=="jobs" else ()
        ids=[x[1].listing_id if kind=="jobs" else x.slug for x in page.items]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # Recompute within the writer transaction, not from a stale plan.
            require(self.plan(kind,slugs)==(key,offset,endpoint),"collection advanced")
            old=self.state(key)
            if not old:
                self.db.execute("INSERT INTO company_collections VALUES(?,?,?,?,?,?,?,?,?)",(key,kind,json.dumps(slugs),"partial",0,None,0,now,""))
            previous=old["received"] if old else 0
            total_stable=not old or old["advertised_total"]==page.total
            existing={r[0] for r in self.db.execute("SELECT item_id FROM company_page_items WHERE collection_key=?",(key,))}
            unique=len(set(ids))==len(ids) and not existing.intersection(ids)
            valid=page.valid and total_stable and unique
            reason=page.error or ("total changed" if not total_stable else "overlapping page IDs" if not unique else "")
            counts=Counter(ids)
            clean_ids={i for i,n in counts.items() if n==1 and i not in existing}
            received=previous+len(clean_ids)
            complete=valid and page.terminal and received==page.total
            next_offset=offset+LIMIT if valid and not complete and offset<MAX_OFFSET and page.total is not None else None
            if not complete and next_offset is None and not reason:reason="public deep paging cap or missing terminal proof"
            state="complete" if complete else "partial" if next_offset is not None else "held"
            run_id=None
            if kind=="jobs":
                # Every page is non-authoritative for employer closure; whole
                # collection completeness is represented separately.
                source={"key":key,"label":"FreeHire Israel-scoped company group (worldwide jobs)","kind":"aggregator","authoritative_snapshot":False,"verified_provider_snapshot":True}
                rows=tuple(x[1] for x in page.items if x[1].listing_id in clean_ids)
                inv=Inventory(rows,False,page.total,reason or "company collection page")
                run=self.store.ingest(source,inv,now=now,_in_transaction=True);run_id=run["run_id"]
                for slug,row in page.items:
                    if row.listing_id not in clean_ids:continue
                    self.db.execute("INSERT OR IGNORE INTO company_listing_scope VALUES(?,?,?)",(key,row.listing_id,company_key(slug)))
            else:
                for item in page.items:
                    if item.slug in clean_ids:self._record_company(item,kind,receipt,endpoint,now)
            self.db.execute("INSERT INTO company_pages VALUES(?,?,?,?,?,?,?,?,?)",(key,offset,receipt,endpoint,len(page.items),page.total,int(valid),now,run_id))
            self.db.execute("INSERT INTO company_page_diagnostics VALUES(?,?)",(receipt,json.dumps(page.diagnostic,sort_keys=True)))
            for itemid in clean_ids:self.db.execute("INSERT INTO company_page_items VALUES(?,?,?)",(key,itemid,offset))
            expected=old["advertised_total"] if old and old["advertised_total"] is not None else page.total
            self.db.execute("UPDATE company_collections SET status=?,next_offset=?,advertised_total=?,received=?,updated_at=?,reason=? WHERE collection_key=?",(state,next_offset,expected,received,now,reason,key))
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return self.state(key)






