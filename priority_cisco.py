"""Cisco official Phenom sitemap discovery, limited to explicit Israel URL cues.
Robots publishes the sitemap: https://careers.cisco.com/robots.txt.
Terms: https://www.cisco.com/c/en/us/about/legal/terms-conditions.html.
Workday is deliberately excluded after a robots HTTP 429.
A sitemap alone is not proof of current job status or of a complete Israel inventory.
Only exact Cisco JobPosting structured evidence is accepted.
"""
import json
import re
from datetime import date
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

COMPANY = "Cisco"
SOURCE_URL = "https://careers.cisco.com/global/en/sitemap_index.xml"
_BASE = "https://careers.cisco.com/global/en/"
_CHILD = re.compile(re.escape(_BASE) + r"sitemap[1-9][0-9]*\.xml")
_JOB = re.compile(re.escape(_BASE) + r"job/(CISCISGLOBAL([0-9]+)EXTERNALENGLOBAL)/[A-Za-z0-9_-]+")
_CUE = re.compile(r"(?:^|-)(?:israel|tel-aviv|caesarea|haifa|herzliya|netanya|raanana)(?:-|$)", re.I)
_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
MAX_BYTES = 15_000_000

def allowed_url(url):
    return isinstance(url, str) and (url == SOURCE_URL or bool(_CHILD.fullmatch(url)) or bool(_JOB.fullmatch(url)))

def _body(read, url):
    if not allowed_url(url):
        raise ValueError("unapproved URL")
    b = read(url)
    if not isinstance(b, bytes) or not 0 < len(b) <= MAX_BYTES:
        raise ValueError("invalid response")
    return b

def _urls(b, tag, item):
    if b"<!DOCTYPE" in b.upper() or b"<!ENTITY" in b.upper():
        raise ValueError("unsafe XML")
    root = ET.fromstring(b)
    if root.tag != _NS + tag:
        raise ValueError("unexpected XML sitemap root")
    return [n.text.strip() for n in root.findall(f"{_NS}{item}/{_NS}loc") if n.text]

class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.capture = False
        self.blocks = []
        self.buf = []
    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").casefold() == "application/ld+json":
            self.capture = True
            self.buf = []
    def handle_data(self, text):
        if self.capture:
            self.buf.append(text)
    def handle_endtag(self, tag):
        if tag == "script" and self.capture:
            self.blocks.append("".join(self.buf))
            self.capture = False

class _Plain(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.text = []
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif not self.hidden and tag in ("p", "div", "br", "li", "h1", "h2", "h3"):
            self.text.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("p", "div", "li"):
            self.text.append("\n")
    def handle_data(self, text):
        if not self.hidden:
            self.text.append(text)

def _objects(x):
    if isinstance(x, list):
        for n in x:
            yield from _objects(n)
    elif isinstance(x, dict):
        if x.get("@type") == "JobPosting" or isinstance(x.get("@type"), list) and "JobPosting" in x["@type"]:
            yield x
        if "@graph" in x:
            yield from _objects(x["@graph"])

def _s(x):
    return x.strip() if isinstance(x, str) else ""

def _row(b, url):
    p = _Page()
    p.feed(b.decode("utf-8"))
    jobs = []
    for block in p.blocks:
        try:
            jobs.extend(_objects(json.loads(block)))
        except (ValueError, TypeError):
            continue
    if len(jobs) != 1:
        raise ValueError("expected one structured JobPosting")
    j = jobs[0]
    m = _JOB.fullmatch(url)
    ident = j.get("identifier")
    if isinstance(ident, dict):
        ident = ident.get("value")
    if str(ident) not in (m[1], m[2]):
        raise ValueError("JobPosting identifier mismatch")
    org = j.get("hiringOrganization")
    if not isinstance(org, dict) or _s(org.get("name")).casefold() not in ("cisco", "cisco systems", "cisco systems, inc.", "cisco systems inc."):
        raise ValueError("Cisco organization not proved")
    if _s(j.get("url")) != url:
        raise ValueError("JobPosting URL mismatch")
    if _s(j.get("jobLocationType")).upper() == "TELECOMMUTE":
        return None
    locs = j.get("jobLocation")
    if isinstance(locs, dict):
        locs = [locs]
    locations = []
    for loc in locs if isinstance(locs, list) else []:
        addr = loc.get("address") if isinstance(loc, dict) else None
        if not isinstance(addr, dict):
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        if _s(country).casefold() not in ("il", "israel"):
            continue
        city = _s(addr.get("addressLocality"))
        location = f"{city}, Israel" if city else "Israel"
        if location not in locations:
            locations.append(location)
    if not locations:
        return None
    title = _s(j.get("title"))
    raw = _s(j.get("description"))
    parser = _Plain()
    parser.feed(raw)
    desc = "\n".join(x.strip() for x in "".join(parser.text).splitlines() if x.strip())
    if not title or not desc:
        raise ValueError("missing title or description")
    posted = _s(j.get("datePosted"))
    if posted:
        date.fromisoformat(posted[:10])
        posted = posted[:10]
    return dict(employer=COMPANY,requisition_id=m[2],title=title,locations=locations,
                description=desc,date_posted=posted or None,url=url,source="official_cisco_sitemap")

def collect(read, known_ids=(), limit=5):
    """Use published sitemap links only; bounded details, no retries.
    Candidate discovery is partial because URLs do not consistently encode geography.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    children = _urls(_body(read, SOURCE_URL), "sitemapindex", "sitemap")
    if not children or len(children) > 20 or any(not _CHILD.fullmatch(x) for x in children):
        raise ValueError("unrecognized sitemap children")
    urls = {}
    for child in dict.fromkeys(children):
        for url in _urls(_body(read, child), "urlset", "url"):
            m = _JOB.fullmatch(url)
            if m:
                urls.setdefault(m[2], url)
    known = {str(x) for x in known_ids}
    candidates = [(key,url) for key,url in urls.items() if _CUE.search(url.rsplit("/",1)[-1])]
    todo = [(key,url) for key,url in candidates if key not in known]
    rows, errors = [], []
    for key,url in todo[:limit]:
        body = _body(read,url) # Propagate transport errors; do not make another request.
        try:
            row = _row(body,url)
            if row is not None:
                rows.append(row)
        except (ValueError, TypeError) as exc:
            errors.append(f"{key}: {exc}")
    return dict(company=COMPANY,source_url=SOURCE_URL,rows=rows,total=len(urls),
                israel_links=len(candidates),discovered=len(urls),accepted=len(rows),
                pending=max(0,len(todo)-limit),errors=errors,status="Partial",
                complete_inventory=False)
