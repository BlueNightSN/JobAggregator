"""Held Xsight Labs watcher; official sitemap verified, live detail returned HTTP 429.

No transport, retries, production writes or scheduling. The exact public source
is advertised in https://xsightlabs.com/robots.txt (Allow: /, Sitemap URL).
The JobPosting schema below is an offline candidate, NOT a verified live schema.
Do not activate until a later authorized detail test succeeds.
"""
from __future__ import annotations
from html.parser import HTMLParser
import json
import re
from datetime import datetime
from urllib.parse import urlsplit
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

COMPANY = "Xsight Labs"
SOURCE_URL = "https://xsightlabs.com/sitemap.xml"
READY = False
BLOCKED_REASON = "Official sitemap verified (32 job links); first detail HTTP 429, no Retry-After; no rerun."
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
MAX_BYTES = 3_000_000
JOB_PATH = re.compile(r"/careers/jobs/([A-Z0-9]{2}\.[A-Z0-9]{3})/[a-z0-9][a-z0-9-]*$")


def allowed_url(url):
    if not isinstance(url, str):
        return False
    if url == SOURCE_URL:
        return True
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == "xsightlabs.com"
            and not u.query and not u.fragment and JOB_PATH.fullmatch(u.path) is not None)


def req_id(url):
    if not allowed_url(url) or url == SOURCE_URL:
        raise ValueError("Not an exact Xsight job URL")
    return JOB_PATH.fullmatch(urlsplit(url).path).group(1)


def sitemap_jobs(body):
    if not isinstance(body,bytes) or not 0 < len(body) <= MAX_BYTES or b"<!DOCTYPE" in body.upper():
        raise ValueError("Invalid sitemap body")
    root=ET.fromstring(body)
    if root.tag != NS+"urlset":
        raise ValueError("Unknown sitemap shape")
    jobs={}
    count=0
    for node in root.findall(NS+"url"):
        url=node.findtext(NS+"loc")
        if not isinstance(url,str) or not url:
            raise ValueError("Invalid sitemap URL")
        count+=1
        if url == SOURCE_URL or not allowed_url(url):
            continue
        rid=req_id(url)
        if rid in jobs:
            raise ValueError("Duplicate requisition in sitemap")
        stamp=node.findtext(NS+"lastmod") or ""
        if stamp:
            datetime.fromisoformat(stamp.replace("Z","+00:00"))
        jobs[rid]=(url,stamp)
    return count,sorted(jobs.items(),key=lambda x:x[1][1],reverse=True)


class _Ld(HTMLParser):
    def __init__(self):
        super().__init__();self.active=False;self.scripts=[]
    def handle_starttag(self,tag,attrs):
        if tag=="script" and dict(attrs).get("type")=="application/ld+json":
            self.active=True;self.scripts.append("")
    def handle_endtag(self,tag):
        if tag=="script":self.active=False
    def handle_data(self,data):
        if self.active:self.scripts[-1]+=data


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__();self.parts=[]
    def handle_data(self,data):self.parts.append(data)
    def handle_starttag(self,tag,attrs):
        if tag in ("div","br","p","li","h1","h2","h3","tr"):self.parts.append("\n")
    def handle_endtag(self,tag):
        if tag in ("div","p","li","h1","h2","h3","tr"):self.parts.append("\n")


def _objects(x):
    if isinstance(x,list):
        for v in x:yield from _objects(v)
    elif isinstance(x,dict):
        yield x
        if "@graph" in x:yield from _objects(x["@graph"])


def parse_job(url,body):
    expected=req_id(url)
    if not isinstance(body,bytes) or not 0<len(body)<=MAX_BYTES:
        raise ValueError("Invalid detail body")
    parser=_Ld();parser.feed(body.decode("utf-8"));parser.close()
    rows=[obj for script in parser.scripts for obj in _objects(json.loads(script))
          if obj.get("@type")=="JobPosting"]
    if len(rows)!=1:raise ValueError("One ground-truthed JobPosting required")
    job=rows[0]
    identity=job.get("identifier")
    identity=identity.get("value") if isinstance(identity,dict) else identity
    if identity!=expected:raise ValueError("Requisition identity mismatch")
    organization=job.get("hiringOrganization",{}).get("name","")
    if not isinstance(organization,str) or organization.casefold() not in ("xsight labs","xsight labs ltd.","xsight labs ltd"):
        raise ValueError("Employer mismatch")
    locations=job.get("jobLocation")
    if isinstance(locations,dict):locations=[locations]
    if not isinstance(locations,list) or not locations:raise ValueError("Missing location metadata")
    israeli=[];foreign=[]
    for loc in locations:
        addr=loc.get("address",{})
        country=addr.get("addressCountry")
        if isinstance(country,dict):country=country.get("name")
        if not isinstance(country,str) or not country.strip():
            raise ValueError("Uncertain location")
        city=addr.get("addressLocality","")
        if not isinstance(city,str):raise ValueError("Uncertain city")
        if country.casefold() in ("il","israel"):
            israeli.append(", ".join(v for v in (city,"Israel") if v))
        else:
            foreign.append(country)
    if not israeli:return None  # affirmative non-Israel evidence, not a parser failure
    if foreign:raise ValueError("Mixed country location is ambiguous; hold")
    if job.get("jobLocationType")=="TELECOMMUTE":
        raise ValueError("Remote geography is ambiguous; hold")
    title,description,date=job.get("title"),job.get("description"),job.get("datePosted")
    if not all(isinstance(v,str) and v.strip() for v in (title,description,date)):
        raise ValueError("Incomplete job evidence")
    datetime.fromisoformat(date.replace("Z","+00:00"))
    cleaner=_Plain();cleaner.feed(description);cleaner.close()
    description="\n".join(line.strip() for line in "".join(cleaner.parts).splitlines() if line.strip())
    if not description:raise ValueError("Missing job description")
    return {"employer":COMPANY,"requisition_id":expected,"title":title.strip(),
            "locations":sorted(set(israeli)),"description":description,
            "date_posted":date,"url":url}


def collect(read,known_ids=(),limit=5):
    """Injected authorized read(bytes); callers must enforce pacing and approval.

    If called for a synthetic/approved test, stop on the first unexpected result.
    Include explicitly verified foreign IDs in seen_ids so a caller can advance.
    """
    if not callable(read):raise ValueError("Injected read required")
    if type(limit) is not int or not 1<=limit<=5:raise ValueError("Invalid limit")
    count,jobs=sitemap_jobs(read(SOURCE_URL))
    known=set(known_ids)
    pending=[(rid,url) for rid,(url,_) in jobs if rid not in known]
    rows=[];seen=[];errors=[]
    for rid,url in pending[:limit]:
        try:
            row=parse_job(url,read(url))
        except Exception as exc:
            errors.append({"url":url,"error":type(exc).__name__+": "+str(exc)[:160]})
            if isinstance(exc,HTTPError):exc.close()
            break
        seen.append(rid)
        if row is not None:rows.append(row)
    return {"rows":rows,"seen_ids":seen,"sitemap_total":count,"jobs_discovered":len(jobs),
            "tested":len(seen)+len(errors),"parsed":len(rows),"pending":len(pending)-len(seen),
            "errors":errors,"complete_inventory":False,"ready":READY,"blocked_reason":BLOCKED_REASON}
