"""Metadata-only public provider adapters. No network implementation, credentials,
automatic pagination, retries, ranking, application, or employer authority.
Caller injects a separately approved exact-URL transport and permit gate.

FreeHire: https://freehire.me/docs/api.md and https://freehire.me/terms
Remotive: https://remotive.com/remote-jobs/api (24h delay; max 4/day advised)
"""
from __future__ import annotations
from dataclasses import dataclass
from urllib.parse import urlsplit
import json,re
from aggregator import Inventory,Listing

FREEHIRE_BASE="https://freehire.me/api/v1/jobs/search?limit=100&offset="
REMOTIVE_URL="https://remotive.com/api/remote-jobs"
PAGE_SIZE=100
MAX_OFFSET=9900
MAX_BYTES=32_000_000
FREEHIRE_SOURCE={"key":"freehire_global","label":"FreeHire (personal provider snapshot)","kind":"aggregator","authoritative_snapshot":False,"verified_provider_snapshot":True}
REMOTIVE_SOURCE={"key":"remotive","label":"Remotive (24h delayed provider snapshot)","kind":"aggregator","authoritative_snapshot":False,"verified_provider_snapshot":True}

@dataclass(frozen=True)
class Response:
    endpoint:str
    status:int
    body:bytes

@dataclass(frozen=True)
class FreeHirePage:
    inventory:Inventory
    offset:int
    next_offset:int|None
    provider_page_terminal:bool
    # True only for exact valid scope, never employer-level authority.
    metadata_scope_valid:bool

def require(v,msg):
    if not v:raise ValueError(msg)
def integer(n):return type(n) is int and n>=0
def txt(v,required=True):
    if v is None and not required:return ""
    require(isinstance(v,str),"non-string metadata")
    s=" ".join(v.split())
    require((bool(s) or not required) and len(s)<=4000,"invalid metadata text")
    return s
def doc(body):
    require(type(body) is bytes and 0<len(body)<=MAX_BYTES,"body outside byte budget")
    def obj(pairs):
        d={}
        for k,v in pairs:
            require(k not in d,"duplicate JSON key");d[k]=v
        return d
    x=json.loads(body.decode("utf-8-sig"),object_pairs_hook=obj)
    require(type(x) is dict,"invalid response envelope")
    return x
def exact_offset(offset):
    return integer(offset) and offset<=MAX_OFFSET and offset%PAGE_SIZE==0
def freehire_url(offset=0):
    require(exact_offset(offset),"offset outside documented public bound")
    return FREEHIRE_BASE+str(offset)
def failed(msg,rows=(),total=None):return Inventory(tuple(rows),False,total,msg)
def dedupe(rows):
    counts={}
    for r in rows:counts[r.listing_id]=counts.get(r.listing_id,0)+1
    return tuple(r for r in rows if counts[r.listing_id]==1),any(c>1 for c in counts.values())
def freehire_row(x):
    require(type(x) is dict,"invalid FreeHire row")
    slug=txt(x.get("public_slug"));require(re.fullmatch(r"[A-Za-z0-9_-]{1,250}",slug),"invalid public slug")
    employer=txt(x.get("company"));title=txt(x.get("title"))
    location=txt(x.get("location"),False)
    raw=x.get("countries")
    require(type(raw) is list and all(type(c) is str and re.fullmatch(r"[A-Za-z]{2}",c) for c in raw),"invalid country codes")
    codes=tuple(sorted({c.upper() for c in raw}))
    # Preserve reported multi-country scope, don't infer eligibility from label.
    location=location+(" ["+", ".join(codes)+"]" if codes else "")
    target="https://freehire.me/jobs/"+slug
    # Public listing permalink only; never resolve apply_url or paid original URL.
    # Adzuna has explicit additional provider attribution in FreeHire docs.
    credit=""
    adzuna=x.get("source")=="adzuna" or x.get("source_name")=="Adzuna"
    if adzuna:
        source=x.get("source_url") or x.get("url")
        require(isinstance(source,str),"missing Adzuna attribution")
        u=urlsplit(source)
        require(u.scheme=="https" and u.hostname and not u.username and not u.password and not u.fragment,"invalid Adzuna attribution URL")
        credit="Adzuna source: "+source
    return Listing(slug,employer,title,target,location.strip(),description=credit)

