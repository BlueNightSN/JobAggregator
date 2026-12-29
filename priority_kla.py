"""KLA Israel public Workday sitemap pilot; never asserts full inventory."""
import json
import re
from datetime import datetime
from urllib.parse import urlsplit
from priority_nvidia import JsonLd, Plain, NS, MAX_BYTES, ET

COMPANY = "KLA"
HOST = "kla.wd1.myworkdayjobs.com"
ROOT = "https://" + HOST + "/Israel"
SOURCE_URL = ROOT + "/siteMap.xml"
PREFIX = "/Israel/job/"
REQ = re.compile(r"_([0-9]{7})(?:-[0-9]+)?$")

def allowed_url(url):
    if not isinstance(url, str):
        return False
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == HOST and not u.query and not u.fragment
            and (url == SOURCE_URL or
            (u.path.startswith(PREFIX) and len(u.path[len(PREFIX):].split("/")) == 2
             and bool(REQ.search(u.path)) and not any(x in u.path for x in ("..", "%", "\\")))))

def sitemap_urls(body):
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BYTES or b"<!DOCTYPE" in body.upper():
        raise ValueError("Invalid sitemap body")
    root = ET.fromstring(body)
    if root.tag != NS + "urlset":
        raise ValueError("Unexpected sitemap shape")
    urls = [n.findtext(NS + "loc") for n in root.findall(NS + "url")]
    if not urls or len(urls) != len(set(urls)) or not all(allowed_url(x) and x != SOURCE_URL for x in urls):
        raise ValueError("Unexpected or duplicate sitemap URLs")
    candidates = [u for u in urls if urlsplit(u).path[len(PREFIX):].split("/")[0].casefold().endswith("-israel")]
    return urls, candidates

def parse_job(url, body):
    if not allowed_url(url) or url == SOURCE_URL or not isinstance(body, bytes) or not 0 < len(body) <= MAX_BYTES:
        raise ValueError("Invalid detail")
    p = JsonLd()
    p.feed(body.decode("utf-8", "strict"))
    p.close()
    jobs = []
    for script in p.scripts:
        item = json.loads(script)
        if isinstance(item, dict) and item.get("@type") == "JobPosting":
            jobs.append(item)
    if len(jobs) != 1:
        raise ValueError("Expected one public JobPosting")
    j = jobs[0]
    expected = REQ.search(urlsplit(url).path).group(1)
    if str(j.get("identifier", {}).get("value")) != expected:
        raise ValueError("Requisition identity mismatch")
    org = j.get("hiringOrganization", {}).get("name", "")
    if not isinstance(org, str) or not (org.casefold() == "4050 orbk ltd israel"
            or re.fullmatch(r"(?:\d{4} )?kla(?:-tencor)?(?: corporation| israel| ltd\.?| limited| inc\.?)*", org.casefold())):
        raise ValueError("Unexpected employer")
    locs = j.get("jobLocation", [])
    if isinstance(locs, dict):
        locs = [locs]
    locations = []
    for loc in locs:
        address = loc.get("address", {})
        if str(address.get("addressCountry", "")).casefold() in ("israel", "il"):
            city = address.get("addressLocality")
            if isinstance(city, str) and city.strip() and city.strip() not in locations:
                locations.append(city.strip())
    if not locations:
        raise ValueError("No explicit Israel location")
    title, description, date = j.get("title"), j.get("description"), j.get("datePosted")
    if not all(isinstance(v, str) and v.strip() for v in (title, description, date)):
        raise ValueError("Missing posting metadata or description")
    datetime.fromisoformat(date.replace("Z", "+00:00"))
    cleaner = Plain()
    cleaner.feed(description)
    cleaner.close()
    description = "\n".join(line.strip() for line in "".join(cleaner.parts).splitlines() if line.strip())
    if not description:
        raise ValueError("Empty posting description")
    if re.search(r"relocation\s+to\s+(?!israel\b)", title, re.I):
        raise ValueError("Title suggests foreign relocation; location requires review")
    return dict(employer=COMPANY, legal_employer=org, requisition_id=expected, title=title.strip(),
                locations=locations, description=description, date_posted=date, url=url,
                source="official_workday_sitemap", coverage="recent_primary_israel_only")

def collect(read, known_ids=(), limit=5):
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Invalid detail limit")
    urls, candidates = sitemap_urls(read(SOURCE_URL))
    known = {str(x) for x in known_ids}
    rows, errors = [], []
    for url in candidates:
        req = REQ.search(urlsplit(url).path).group(1)
        if req in known:
            continue
        if len(rows) >= limit:
            break
        try:
            rows.append(parse_job(url, read(url)))
            known.add(req)
        except Exception as exc:
            errors.append({"url": url, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            break
    return dict(rows=rows, sitemap_total=len(urls), primary_israel_links=len(candidates),
                tested=len(rows)+len(errors), parsed=len(rows), errors=errors, complete_inventory=False)
