"""Read-only LinkedIn notification intake; alerts are leads, never verified jobs."""
import argparse
import base64
from email import policy
from email.parser import BytesParser
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parseaddr
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from aggregator import DEFAULT_DB
from priority_feed import HELD

COMPANIES = {key: value[0] for key, value in HELD.items() if key != "hailo"}
COMPANIES["nvidia"] = "NVIDIA"
ALIASES = {k.casefold(): k for k in COMPANIES}
ALIASES.update({v.casefold(): k for k, v in COMPANIES.items()})
ALIASES.update({"amazon web services":"aws","amazon web services (aws)":"aws",
                "annapurna labs":"aws","ceva, inc.":"ceva","check point software technologies":"checkpoint",
                "check point software technologies ltd.":"checkpoint","elbit systems ltd.":"elbit",
                "applied materials israel":"applied","applied materials - israel":"applied",
                "kla corporation":"kla","check point software":"checkpoint","elbit systems israel":"elbit",
                "marvell technology":"marvell"})
SENDERS = {"jobs-noreply@linkedin.com","jobalerts-noreply@linkedin.com"}
SCHEMA = """CREATE TABLE IF NOT EXISTS linkedin_alert_leads(
 job_id TEXT PRIMARY KEY,url TEXT NOT NULL,company TEXT NOT NULL,title TEXT NOT NULL,
 location TEXT NOT NULL,first_seen REAL NOT NULL,last_seen REAL NOT NULL,
 local_gmail INTEGER NOT NULL DEFAULT 0,dot_gmail INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'Unverified alert' CHECK(state='Unverified alert'));
"""
PROVIDERS = {"local_gmail","dot_gmail"}
MAX_TEXT=200000
def clean(s):
    return " ".join(s.split()) if isinstance(s,str) else ""
def bounded(s, maxlen):
    s=clean(s)
    return s if 0<len(s)<=maxlen and not any(ord(c)<32 for c in s) else ""
def company_key(s):
    return ALIASES.get(clean(s).casefold())
def authenticated(sender, auth):
    # Only Google's authoritative top receiver Authentication-Results, not ARC or arbitrary mail headers.
    if parseaddr(sender or "")[1].lower() not in SENDERS or not isinstance(auth,str):
        return False
    parts=[x.strip().lower() for x in re.split(r";", auth)]
    return (parts[0]=="mx.google.com" and
            any(re.match(r"dmarc=pass\b",x) and re.search(r"\bheader\.from=linkedin\.com(?:\s|$)",x) for x in parts[1:]) and
            any(re.match(r"dkim=pass\b",x) and re.search(r"\bheader\.(?:i|d)=(?:[^\s@]*@)?linkedin\.com(?:\s|$)",x) for x in parts[1:]))
def job_id(url):
    if not isinstance(url,str) or len(url)>4096:return None
    try:
        u=urlsplit(url)
        if u.scheme!="https" or u.netloc.lower() not in {"www.linkedin.com","linkedin.com","il.linkedin.com"}:return None
        m=re.fullmatch(r"/(?:comm/)?jobs/view/(?:[A-Za-z0-9_%.-]+-)?([0-9]{6,20})/?",u.path)
        return m.group(1) if m else None
    except ValueError:return None
def canonical(job):
    return "https://www.linkedin.com/jobs/view/"+job

