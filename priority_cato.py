"""Cato Networks public Greenhouse board connector, read-only, transport injected.
Employer career page https://www.catonetworks.com/careers/ links to board: https://job-boards.greenhouse.io/catonetworks
Documentation: https://docs.greenhouse.io/job-board.html
Robots: https://boards-api.greenhouse.io/robots.txt disallows /embed/ only.
"""
import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

COMPANY = "Cato Networks"
SOURCE_URL = "https://boards-api.greenhouse.io/v1/boards/catonetworks/jobs?content=true"
MAX_BYTES = 30_000_000
ISRAEL = re.compile(r"\bIsrael\b", re.I)
REMOTE = re.compile(r"\b(remote|worldwide|global|anywhere)\b", re.I)


def allowed_url(url):
    return isinstance(url, str) and url == SOURCE_URL


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif not self.hidden and tag in ("p", "li", "br", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("p", "li", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _desc(value):
    if not isinstance(value, str):
        return ""
    p = _Plain()
    p.feed(html.unescape(value))
    p.close()
    return "\n".join(line.strip() for line in "".join(p.parts).splitlines() if line.strip())


def _locations(job):
    loc = job.get("location")
    if not isinstance(loc, dict):
        raise ValueError("invalid location metadata")
    label = loc.get("name")
    if not isinstance(label, str):
        raise ValueError("invalid location name")
    result = []
    for part in re.split(r"[;|]", label):
        part = part.strip()
        if ISRAEL.search(part) and not REMOTE.search(part):
            # Country must end the physical location, not qualify a foreign location.
            if re.search(r"(?:^|,\s*|\s+)Israel\s*$", part, re.I):
                result.append(part)
    return list(dict.fromkeys(result))


def _url_valid(url, job_id):
    if not isinstance(url, str):
        return False
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == "www.catonetworks.com"
            and not u.fragment and u.query == f"gh_jid={job_id}"
            and u.path == f"/careers/careers-post/{job_id}")


def collect(read, known_ids=(), limit=5):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    body = read(SOURCE_URL)
    if not isinstance(body, bytes) or not body or len(body) > MAX_BYTES:
        raise ValueError("invalid feed body")
    doc = json.loads(body)
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), list):
        raise ValueError("unexpected Greenhouse payload")
    raw = doc["jobs"]
    meta = doc.get("meta")
    if not isinstance(meta, dict) or type(meta.get("total")) is not int or meta["total"] != len(raw):
        raise ValueError("inventory total mismatch")
    known = {str(item) for item in known_ids}
    seen, rows, errors = set(), [], []
    israel_links = pending = 0
    for idx, posting in enumerate(raw):
        try:
            if not isinstance(posting, dict):
                raise ValueError("not an object")
            raw_id = posting.get("id")
            if type(raw_id) is not int or raw_id <= 0:
                raise ValueError("invalid posting ID")
            job_id = str(raw_id)
            if job_id in seen:
                raise ValueError("duplicate posting ID")
            seen.add(job_id)
            if "internal_job_id" in posting and posting["internal_job_id"] is None:
                continue  # Prospect pools do not represent job vacancies.
            locations = _locations(posting)
            if not locations:
                continue
            israel_links += 1
            if job_id in known:
                continue
            title = posting.get("title")
            url = posting.get("absolute_url")
            description = _desc(posting.get("content"))
            if not isinstance(title, str) or not title.strip() or not description:
                raise ValueError("missing title or description")
            if not _url_valid(url, job_id):
                raise ValueError("posting URL does not match employer and ID")
            row = {"employer": COMPANY, "requisition_id": job_id,
                   "id_kind": "greenhouse_post_id", "title": title.strip(),
                   "locations": locations, "description": description, "date_posted": None,
                   "updated_at": posting.get("updated_at"), "url": url,
                   "source": "official_greenhouse_feed"}
            if len(rows) < limit:
                rows.append(row)
            else:
                pending += 1
        except (ValueError, TypeError) as exc:
            errors.append(f"record {idx}: {exc}")
    return {"company": COMPANY, "source_url": SOURCE_URL, "rows": rows,
            "total": len(raw), "discovered": len(raw), "israel_links": israel_links,
            "accepted": len(rows), "pending": pending, "errors": errors,
            "status": "Complete" if not errors and not pending else "Partial",
            "complete_inventory": False}
