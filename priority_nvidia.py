"""Isolated NVIDIA priority discovery pilot using its published sitemap and JobPosting JSON-LD.
No schedule, production DB writes, browser session, or application actions.
Source: https://nvidia.wd5.myworkdayjobs.com/robots.txt
The sitemap is a recent-window sample, not proof of a full vacancy roster.
"""
from __future__ import annotations
import argparse
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

HOST = "nvidia.wd5.myworkdayjobs.com"
ROOT = f"https://{HOST}/NVIDIAExternalCareerSite"
SITEMAP = ROOT + "/siteMap.xml"
MAX_BYTES = 2_000_000
MAX_DETAILS = 5
SPACING = 2.0
REQ = re.compile(r"_(JR\d+)(?:-\d+)?$")
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def valid_job_url(url):
    if not isinstance(url,str):
        return False
    u=urlsplit(url)
    return (u.scheme=="https" and u.netloc==HOST and not u.query and not u.fragment
            and u.path.startswith("/NVIDIAExternalCareerSite/job/")
            and bool(REQ.search(u.path)))


def sitemap_urls(body):
    if not isinstance(body,bytes) or not 0<len(body)<=MAX_BYTES or b"<!DOCTYPE" in body.upper():
        raise ValueError("Invalid sitemap body")
    root=ET.fromstring(body)
    if root.tag != NS+"urlset":
        raise ValueError("Unexpected sitemap shape, not a verified inventory")
    urls=[node.findtext(NS+"loc") for node in root.findall(NS+"url")]
    if not urls or len(urls)!=len(set(urls)) or not all(valid_job_url(url) for url in urls):
        raise ValueError("Unexpected or duplicate URLs")
    israel=[url for url in urls if urlsplit(url).path.startswith("/NVIDIAExternalCareerSite/job/Israel-")]
    return urls,israel


class JsonLd(HTMLParser):
    def __init__(self):
        super().__init__();self.active=False;self.scripts=[]
    def handle_starttag(self,tag,attrs):
        if tag=="script" and dict(attrs).get("type")=="application/ld+json":
            self.active=True;self.scripts.append("")
    def handle_endtag(self,tag):
        if tag=="script":self.active=False
    def handle_data(self,data):
        if self.active:self.scripts[-1]+=data


class Plain(HTMLParser):
    def __init__(self):
        super().__init__();self.parts=[]
    def handle_data(self,data):self.parts.append(data)
    def handle_starttag(self,tag,attrs):
        if tag in ("p","br","li","div","h1","h2","h3","tr"):self.parts.append("\n")
    def handle_endtag(self,tag):
        if tag in ("p","li","div","h1","h2","h3","tr"):self.parts.append("\n")


def parse_job(url,body):
    if not valid_job_url(url) or not isinstance(body,bytes) or not 0<len(body)<=MAX_BYTES:
        raise ValueError("Invalid job URL or detail body")
    p=JsonLd();p.feed(body.decode("utf-8","strict"));p.close()
    jobs=[]
    for s in p.scripts:
        x=json.loads(s)
        if isinstance(x,dict) and x.get("@type")=="JobPosting":jobs.append(x)
    if len(jobs)!=1:raise ValueError("Expected one public JobPosting")
    j=jobs[0]
    expected=REQ.search(urlsplit(url).path).group(1)
    if j.get("identifier",{}).get("value")!=expected:
        raise ValueError("Requisition identity mismatch")
    org=j.get("hiringOrganization",{}).get("name","")
    if not isinstance(org,str) or org.casefold() not in ("nvidia","nvidia corporation","il00 mellanox technologies, ltd."):
        raise ValueError("Unexpected employer")
    locs=j.get("jobLocation",[])
    if isinstance(locs,dict):locs=[locs]
    locations=[]
    for loc in locs:
        address=loc.get("address",{})
        if str(address.get("addressCountry","")).casefold() in ("israel","il"):
            locality=address.get("addressLocality")
            if isinstance(locality,str) and locality.strip():locations.append(locality.strip())
    if not locations:raise ValueError("No explicit Israel location")
    title,description,posted=j.get("title"),j.get("description"),j.get("datePosted")
    if not all(isinstance(v,str) and v.strip() for v in (title,description,posted)):
        raise ValueError("Missing posting metadata or description")
    datetime.fromisoformat(posted.replace("Z","+00:00"))
    cleaner=Plain();cleaner.feed(description);cleaner.close()
    description="\n".join(line.strip() for line in "".join(cleaner.parts).splitlines() if line.strip())
    if not description:raise ValueError("Empty posting description")
    return {"employer":"NVIDIA","legal_employer":org,"requisition_id":expected,"title":title.strip(),
            "locations":locations,"description":description,"date_posted":posted,
            "url":url,"source":"official_workday_sitemap","coverage":"recent_primary_israel_only"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def read_public(url):
    if url!=SITEMAP and not valid_job_url(url):raise ValueError("Unapproved exact route")
    req=Request(url,headers={"User-Agent":"JobAggregator/1.0 (personal sitemap pilot)",
                              "Accept":"application/xml,text/xml,text/html"})
    with build_opener(NoRedirect()).open(req,timeout=25) as response:
        if response.status!=200 or response.geturl()!=url:raise ValueError("Unexpected response route")
        body=response.read(MAX_BYTES+1)
        if not 0<len(body)<=MAX_BYTES:raise ValueError("Body outside budget")
        return body


def pilot(limit=MAX_DETAILS,read=read_public,sleep=time.sleep):
    if type(limit) is not int or not 1<=limit<=MAX_DETAILS:raise ValueError("Invalid detail limit")
    all_urls,il=sitemap_urls(read(SITEMAP))
    rows=[];errors=[]
    for url in il[:limit]:
        sleep(SPACING)
        try:rows.append(parse_job(url,read(url)))
        except Exception as e:
            errors.append({"url":url,"error":type(e).__name__+": "+str(e)[:140]})
            break # no retries or alternate route after any error
    return {"sitemap_total":len(all_urls),"primary_israel_links":len(il),
            "tested":len(rows)+len(errors),"parsed":len(rows),"errors":errors,
            "complete_inventory":False,"rows":rows}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--approved-pilot",action="store_true",required=True)
    p.add_argument("--limit",type=int,default=MAX_DETAILS)
    args=p.parse_args()
    report=pilot(args.limit)
    summary={k:v for k,v in report.items() if k!="rows"}
    summary["jobs"]=[{**{k:v for k,v in row.items() if k!="description"},
                      "description_chars":len(row["description"])} for row in report["rows"]]
    print(json.dumps(summary,ensure_ascii=True,indent=2))
    return int(bool(report["errors"]))


if __name__=="__main__":raise SystemExit(main())