def import_envelope(db_path, envelope, now=None):
    """Import explicitly evidenced card fields; raw mail never written. CLI input must originate from trusted Gmail reads."""
    provider=envelope.get("provider")
    if provider not in PROVIDERS or not authenticated(envelope.get("sender"),envelope.get("authentication_results")):
        return {"accepted":0,"new":0,"repeat":0,"rejected":len(envelope.get("jobs",[]) or []),"reason":"source authentication absent or untrusted"}
    rows=envelope.get("jobs")
    if not isinstance(rows,list) or len(rows)>100:raise ValueError("Expected up to 100 alert rows")
    stamp=time.time() if now is None else now
    accepted=rejected=new=repeat=0
    with closing(sqlite3.connect(db_path,timeout=5)) as db:
        db.executescript(SCHEMA)
        with db:
            for row in rows:
                if not isinstance(row,dict):rejected+=1;continue
                job=job_id(row.get("url"))
                key=company_key(row.get("company"))
                title=bounded(row.get("title"),250)
                location=bounded(row.get("location"),250)
                # Exact employer match required; location may be absent, never inferred.
                if not job or not key or not title:rejected+=1;continue
                existing=db.execute("SELECT company,title,location FROM linkedin_alert_leads WHERE job_id=?",(job,)).fetchone()
                if existing and (existing[0]!=key or existing[1]!=title or (existing[2] and location and existing[2]!=location)):
                    rejected+=1;continue
                local=int(provider=="local_gmail");dot=int(provider=="dot_gmail")
                db.execute("""INSERT INTO linkedin_alert_leads(job_id,url,company,title,location,first_seen,last_seen,local_gmail,dot_gmail)
                  VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET
                  last_seen=max(linkedin_alert_leads.last_seen,excluded.last_seen),
                  location=CASE WHEN linkedin_alert_leads.location='' THEN excluded.location ELSE linkedin_alert_leads.location END,
                  local_gmail=max(linkedin_alert_leads.local_gmail,excluded.local_gmail),
                  dot_gmail=max(linkedin_alert_leads.dot_gmail,excluded.dot_gmail)""",(job,canonical(job),key,title,location,stamp,stamp,local,dot))
                accepted+=1
                if existing:repeat+=1
                else:new+=1
    return {"accepted":accepted,"new":new,"repeat":repeat,"rejected":rejected}

def read_leads(db_path):
    p=Path(db_path)
    if not p.is_file():return []
    with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        db.row_factory=sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='linkedin_alert_leads'").fetchone():return []
        return [dict(r) for r in db.execute("SELECT * FROM linkedin_alert_leads ORDER BY first_seen DESC,job_id DESC LIMIT 500")]

# Ignore generic link labels and action buttons; a job title must be explicit.
CTA={"view","view job","view jobs","see job","see jobs","apply","apply now",
     "easy apply","learn more","see more","show more","view details",
     "see details","see all jobs","view all jobs","recommended jobs","job details",
     "view on linkedin","view job on linkedin","open job","open","click here"}
class _Cards(HTMLParser):
    """Parse isolated table cells containing one exact LinkedIn ID.

    Card wrappers can repeat the same anchor or contain nested tables; only a
    leaf anchor contributes title text. Company and explicit location must be
    in that same cell's text. Multiple job IDs or conflicting evidence fail
    closed. No links are followed.
    """
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells=[];self.cards=[];self.anchors=[];self.ignored=0
    def handle_starttag(self,tag,attrs):
        if tag in ("script","style"):self.ignored+=1
        if self.ignored:return
        if tag in ("table","tr","td","a"):
            for anchor in self.anchors:anchor["wrapper"]=True
        if tag in ("br","div","p","tr","li","td","table"):self.flush()
        if tag=="td":self.cells.append({"ids":set(),"titles":set(),"lines":[],"line":[],"urls":{}})
        if tag=="a":
            url=dict(attrs).get("href","");key=job_id(url)
            # Include all job-link IDs in enclosing cells, even image/CTA links.
            if key:
                for cell in self.cells:
                    cell["ids"].add(key);cell["urls"][key]=url
            self.anchors.append({"key":key,"text":[],"wrapper":False,"cells":list(self.cells)})
    def flush(self):
        for cell in self.cells:
            line=clean("".join(cell["line"]))
            if line:cell["lines"].append(line)
            cell["line"].clear()
    def handle_data(self,data):
        if self.ignored:return
        for anchor in self.anchors:anchor["text"].append(data)
        for cell in self.cells:cell["line"].append(data)
    def handle_endtag(self,tag):
        if tag in ("script","style"):
            self.ignored=max(0,self.ignored-1);return
        if self.ignored:return
        if tag=="a" and self.anchors:
            anchor=self.anchors.pop()
            title=bounded("".join(anchor["text"]),250)
            if anchor["key"] and not anchor["wrapper"] and title and title.casefold() not in CTA and not company_key(title):
                for cell in anchor["cells"]:
                    if any(c is cell for c in self.cells):cell["titles"].add(title)
        if tag in ("br","div","p","tr","li","td","table"):self.flush()
        if tag=="td" and self.cells:
            cell=self.cells.pop()
            if len(cell["ids"])!=1 or len(cell["titles"])!=1:return
            key=next(iter(cell["ids"]));title=next(iter(cell["titles"]))
            lines=cell["lines"]
            # Observed LinkedIn template: "Company · City". Do not infer country.
            combined=set()
            for line in lines:
                if "·" in line and line!=title:
                    employer,loc=(clean(x) for x in line.split("·",1))
                    if employer and loc:combined.add((employer,loc))
            if combined:
                if len(combined)!=1:return
                employer,location=next(iter(combined))
                if not company_key(employer):return
            else:
                employers={line for line in lines if company_key(line)}
                if len(employers)!=1:return
                employer=next(iter(employers))
                locations={line for line in lines if re.search(r"(?:^|,\s*)Israel$",line,re.I) and line!=title and line!=employer}
                location=next(iter(locations)) if len(locations)==1 else ""
            self.cards.append({"url":cell["urls"][key],"title":title,"company":employer,"location":location})

