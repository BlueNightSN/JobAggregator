"""Mobileye's public Lever EU postings feed, read-only, transport injected.
Employer ownership: https://careers.mobileye.com/jobs links to jobs.eu.lever.co/mobileye.
API documentation: https://github.com/lever/postings-api
Robots (checked 2026-12-29): https://api.eu.lever.co/robots.txt Allow: /; Crawl-delay: 1.
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit
from uuid import UUID

COMPANY = "Mobileye"
SOURCE_URL = "https://api.eu.lever.co/v0/postings/mobileye?mode=json"
BOARD_URL = "https://jobs.eu.lever.co/mobileye"
API_DOC = "https://github.com/lever/postings-api"
MAX_BYTES = 30_000_000
_ISRAEL = re.compile(r"(?:^|[,\s])israel\s*$", re.I)
_REMOTE = re.compile(r"\b(remote|worldwide|global|anywhere)\b", re.I)


def allowed_url(url: str) -> bool:
    """Only the documented public listing GET, never an application endpoint."""
    return isinstance(url, str) and url == SOURCE_URL


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif not self.hidden and tag in ("li", "p", "br", "div", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("li", "p", "div", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _text(s):
    return "\n".join(line.strip() for line in s.strip().splitlines() if line.strip())


def _html(s):
    p = _Plain()
    p.feed(s)
    p.close()
    return _text("".join(p.parts))


def _string(value):
    return value.strip() if isinstance(value, str) else ""


def _israel_locations(row):
    categories = row.get("categories")
    if not isinstance(categories, dict):
        return []
    if _string(row.get("workplaceType")).casefold() == "remote":
        return []
    primary = _string(categories.get("location"))
    all_locations = categories.get("allLocations")
    if not isinstance(all_locations, list):
        all_locations = []
    locations = []
    for loc in [primary, *all_locations]:
        loc = _string(loc)
        # Never infer Israel from a city name alone. Country is primary-only;
        # include alternate physical Israel addresses only with explicit suffix.
        if not loc or _REMOTE.search(loc):
            continue
        primary_il = loc == primary and _string(row.get("country")).upper() == "IL"
        explicit = bool(_ISRAEL.search(loc))
        if primary_il or explicit:
            if primary_il and "," in loc and not explicit:
                # Reject contradictory primary location rather than trust metadata.
                continue
            if loc not in locations:
                locations.append(loc)
    return locations


def _description(row):
    blocks = []
    plaintext = _string(row.get("descriptionPlain"))
    start = _text(plaintext) if plaintext else _html(_string(row.get("description")))
    if start:
        blocks.append(start)
    sections = row.get("lists")
    if sections is not None and not isinstance(sections, list):
        raise ValueError("invalid lists")
    for section in sections or []:
        if not isinstance(section, dict):
            raise ValueError("invalid description list")
        body = _html(_string(section.get("content")))
        if body:
            heading = _string(section.get("text"))
            blocks.append((heading + "\n" if heading else "") + body)
    tail = _string(row.get("additionalPlain"))
    tail = _text(tail) if tail else _html(_string(row.get("additional")))
    if tail:
        blocks.append(tail)
    return "\n\n".join(blocks)


def _posting_id(row):
    raw = row.get("id")
    if not isinstance(raw, str):
        raise ValueError("missing posting ID")
    try:
        normalized = str(UUID(raw))
    except ValueError as exc:
        raise ValueError("invalid posting UUID") from exc
    if raw != normalized:
        raise ValueError("noncanonical posting UUID")
    return normalized


def _normalize(row, job_id, locations):
    title = _string(row.get("text"))
    url = _string(row.get("hostedUrl"))
    description = _description(row)
    if not title or not description:
        raise ValueError("missing title or full description")
    # Trust the exact official tenant and posting UUID only.
    if url != f"{BOARD_URL}/{job_id}":
        raise ValueError("hosted URL does not match Mobileye Europe tenant and posting ID")
    return {
        "employer": COMPANY, "requisition_id": job_id,
        "id_kind": "lever_posting_id", "title": title, "locations": locations,
        "description": description, "date_posted": None, "url": url,
        "source": "official_lever_eu_feed",
    }


def collect(read, known_ids=(), limit=5):
    """Make one GET through read(url)->bytes. No network retry or DB writes.
    All public feed postings can be evaluated; only exact Israeli locations and
    unknown IDs enter the bounded batch. No publication date is invented.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    body = read(SOURCE_URL)
    if not isinstance(body, (bytes, bytearray)) or not body or len(body) > MAX_BYTES:
        raise ValueError("invalid or oversized feed response")
    raw = json.loads(body)
    if not isinstance(raw, list):
        raise ValueError("expected list of Lever public postings")
    known = {str(x) for x in known_ids}
    seen = set()
    rows = []
    errors = []
    israel_links = 0
    pending = 0
    for idx, posting in enumerate(raw):
        if not isinstance(posting, dict):
            errors.append(f"record {idx}: not an object")
            continue
        try:
            job_id = _posting_id(posting)
            if job_id in seen:
                raise ValueError("duplicate posting ID")
            seen.add(job_id)
            locations = _israel_locations(posting)
            if not locations:
                continue
            israel_links += 1
            if job_id in known:
                continue
            row = _normalize(posting, job_id, locations)
            if len(rows) < limit:
                rows.append(row)
            else:
                pending += 1
        except (ValueError, TypeError) as exc:
            errors.append(f"record {idx}: {exc}")
    return {
        "company": COMPANY, "source_url": SOURCE_URL,
        "rows": rows, "total": len(raw), "israel_links": israel_links,
        "discovered": len(raw), "accepted": len(rows), "pending": pending,
        "errors": errors, "status": "Complete" if not errors else "Partial",
        # No closure inference from this discovery feed or returned batch.
        "complete_inventory": False,
    }