def parse_freehire(body,offset=0):
    if not exact_offset(offset):
        return FreeHirePage(failed("offset outside documented public bound"),offset,None,False,False)
    rows=[];problems=[];total=None
    try:
        x=doc(body);require("error" not in x,"provider error response")
        data=x.get("data");meta=x.get("meta")
        require(type(data) is list and type(meta) is dict,"missing data/meta")
        total=meta.get("total")
        require(integer(total) and type(meta.get("limit")) is int and meta["limit"]==PAGE_SIZE and type(meta.get("offset")) is int and meta["offset"]==offset,"invalid pagination metadata")
        require(len(data)<=PAGE_SIZE,"returned page exceeds limit")
        if meta.get("ignored_params") or meta.get("ignored_values") or meta.get("total_is_lower_bound") is True:
            problems.append("filter or exact total not established")
        if meta.get("total_is_lower_bound") not in (None,False,True) or type(meta.get("total_is_lower_bound")) not in (type(None),bool):
            problems.append("invalid lower-bound flag")
        if len(data)!=min(PAGE_SIZE,max(0,total-offset)) or offset>total:
            problems.append("page count inconsistent with total/offset")
        for r in data:
            try:
                rows.append(freehire_row(r))
            except (TypeError,ValueError,KeyError,AttributeError):problems.append("invalid listing metadata")
        unique,dups=dedupe(rows)
        if dups:problems.append("duplicate listing IDs")
        scope_ok=not problems
        terminal=scope_ok and offset+len(data)==total
        next_offset=offset+PAGE_SIZE if scope_ok and not terminal and offset<MAX_OFFSET else None
        if total>10_000 or (not terminal and next_offset is None):
            problems.append("public 10000-result deep paging bound/remainder")
        # A later page cannot itself prove the entire requested inventory.
        complete=terminal and offset==0 and not problems
        return FreeHirePage(Inventory(unique,complete,total,"; ".join(dict.fromkeys(problems)) or ("" if complete else "provider pagination incomplete")),offset,next_offset,terminal and not problems,scope_ok)
    except (TypeError,ValueError,KeyError,UnicodeError,AttributeError,RecursionError):
        return FreeHirePage(failed("invalid FreeHire envelope"),offset,None,False,False)

def assemble_freehire_pages(pages):
    """Offline only: exact contiguous page set, stable count, no duplicate IDs.
    Counts cannot establish temporal consistency of offset paging; still only
    a provider snapshot and never eligible for employer removals."""
    if not pages:return failed("no captured pages")
    rows=[];total=pages[0].inventory.advertised_total;errors=[]
    if not integer(total) or total>10_000:errors.append("public depth/total not complete")
    for i,p in enumerate(pages):
        rows.extend(p.inventory.rows)
        if p.offset!=i*PAGE_SIZE or not p.metadata_scope_valid or p.inventory.advertised_total!=total:
            errors.append("noncontiguous, invalid or changed page scope")
        if i<len(pages)-1 and (p.next_offset!=(i+1)*PAGE_SIZE or p.provider_page_terminal):
            errors.append("invalid continuation")
    unique,dups=dedupe(rows)
    if dups:errors.append("duplicate IDs across pages")
    if not pages[-1].provider_page_terminal or len(unique)!=total:errors.append("terminal provider total not proven")
    return Inventory(unique,not errors,total,"; ".join(dict.fromkeys(errors)))

def remotive_row(x):
    require(type(x) is dict,"invalid Remotive row")
    rid=x.get("id");require(type(rid) is int and rid>0,"invalid Remotive ID")
    url=txt(x.get("url"));u=urlsplit(url)
    require(u.scheme=="https" and u.netloc=="remotive.com" and not u.query and not u.fragment
            and u.path.startswith("/remote-jobs/") and u.path.endswith("-"+str(rid)),"invalid Remotive attribution URL")
    return Listing(str(rid),txt(x.get("company_name")),txt(x.get("title")),url,
                   txt(x.get("candidate_required_location"),False))

def parse_remotive(body):
    rows=[];problems=[];total=None
    try:
        x=doc(body);require("error" not in x,"provider error response")
        total=x.get("job-count");data=x.get("jobs")
        require(integer(total) and type(data) is list,"invalid Remotive envelope")
        for item in data:
            try:rows.append(remotive_row(item))
            except (ValueError,TypeError,KeyError,AttributeError):problems.append("invalid listing metadata")
        unique,dups=dedupe(rows)
        if dups:problems.append("duplicate listing IDs")
        if len(data)!=total or len(unique)!=total:problems.append("provider count mismatch")
        return Inventory(unique,not problems,total,"; ".join(dict.fromkeys(problems)))
    except (ValueError,TypeError,KeyError,UnicodeError,AttributeError,RecursionError):
        return failed("invalid Remotive envelope")

class _OneCall:
    """Requires an external exact-route authority gate and injected transport.
    In-memory single-call guard; persistent shared rate/receipt accounting belongs
    to caller, which must reserve the exact URL before transport and never retry
    uncertain or denied attempts. No built-in live implementation."""
    def __init__(self,transport,permit,endpoint):
        self.transport=transport;self.permit=permit;self.endpoint=endpoint;self.used=False
    def _capture(self):
        if self.used:return None,"attempt already consumed; no replay"
        self.used=True
        try:
            if self.permit(self.endpoint) is not True:return None,"exact route not permitted"
            r=self.transport(self.endpoint)
            if type(r) is not Response or r.endpoint!=self.endpoint:return None,"unbound response"
            if r.status!=200 or type(r.status) is not int:return None,"HTTP "+str(r.status) if type(r.status) is int else "invalid HTTP status"
            return r.body,""
        except Exception:return None,"transport/permission uncertain; no replay"

class FreeHireAdapter(_OneCall):
    def __init__(self,transport,permit,*,offset=0):
        self.offset=offset;self.page=None
        super().__init__(transport,permit,freehire_url(offset))
    def collect(self):
        body,error=self._capture()
        if error:return failed(error)
        self.page=parse_freehire(body,self.offset)
        return self.page.inventory

class RemotiveAdapter(_OneCall):
    def __init__(self,transport,permit):super().__init__(transport,permit,REMOTIVE_URL)
    def collect(self):
        body,error=self._capture()
        return failed(error) if error else parse_remotive(body)