def extract_html(html):
    if not isinstance(html,str) or len(html)>MAX_TEXT:return []
    parser=_Cards();parser.feed(html);parser.close()
    unique={};conflicts=set()
    for row in parser.cards:
        key=job_id(row["url"])
        prior=unique.get(key)
        if prior and (company_key(prior["company"])!=company_key(row["company"]) or prior["title"]!=row["title"] or
                      (prior["location"] and row["location"] and prior["location"]!=row["location"])):
            conflicts.add(key);continue
        if prior is None or (not prior["location"] and row["location"]):unique[key]=row
    return [r for k,r in unique.items() if k not in conflicts]

def import_eml(db_path,raw,provider):
    if provider not in PROVIDERS or not isinstance(raw,bytes) or len(raw)>2_000_000:
        raise ValueError("Invalid alert mail input")
    message=BytesParser(policy=policy.default).parsebytes(raw)
    sender=str(message.get("From",""))
    auth=str(message.get("Authentication-Results",""))
    if not authenticated(sender,auth):
        return {"accepted":0,"new":0,"repeat":0,"rejected":0,"reason":"source authentication absent or untrusted"}
    rows=[]
    for part in message.walk():
        if part.get_content_type()=="text/html" and part.get_content_disposition()!="attachment":
            try:rows.extend(extract_html(part.get_content()))
            except (ValueError,LookupError,UnicodeError):continue
    return import_envelope(db_path,{"provider":provider,"sender":sender,
        "authentication_results":auth,"jobs":rows[:100]})

def decode_raw(encoded):
    if not isinstance(encoded,bytes) or len(encoded)>2_700_000:
        raise ValueError("Oversized base64url input")
    encoded=encoded.strip()
    if not re.fullmatch(rb"[A-Za-z0-9_=-]+",encoded):raise ValueError("Invalid base64url input")
    return base64.b64decode(encoded+b"="*(-len(encoded)%4),altchars=b"-_",validate=True)

def cli(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,default=DEFAULT_DB)
    sp=p.add_subparsers(dest="cmd",required=True)
    imp=sp.add_parser("import-json");imp.add_argument("path",type=Path)
    eml=sp.add_parser("import-eml");eml.add_argument("path",type=Path)
    eml.add_argument("--base64url",action="store_true");eml.add_argument("--provider",choices=sorted(PROVIDERS),default="dot_gmail")
    sp.add_parser("status")
    a=p.parse_args(argv)
    if a.cmd=="status":
        rows=read_leads(a.db)
        print(json.dumps({"state":"No live evidence yet" if not rows else "Unverified alert leads","count":len(rows),"leads":rows},ensure_ascii=False))
    elif a.cmd=="import-eml":
        limit=2_700_000 if a.base64url else 2_000_000
        if str(a.path)=="-":raw=sys.stdin.buffer.read(limit+1)
        else:
            if a.path.stat().st_size>limit:raise ValueError("Oversized mail input")
            raw=a.path.read_bytes()
        if len(raw)>limit:raise ValueError("Oversized mail input")
        print(json.dumps(import_eml(a.db,decode_raw(raw) if a.base64url else raw,a.provider)))
    else:
        if str(a.path)=="-":
            raw=sys.stdin.read(2_000_001)
        else:
            if a.path.stat().st_size>2_000_000:raise ValueError("Oversized input")
            raw=a.path.read_text(encoding="utf-8-sig")
        if len(raw)>2_000_000:raise ValueError("Oversized input")
        data=json.loads(raw)
        if not isinstance(data,dict):raise ValueError("Expected an envelope")
        print(json.dumps(import_envelope(a.db,data)))
if __name__=="__main__":cli()

