"""Local JobAggregator dashboard with optional incremental Israel collection."""
from __future__ import annotations
import argparse
import os
from dataclasses import dataclass
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import hashlib
import time
import incremental
import priority_watch
import priority_feed
from urllib.parse import urlsplit
import webbrowser
from career_filters import balanced_title_status, title_matches, experience_decision
import tkinter as tk
from tkinter import ttk,messagebox

ROOT=Path(__file__).resolve().parent
DEFAULT_DB=ROOT/'data'/'jobs.sqlite3'
UNKNOWN='(Unknown)'
ALL='All'
JOB_FIELDS=('last_seen','employer','title','location','geo_status','source_label','scope_status','status','url')
JOB_COLUMNS=('Last seen','Employer','Job title','Location','Posting geography','Source','Company evidence','Listing status','Job URL')
CAREER_FIELDS=('last_seen','employer','title','location','title_status','experience_status','experience_reason','source_label','status','url')
CAREER_COLUMNS=('Last seen','Employer','Job title','Location','Title filter','Experience evidence','Reason from saved data','Source','Listing status','Job URL')
RUN_FIELDS=('captured_at','label','kind','status','observed','advertised_total','error')
RUN_COLUMNS=('Last run','Source','Type','Result','Observed','Expected','Details')
COMPANY_FIELDS=('name','domain','israel_status','evidence_kind','advertised_jobs','updated_at')
COMPANY_COLUMNS=('Company','Domain','Israel evidence','Evidence type','Provider advertised jobs','Updated')
COLLECTION_FIELDS=('kind','status','received','advertised_total','next_offset','updated_at','reason')
COLLECTION_COLUMNS=('Collection','Status','Received','Advertised total','Next offset','Updated','Details')

@dataclass(frozen=True)
class Snapshot:
    rows: tuple[dict,...]=()
    sources: tuple[dict,...]=()
    counts: dict | None=None
    last_run: dict | None=None
    missing: bool=False
    filtered_listings: int=0
    filtered_unique: int=0
    page: int=1
    pages: int=1
    source_page: int=1
    source_pages: int=1
    scope_available: bool=False
    scope_applied: str='All collected'
    company_rows: tuple[dict,...]=()
    collection_rows: tuple[dict,...]=()
    company_page: int=1
    company_pages: int=1
    collection_page: int=1
    collection_pages: int=1
    catalogue_summary: dict | None=None
    geo_available: bool=False
    geo_applied: str='All collected (archive + Israel)'
    geo_counts: dict | None=None
    israel_collection: dict | None=None
    israel_partitions: tuple[dict,...]=()
    career_counts: dict | None=None

SCOPE_VERIFIED='In-scope companies'
SCOPE_ALL='All collected'
SCOPE_UNKNOWN='Unclassified or held'
GEO_ISRAEL='Israel-located jobs'
GEO_REMOTE='Remote eligible in Israel'
GEO_UNKNOWN='Uncertain or conflicting location'
GEO_ARCHIVE='Prior worldwide archive'
GEO_CLOSED='Closed / history'
GEO_ALL='All collected (archive + Israel)'
IL_SOURCE='freehire_il_location'
# Four exact source-only partitions independently approved for the IL feed.
# Endpoint order and scope key reproduce the collector contract; no fuzzy URL
# matching, arbitrary source value, role/company/country filter or replay.
IL_PARTITIONS=(
    ("Jobgether","&source=jobgether"),
    ("LinkedIn","&source=linkedin"),
    ("Comeet","&source=comeet"),
    ("Other sources","&source_exclude=jobgether&source_exclude=linkedin&source_exclude=comeet"),
)
def il_base(offset):
    return f'https://freehire.me/api/v1/jobs/search?countries=IL&limit=100&offset={offset}&sort=created_at&order=asc'
def partition_key(suffix):
    return 'israel_partition:'+hashlib.sha256((il_base(0)+suffix).encode()).hexdigest()[:24]
def exact_il_endpoint(endpoint,offset,scope_key=IL_SOURCE):
    if not isinstance(endpoint,str) or type(offset) is not int or not 0<=offset<=9900 or offset%100:return 0
    base=il_base(offset)
    if incremental.exact_endpoint(endpoint,offset,scope_key):return 1
    if endpoint.startswith('https://freehire.me/api/v1/agent/jobs/search?') and endpoint.endswith('&description_format=text'):
        endpoint=endpoint.replace('/api/v1/agent/jobs/search?', '/api/v1/jobs/search?').removesuffix('&description_format=text')
    if endpoint==base:return int(scope_key==IL_SOURCE)
    return int(any(endpoint==base+suffix and scope_key==partition_key(suffix) for _,suffix in IL_PARTITIONS))
PAGE_SIZE=200
MAX_PAGE_SIZE=500
JOB_SORT_SQL={
    'last_seen':'l.last_seen','first_seen':'l.first_seen','employer':'l.employer COLLATE NOCASE',
    'title':'l.title COLLATE NOCASE','location':'l.location COLLATE NOCASE',
    'geo_status':'geo_status COLLATE NOCASE','source_label':'s.label COLLATE NOCASE','scope_status':'scope_status COLLATE NOCASE','status':'l.status','url':'l.url COLLATE NOCASE'}
RUN_SORT_SQL={
    'captured_at':'r.captured_at','label':'s.label COLLATE NOCASE','kind':'s.kind COLLATE NOCASE',
    'status':'r.status COLLATE NOCASE','observed':'r.observed','advertised_total':'r.advertised_total',
    'error':'r.error COLLATE NOCASE'}
CAREER_SORT_SQL={'title_status':'title_status COLLATE NOCASE','experience_status':'experience_status COLLATE NOCASE','experience_reason':'experience_reason COLLATE NOCASE'}
COMPANY_SORT_SQL={'name':'name COLLATE NOCASE','domain':'domain COLLATE NOCASE','israel_status':'israel_status','evidence_kind':'evidence_kind','advertised_jobs':'advertised_jobs','updated_at':'updated_at'}
COLLECTION_SORT_SQL={'kind':'kind','status':'status','received':'received','advertised_total':'advertised_total','next_offset':'next_offset','updated_at':'updated_at','reason':'reason'}
def page_bound(value,size,total):
    pages=max(1,(total+size-1)//size)
    return min(max(1,int(value)),pages),pages

def like_value(text):
    return '%'+text.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'

def filter_sql(filters):
    """Bound parameters and whitelisted fields only. Empty unknown locations
    and historical status remain explicitly searchable."""
    f=filters or {}; clauses=[];args=[]
    for key,field in (('employer','l.employer'),('location','l.location'),('source','s.label')):
        value=str(f.get(key,ALL)).strip()
        if not value or value==ALL:continue
        if key=='location' and value==UNKNOWN:clauses.append("trim(l.location)=''");continue
        if key=='source':
            clauses.append("(s.label LIKE ? ESCAPE '\\' OR l.source_key LIKE ? ESCAPE '\\')")
            args.extend([like_value(value),like_value(value)])
        else:
            clauses.append(field+" LIKE ? ESCAPE '\\'")
            args.append(like_value(value))
    status=str(f.get('status',ALL))
    if status!=ALL:
        clauses.append('l.status=?');args.append({'Listed':'open','Not listed (historical)':'not_listed'}.get(status,status))
    searchable=('l.employer','l.title','l.location','s.label','l.url')
    for token in str(f.get('text',''))[:500].split()[:20]:
        clauses.append('('+' OR '.join(c+" LIKE ? ESCAPE '\\'" for c in searchable)+')')
        args.extend([like_value(token)]*len(searchable))
    return (' WHERE '+' AND '.join(clauses) if clauses else ''),tuple(args)

def load_snapshot(path:Path,*,filters=None,sort=('last_seen',True),page=1,page_size=PAGE_SIZE,
                  source_sort=('captured_at',True),source_page=1,scope=SCOPE_ALL,company_sort=('name',False),company_page=1,collection_sort=('updated_at',True),collection_page=1,geo=GEO_ALL,
                  career_filters=None,balanced=False,stretch=False,job_ids=None)->Snapshot:
    """One consistent read transaction; SQL pages only, no all-row materialization."""
    if type(page_size) is not int or not 1<=page_size<=MAX_PAGE_SIZE:raise ValueError('invalid page size')
    if geo not in (GEO_ISRAEL,GEO_REMOTE,GEO_UNKNOWN,GEO_ARCHIVE,GEO_ALL,GEO_CLOSED):raise ValueError('invalid geography view')
    if stretch:
        balanced=True
    if balanced:
        if career_filters is not None:
            raise ValueError('choose one career filter')
        career_filters=(True,True)
    if career_filters is not None:
        if type(career_filters) is not tuple or len(career_filters)!=2 or any(type(v) is not bool for v in career_filters):raise ValueError('invalid career filters')
        geo=GEO_ISRAEL;scope=SCOPE_ALL
    allowed_sort={**JOB_SORT_SQL,**CAREER_SORT_SQL} if career_filters is not None else JOB_SORT_SQL
    if sort[0] not in allowed_sort or source_sort[0] not in RUN_SORT_SQL or company_sort[0] not in COMPANY_SORT_SQL or collection_sort[0] not in COLLECTION_SORT_SQL:raise ValueError('invalid sort field')
    path=Path(path).resolve()
    if not path.is_file():return Snapshot(counts={},missing=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.row_factory=sqlite3.Row;db.create_function('exact_il_endpoint',3,exact_il_endpoint,deterministic=True)
        db.create_function('priority_exact_job',2,priority_watch.exact_job,deterministic=True)
        db.create_function('priority_feed_exact',4,priority_feed.exact,deterministic=True)
        if career_filters is not None:
            if balanced:
                db.create_function('balanced_status',1,balanced_title_status,deterministic=True)
                db.create_function('career_title_ok',1,lambda t:bool(balanced_title_status(t)),deterministic=True)
            else:
                db.create_function('career_title_ok',1,title_matches,deterministic=True)
            def experience_matches(title, description):
                decision=experience_decision(title or '',description or '')
                if balanced:
                    return decision.eligible and decision.stretch==stretch
                return decision.eligible
            db.create_function('career_exp_ok',2,experience_matches,deterministic=True)
            db.create_function('career_exp_label',2,lambda t,d:experience_decision(t or '',d or '').label,deterministic=True)
            db.create_function('career_exp_reason',2,lambda t,d:experience_decision(t or '',d or '').reason,deterministic=True)
            db.create_function('career_exp_unknown',2,lambda t,d:int(experience_decision(t or '',d or '').unknown),deterministic=True)
        db.execute('BEGIN')
        geo_tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('israel_listing_scope','live_attempts','israel_pages','israel_page_items','israel_collections')")}
        geo_available={'israel_listing_scope','live_attempts','israel_pages','israel_page_items','israel_collections'}<=geo_tables
        if geo_available:
            # This table is produced only by the independently tested IL
            # classifier. Require its bound real receipt; never infer country
            # from title, company HQ, free-form location, state abbreviation,
            # or previous worldwide provider-marked rows.
            binding=(" FROM israel_listing_scope g JOIN live_attempts p ON p.id=g.receipt_id"
                     " JOIN israel_pages pg ON pg.receipt_id=p.id JOIN israel_collections gc ON gc.scope_key=pg.scope_key"
                     " JOIN israel_page_items i ON i.scope_key=pg.scope_key AND i.offset=pg.offset AND i.item_id=g.listing_id"
                     " WHERE g.source_key=l.source_key AND g.listing_id=l.listing_id AND g.source_key='freehire_il_location'"
                     " AND pg.endpoint=p.endpoint AND exact_il_endpoint(p.endpoint,pg.offset,pg.scope_key)=1"
                     " AND json_valid(g.geography_json) AND g.country_code='IL' AND p.source_key='freehire_global' AND p.state='received' AND p.http_status=200"
                     " AND p.terminal_at IS NOT NULL AND length(p.body_sha256)=64")
            raw_link="EXISTS(SELECT 1 FROM israel_listing_scope u WHERE u.source_key=l.source_key AND u.listing_id=l.listing_id)"
            local="EXISTS(SELECT 1"+binding+" AND g.location_kind='local_address')"
            multi="EXISTS(SELECT 1"+binding+" AND g.location_kind='multi_country')"
            remote="EXISTS(SELECT 1"+binding+" AND g.location_kind='remote_eligible')"
            held="EXISTS(SELECT 1 FROM israel_listing_scope u WHERE u.source_key=l.source_key AND u.listing_id=l.listing_id AND (u.country_code<>'IL' OR u.location_kind NOT IN ('local_address','multi_country','remote_eligible')))"
            local_ok="(("+local+" OR "+multi+") AND NOT "+held+" AND NOT "+remote+")"
            remote_ok="("+remote+" AND NOT "+held+" AND NOT "+local+" AND NOT "+multi+")"
            geo_expr=("CASE WHEN "+local_ok+" AND "+multi+" THEN 'Israel included (multi-country)' WHEN "+local_ok+
                " THEN 'Israel location verified' WHEN "+remote_ok+" THEN 'Remote eligible in Israel' WHEN "+raw_link+
                " THEN 'Uncertain or conflicting location' ELSE 'Prior worldwide / unclassified archive' END")
        else:
            raw_link=local_ok=remote_ok="0"
            geo_expr="'Prior worldwide / unclassified archive'"
        priority_tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('priority_listing_scope','priority_receipts','priority_queue')")}
        priority_available=priority_tables=={'priority_listing_scope','priority_receipts','priority_queue'}
        if priority_available:
            proof=priority_watch.PROOF_SQL
            local_ok="("+local_ok+" OR "+proof+")"
            raw_link="("+raw_link+" OR "+priority_watch.RAW_SQL+")"
            geo_expr="CASE WHEN "+proof+" THEN 'Israel location verified (official)' ELSE "+geo_expr+" END"
        feed_tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('priority_feed_scope','priority_feed_receipts')")}
        feed_available=feed_tables=={'priority_feed_scope','priority_feed_receipts'}
        if feed_available:
            proof=priority_feed.PROOF_SQL
            local_ok="("+local_ok+" OR "+proof+")"
            raw_link="("+raw_link+" OR "+priority_feed.RAW_SQL+")"
            geo_expr="CASE WHEN "+proof+" THEN 'Israel location verified (official feed)' ELSE "+geo_expr+" END"
        unknown_geo="("+raw_link+" AND NOT "+local_ok+" AND NOT "+remote_ok+")"
        archive_geo="NOT "+raw_link
        il_state=db.execute("SELECT * FROM israel_collections WHERE scope_key=?",(IL_SOURCE,)).fetchone() if geo_available else None
        partition_states=()
        if geo_available:
            entries=[]
            for label,suffix in IL_PARTITIONS:
                key=partition_key(suffix)
                row=db.execute("SELECT * FROM israel_collections WHERE scope_key=?",(key,)).fetchone()
                if row:entries.append(dict(row,partition_label=label))
            partition_states=tuple(entries)
        has_checks=db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='israel_closed'").fetchone()
        closed="l.job_id IN (SELECT job_id FROM israel_closed)" if has_checks else "0"
        active="NOT ("+closed+")"
        closed_history="("+local_ok+" AND "+closed+")"
        local_ok="("+local_ok+" AND "+active+")"
        geo_where={GEO_ISRAEL:local_ok,GEO_REMOTE:remote_ok,GEO_UNKNOWN:unknown_geo,GEO_ARCHIVE:archive_geo,
                   GEO_ALL:active if has_checks else None,GEO_CLOSED:closed_history}[geo]
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('company_catalog','company_listing_scope')")}
        scoped=tables=={'company_catalog','company_listing_scope'}
        scope_applied=scope if scoped else SCOPE_ALL
        verified="EXISTS(SELECT 1 FROM company_listing_scope x JOIN company_catalog c ON c.company_key=x.company_key WHERE x.source_key=l.source_key AND x.listing_id=l.listing_id AND c.israel_status='verified')"
        hiring="EXISTS(SELECT 1 FROM company_listing_scope x JOIN company_catalog c ON c.company_key=x.company_key WHERE x.source_key=l.source_key AND x.listing_id=l.listing_id AND c.israel_status='candidate' AND c.evidence_kind='provider_open_il_jobs')"
        in_scope="("+verified+" OR "+hiring+")"
        linked="EXISTS(SELECT 1 FROM company_listing_scope x WHERE x.source_key=l.source_key AND x.listing_id=l.listing_id)"
        scope_expr=("CASE WHEN "+verified+" THEN 'Israel operation verified' WHEN "+hiring+" THEN 'Hiring in Israel (provider)' WHEN "+linked+" THEN 'Company held' ELSE 'Unclassified' END") if scoped else "'Unclassified' "
        # Counts and page share the same read transaction.
        counts=dict(db.execute("""SELECT
            (SELECT count(DISTINCT job_id) FROM listings) AS unique_jobs,
            (SELECT count(*) FROM listings) AS stored_listings,
            (SELECT count(DISTINCT job_id) FROM listings l WHERE status='open' AND """+active+""") AS current_jobs,
            (SELECT count(*) FROM listings l WHERE status='open' AND """+active+""") AS current_listings,
            (SELECT count(*) FROM sources) AS sources,
            (SELECT count(DISTINCT lower(trim(employer))) FROM listings) AS employers,
            (SELECT count(*) FROM runs WHERE status='complete') AS complete_runs,
            (SELECT count(*) FROM runs WHERE status='partial') AS partial_runs""").fetchone())
        where,args=filter_sql(filters)
        if geo_where is not None:where+=(' AND ' if where else ' WHERE ')+geo_where
        if geo==GEO_CLOSED and (filters or {}).get('status')=='Closed':
            where,args=filter_sql(dict(filters,status=ALL))
            where+=(' AND ' if where else ' WHERE ')+closed_history
        if scoped and scope_applied in (SCOPE_VERIFIED,SCOPE_UNKNOWN):
            where+=(' AND ' if where else ' WHERE ')+(in_scope if scope_applied==SCOPE_VERIFIED else 'NOT '+in_scope)
        if job_ids is not None:
            ids=tuple(job_ids)
            where+=(' AND ' if where else ' WHERE ')+('l.job_id IN ('+','.join('?' for _ in ids)+')' if ids else '0')
            args=(*args,*ids)
        join=' FROM listings l JOIN sources s ON s.key=l.source_key'
        career_counts=None;career_projection=''
        if career_filters is not None:
            use_title,use_experience=career_filters
            title_pred='career_title_ok(l.title)=1'; exp_pred='career_exp_ok(l.title,l.description)=1'
            # Count the unchanged Israel inventory and the entire filtered
            # cohort before page slicing, even when either toggle is off.
            current=' AND '.join(p for enabled,p in ((use_title,'title_ok=1'),(use_experience,'exp_ok=1')) if enabled) or '1'
            unknown_expr = "career_exp_unknown(l.title,l.description)"
            if balanced:
                unknown_expr = "CASE WHEN trim(coalesce(l.description,''))='' THEN 1 ELSE "+unknown_expr+" END"
            hint_counts = (
                ",count(DISTINCT CASE WHEN "+current+" AND hint='Entry hint' THEN job_id END) AS entry_hints"
                ",count(DISTINCT CASE WHEN "+current+" AND hint='Mid-level hint' THEN job_id END) AS mid_hints"
                ",count(DISTINCT CASE WHEN "+current+" AND hint='Check coding' THEN job_id END) AS coding_review"
                if balanced else ""
            )
            career_counts=dict(db.execute('WITH candidate AS MATERIALIZED (SELECT l.job_id,career_title_ok(l.title) AS title_ok,'
                'career_exp_ok(l.title,l.description) AS exp_ok,'+unknown_expr+' AS unknown,'
                'career_exp_label(l.title,l.description) AS exp_label'+
                (',balanced_status(l.title) AS hint' if balanced else '')+join+where+') SELECT '
                'count(DISTINCT job_id) AS base,count(DISTINCT CASE WHEN title_ok=1 THEN job_id END) AS title_only,'
                'count(DISTINCT CASE WHEN exp_ok=1 THEN job_id END) AS experience_only,'
                'count(DISTINCT CASE WHEN title_ok=1 AND exp_ok=1 THEN job_id END) AS both,'
                'count(DISTINCT CASE WHEN '+current+' AND unknown=1 THEN job_id END) AS matching_unknown,'
                "count(DISTINCT CASE WHEN "+current+" AND unknown=0 AND exp_label IN ('0–2 years range','0–1 year minimum','Minimum below 2 years') THEN job_id END) AS matching_known_0_2,"
                "count(DISTINCT CASE WHEN "+current+" AND exp_label LIKE 'Entry-level title%' THEN job_id END) AS matching_entry_title,"
                "count(DISTINCT CASE WHEN "+current+" AND exp_label='Over 2 years required' THEN job_id END) AS matching_over_2"
                +hint_counts+' FROM candidate',args).fetchone())
            for enabled,pred in ((use_title,title_pred),(use_experience,exp_pred)):
                if enabled:where+=(' AND ' if where else ' WHERE ')+pred
            title_status = ("balanced_status(l.title)" if balanced else
                            "CASE WHEN career_title_ok(l.title)=1 THEN 'Matches' ELSE 'Other title' END")
            experience_status = "career_exp_label(l.title,l.description)"
            experience_reason = "career_exp_reason(l.title,l.description)"
            if balanced:
                # A title range is a review cue, not a verified requirement.
                title_only = "trim(coalesce(l.description,''))=''"
                experience_status = ("CASE WHEN "+title_only+" AND career_exp_label(l.title,l.description) NOT LIKE 'Stretch%' AND career_exp_label(l.title,l.description)<>'Over 2 years required' THEN 'Unknown' ELSE "+experience_status+" END")
                experience_reason = ("CASE WHEN "+title_only+" AND career_exp_label(l.title,l.description) NOT LIKE 'Stretch%' AND career_exp_label(l.title,l.description)<>'Over 2 years required' THEN 'No description. Verify requirements and schedule.' "
                                     "ELSE "+experience_reason+" END")
            career_projection=(", "+title_status+" AS title_status,"
                +experience_status+" AS experience_status,"+experience_reason+" AS experience_reason")
        if where:
            filtered,unique=db.execute('SELECT count(*),count(DISTINCT l.job_id)'+join+where,args).fetchone()
        else:filtered,unique=counts['stored_listings'],counts['unique_jobs']
        geo_counts={}
        for label,predicate in (('israel',local_ok),('closed',closed_history),('remote',remote_ok),('uncertain',unknown_geo),('archive',archive_geo)):
            n,j=db.execute('SELECT count(*),count(DISTINCT l.job_id) FROM listings l WHERE '+predicate).fetchone()
            geo_counts[label]={'listings':n,'unique_jobs':j}
        page,pages=page_bound(page,page_size,filtered)
        status_expr="CASE WHEN "+closed+" THEN 'closed' ELSE l.status END"
        order=(status_expr if sort[0]=='status' else allowed_sort[sort[0]])+(' DESC' if sort[1] else ' ASC')+',l.source_key,l.listing_id'
        rows=tuple(dict(r) for r in db.execute("""SELECT l.source_key,l.listing_id,l.job_id,l.employer,l.title,l.url,
             l.location,l.first_seen,l.last_seen,"""+status_expr+" AS status,s.label AS source_label,s.kind,"+scope_expr+" AS scope_status,"+geo_expr+" AS geo_status"+career_projection+join+where+
             ' ORDER BY '+order+' LIMIT ? OFFSET ?',(*args,page_size,(page-1)*page_size)))
        source_page,source_pages=page_bound(source_page,page_size,counts['sources'])
        sorder=RUN_SORT_SQL[source_sort[0]]+(' DESC' if source_sort[1] else ' ASC')+',s.key'
        sources=tuple(dict(r) for r in db.execute("""SELECT s.key,s.label,s.kind,s.authority,
             r.captured_at,coalesce(r.status,'not scanned') AS status,r.observed,r.advertised_total,r.error
             FROM sources s LEFT JOIN runs r ON r.id=(
                SELECT rr.id FROM runs rr WHERE rr.source_key=s.key
                ORDER BY rr.captured_at DESC,rr.rowid DESC LIMIT 1) ORDER BY """+sorder+' LIMIT ? OFFSET ?',
                (page_size,(source_page-1)*page_size)))
        last=db.execute("""SELECT r.*,s.label FROM runs r JOIN sources s ON s.key=r.source_key
            ORDER BY r.captured_at DESC,r.rowid DESC LIMIT 1""").fetchone()
        # Optional catalogue/progress projection, bounded exactly like jobs.
        company_rows=();collection_rows=();company_pages=collection_pages=1
        if not scoped:company_page=1;collection_page=1
        summary={}
        catalogue_columns={r[1] for r in db.execute('PRAGMA table_info(company_catalog)')} if scoped else set()
        if {'company_key',*COMPANY_FIELDS}<=catalogue_columns:
            summary.update(dict(db.execute("""SELECT count(*) AS companies,
                sum(CASE WHEN israel_status='verified' THEN 1 ELSE 0 END) AS verified,
                sum(CASE WHEN israel_status='candidate' AND evidence_kind='provider_open_il_jobs' THEN 1 ELSE 0 END) AS hiring,
                coalesce(sum(advertised_jobs),0) AS provider_advertised_jobs
                FROM company_catalog""").fetchone()))
            summary['scoped_listings'],summary['scoped_unique_jobs']=db.execute('SELECT count(*),count(DISTINCT l.job_id) FROM listings l WHERE '+in_scope).fetchone()
            company_page,company_pages=page_bound(company_page,page_size,summary['companies'])
            order=COMPANY_SORT_SQL[company_sort[0]]+(' DESC' if company_sort[1] else ' ASC')+',company_key'
            company_rows=tuple(dict(r) for r in db.execute('SELECT '+','.join(COMPANY_FIELDS)+
                ' FROM company_catalog ORDER BY '+order+' LIMIT ? OFFSET ?',
                (page_size,(company_page-1)*page_size)))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_collections'").fetchone():
            total=db.execute('SELECT count(*) FROM company_collections').fetchone()[0]
            collection_page,collection_pages=page_bound(collection_page,page_size,total)
            co=COLLECTION_SORT_SQL[collection_sort[0]]+(' DESC' if collection_sort[1] else ' ASC')+',collection_key'
            collection_rows=tuple(dict(r) for r in db.execute('SELECT collection_key,'+','.join(COLLECTION_FIELDS)+
                ' FROM company_collections ORDER BY '+co+' LIMIT ? OFFSET ?', (page_size,(collection_page-1)*page_size)))
            summary['discovery']=[dict(r) for r in db.execute("SELECT kind,status,received,advertised_total FROM company_collections WHERE kind IN ('hiring_il','hq_il') ORDER BY kind LIMIT 2")]
            summary['bulk']=dict(db.execute("""SELECT count(*) AS groups,coalesce(sum(received),0) AS received,
                 coalesce(sum(CASE WHEN status='complete' THEN 1 ELSE 0 END),0) AS complete,
                 coalesce(sum(CASE WHEN status='partial' THEN 1 ELSE 0 END),0) AS partial,
                 coalesce(sum(CASE WHEN status NOT IN ('complete','partial') THEN 1 ELSE 0 END),0) AS held,
                 CASE WHEN count(*)=count(advertised_total) THEN coalesce(sum(advertised_total),0) ELSE NULL END AS advertised
                 FROM company_collections WHERE kind='jobs'""").fetchone())
            collection_columns={r[1] for r in db.execute('PRAGMA table_info(company_collections)')}
            queue_exists=bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_bulk_queue'").fetchone())
            if queue_exists:
                summary['queue']={r[0]:r[1] for r in db.execute("SELECT status,count(*) FROM company_bulk_queue GROUP BY status")}
            if 'slug' in catalogue_columns and 'slugs_json' in collection_columns:
                eligible="(cc.israel_status='verified' OR (cc.israel_status='candidate' AND cc.evidence_kind='provider_open_il_jobs'))"
                # Actual bulk queue, not merely already-submitted groups.
                assigned_query=("SELECT DISTINCT value AS slug FROM company_bulk_queue q,json_each(CASE WHEN json_valid(q.slugs_json) THEN q.slugs_json ELSE '[]' END)"
                    if queue_exists else "SELECT DISTINCT value AS slug FROM company_collections c,json_each(CASE WHEN json_valid(c.slugs_json) THEN c.slugs_json ELSE '[]' END) WHERE c.kind='jobs'")
                summary['ungrouped_companies']=db.execute("WITH assigned AS ("+assigned_query+") SELECT count(*) FROM company_catalog cc WHERE "+eligible+
                    " AND NOT EXISTS(SELECT 1 FROM assigned a WHERE a.slug=cc.slug)").fetchone()[0]
        db.rollback()
    return Snapshot(rows,sources,counts,dict(last) if last else None,False,
                    filtered,unique,page,pages,source_page,source_pages,scoped,scope_applied,company_rows,collection_rows,company_page,company_pages,collection_page,collection_pages,summary,geo_available or priority_available or feed_available,geo,geo_counts,dict(il_state) if il_state else None,partition_states,career_counts)

def db_signature(path):
    """Read-only file/WAL revision check. Polling unchanged data is free."""
    out=[]
    for p in (Path(path),Path(str(path)+'-wal')):
        try:
            st=p.stat();out.append((st.st_size,st.st_mtime_ns))
        except FileNotFoundError:out.append(None)
    return tuple(out)
def display_status(row):
    return {'open':'Listed','closed':'Closed','not_listed':'Not listed (historical)'}.get(row.get('status'),row.get('status') or UNKNOWN)

def display_location(row):return str(row.get('location') or '').strip() or UNKNOWN

def matches(rows,*,text='',employer=ALL,location=ALL,source=ALL,status=ALL):
    q=text.casefold().strip()
    for row in rows:
        if employer!=ALL and row['employer']!=employer:continue
        if location!=ALL and display_location(row)!=location:continue
        if source!=ALL and row['source_label']!=source:continue
        if status!=ALL and display_status(row)!=status:continue
        if q and not all(term in ' '.join((str(row.get(k) or '') for k in
             ('employer','title','location','source_label','url'))).casefold()
             for term in q.split()):continue
        yield row

def sort_rows(rows,field='last_seen',descending=True):
    def key(row):
        if field in {'first_seen','last_seen','captured_at','observed','advertised_total','stored_listings','currently_listed'}:
            value=row.get(field); return value if isinstance(value,(int,float)) else -1
        if field=='location':return display_location(row).casefold()
        if field=='status' and 'listing_id' in row:return display_status(row).casefold()
        return str(row.get(field) or '').casefold()
    return sorted(rows,key=key,reverse=descending)

def stamp(value):
    if value is None:return '—'
    try:return datetime.fromtimestamp(value).strftime('%Y-%m-%d %H:%M')
    except (ValueError,TypeError,OverflowError,OSError):return '—'

def safe_job_url(value):
    if not isinstance(value,str) or len(value)>8192 or any(ord(c)<33 for c in value):return False
    try:
        u=urlsplit(value)
        return u.scheme.lower() in ('http','https') and bool(u.hostname) and not u.username and not u.password and '\\' not in value
    except ValueError:return False

def safe_alert_job_url(value,expected):
    from linkedin_alerts import job_id,canonical
    found=job_id(value)
    return found is not None and found==expected and value==canonical(found)

def open_alert_in_edge(value,expected):
    # Only invoked from an explicit UI gesture; never resolve or scrape URLs.
    if not safe_alert_job_url(value,expected):
        raise ValueError("Not an exact canonical LinkedIn job link")
    if os.name=="nt":
        os.startfile("microsoft-edge:"+value)
    else:
        webbrowser.get("microsoft-edge").open_new_tab(value)

class Dashboard:
    def __init__(self,root:tk.Tk,path:Path):
        self.root=root;self.path=path;self.snapshot=None;self.sort=('last_seen',True)
        self.run_sort=('captured_at',True);self.row_by_iid={};self.run_by_iid={}
        self.refresh_timer=None;self.filter_timer=None
        self.page=1;self.source_page=1;self.company_page=1;self.collection_page=1;self.signature=None
        self.company_sort=('name',False);self.collection_sort=('updated_at',True)
        self.career_snapshot=None;self.career_page=1;self.career_sort=('last_seen',True);self.career_rows={};self.career_sig=None
        self.demo=path.name.casefold()=='fixture.sqlite3'
        root.title('JobAggregator | DEMO fixture data' if self.demo else 'JobAggregator | Jobs')
        root.geometry('1320x790');root.minsize(880,560)
        style=ttk.Style(root)
        try:style.theme_use('clam')
        except tk.TclError:pass
        style.configure('Title.TLabel',font=('Segoe UI',20,'bold'))
        style.configure('Count.TLabel',font=('Segoe UI',12,'bold'),foreground='#1f3551')
        style.configure('Treeview',rowheight=28,font=('Segoe UI',10))
        style.configure('Treeview.Heading',font=('Segoe UI',10,'bold'))
        shell=ttk.Frame(root,padding=14);shell.pack(fill='both',expand=True)
        header=ttk.Frame(shell);header.pack(fill='x')
        ttk.Label(header,text='JobAggregator • DEMO / synthetic fixture' if self.demo else 'JobAggregator',style='Title.TLabel').pack(side='left')
        ttk.Button(header,text='Refresh',command=self.refresh).pack(side='right')
        self.auto=tk.BooleanVar(value=True)
        ttk.Checkbutton(header,text='Refresh display every 10s',variable=self.auto).pack(side='right',padx=12)
        self.fetch_timer=None
        self.priority_timer=None
        if path.resolve()==DEFAULT_DB.resolve() and path.is_file() and __import__("os").environ.get("JOBAGGREGATOR_LIVE")=="1":
            self.init_fetch(shell)
        self.count_text=tk.StringVar(value='No database yet')
        ttk.Label(shell,textvariable=self.count_text,style='Count.TLabel',padding=(0,12,0,2)).pack(anchor='w')
        self.scan_text=tk.StringVar(value='Waiting for stored data')
        ttk.Label(shell,textvariable=self.scan_text,wraplength=1100).pack(anchor='w',pady=(0,10))
        tabs=ttk.Notebook(shell);tabs.pack(fill='both',expand=True);self.tabs=tabs
        jobs=ttk.Frame(tabs,padding=8);sources=ttk.Frame(tabs,padding=8);catalogue=ttk.Frame(tabs,padding=8)
        self.career_tab=ttk.Frame(tabs,padding=8)
        tabs.add(jobs,text='All jobs');tabs.add(self.career_tab,text='Filtered jobs');tabs.add(sources,text='Sources & scans');tabs.add(catalogue,text='Companies & collection')
        filters=ttk.Frame(jobs);filters.pack(fill='x',pady=(0,10))
        self.search=tk.StringVar();self.employer=tk.StringVar(value=ALL);self.location=tk.StringVar(value=ALL)
        self.source=tk.StringVar(value=ALL);self.status=tk.StringVar(value=ALL)
        self.scope=tk.StringVar(value=SCOPE_ALL)
        self.geo=tk.StringVar(value=GEO_ISRAEL)
        ttk.Label(filters,text='Search').grid(row=0,column=0,sticky='w')
        search=ttk.Entry(filters,textvariable=self.search,width=32);search.grid(row=1,column=0,padx=(0,9),sticky='ew')
        self.combo={}
        for i,(key,var,width) in enumerate((('Employer',self.employer,19),('Location',self.location,20),('Source',self.source,19),('Status',self.status,18)),1):
            ttk.Label(filters,text=key).grid(row=0,column=i,sticky='w')
            box=ttk.Combobox(filters,textvariable=var,values=(ALL,),state='normal',width=width)
            box.grid(row=1,column=i,sticky='ew',padx=(0,9));self.combo[key]=box
        ttk.Button(filters,text='Clear',command=self.clear).grid(row=1,column=5)
        scopebar=ttk.Frame(jobs);scopebar.pack(fill='x',pady=(0,8))
        ttk.Label(scopebar,text='Posting geography:').pack(side='left')
        ttk.Combobox(scopebar,textvariable=self.geo,values=(GEO_ISRAEL,GEO_CLOSED,GEO_REMOTE,GEO_UNKNOWN,GEO_ARCHIVE,GEO_ALL),state='readonly',width=32).pack(side='left',padx=8)
        self.scope_text=tk.StringVar();ttk.Label(scopebar,textvariable=self.scope_text).pack(side='left')
        filters.columnconfigure(0,weight=1)
        for var in (self.search,self.employer,self.location,self.source,self.status,self.geo):var.trace_add('write',self.schedule_filter)
        mid=ttk.Frame(jobs);mid.pack(fill='both',expand=True)
        self.tree=self.table(mid,JOB_FIELDS,JOB_COLUMNS,(150,155,310,180,210,170,150,155,540),self.sort_by)
        self.tree.bind('<Double-1>',self.open_job)
        self.tree.bind('<Return>',self.open_job)
        self.tree.bind('<<TreeviewSelect>>',self.selection_changed)
        bottom=ttk.Frame(jobs);bottom.pack(fill='x',pady=(9,0))
        self.filtered_text=tk.StringVar()
        self.page_text=tk.StringVar(value='Page 1 / 1')
        ttk.Label(bottom,textvariable=self.filtered_text).pack(side='left')
        ttk.Button(bottom,text='Open selected job',command=self.open_job).pack(side='right')
        self.next_button=ttk.Button(bottom,text='Next ›',command=lambda:self.change_page(1));self.next_button.pack(side='right',padx=4)
        ttk.Label(bottom,textvariable=self.page_text).pack(side='right',padx=6)
        self.prev_button=ttk.Button(bottom,text='‹ Prev',command=lambda:self.change_page(-1));self.prev_button.pack(side='right',padx=4)
        self.selection=tk.StringVar(value='Select a job to see its source and first discovery date.')
        ttk.Label(jobs,textvariable=self.selection,wraplength=1100).pack(anchor='w',pady=(6,0))
        ttk.Label(sources,text='Latest actual collection result for every known source. Partial is not silently promoted to complete.').pack(anchor='w',pady=(0,10))
        self.runs=self.table(sources,RUN_FIELDS,RUN_COLUMNS,(150,210,130,135,100,100,500),self.sort_runs_by)
        source_nav=ttk.Frame(sources);source_nav.pack(fill='x',pady=(8,0))
        self.source_page_text=tk.StringVar(value='Page 1 / 1')
        self.source_next=ttk.Button(source_nav,text='Next ›',command=lambda:self.change_source_page(1));self.source_next.pack(side='right')
        ttk.Label(source_nav,textvariable=self.source_page_text).pack(side='right',padx=6)
        self.source_prev=ttk.Button(source_nav,text='‹ Prev',command=lambda:self.change_source_page(-1));self.source_prev.pack(side='right')

        self.catalogue_text=tk.StringVar(value='Company collection not started')
        ttk.Label(catalogue,textvariable=self.catalogue_text,wraplength=1100).pack(anchor='w',pady=(0,8))
        split=ttk.Panedwindow(catalogue,orient='vertical');split.pack(fill='both',expand=True)
        coll_frame=ttk.Frame(split,padding=4);comp_frame=ttk.Frame(split,padding=4)
        split.add(coll_frame,weight=2);split.add(comp_frame,weight=3)
        ttk.Label(coll_frame,text='Actual catalogue and bulk page progress',style='Count.TLabel').pack(anchor='w')
        self.collections=self.table(coll_frame,COLLECTION_FIELDS,COLLECTION_COLUMNS,(140,100,95,115,95,145,400),self.sort_collections_by)
        self.collection_page_text=tk.StringVar(value='Page 1 / 1')
        self.collection_prev,self.collection_next=self.nav(coll_frame,self.collection_page_text,self.change_collection_page)
        ttk.Label(comp_frame,text='Exact company entries and Israel evidence',style='Count.TLabel').pack(anchor='w')
        self.companies=self.table(comp_frame,COMPANY_FIELDS,COMPANY_COLUMNS,(210,210,155,210,170,145),self.sort_companies_by)
        self.company_page_text=tk.StringVar(value='Page 1 / 1')
        self.company_prev,self.company_next=self.nav(comp_frame,self.company_page_text,self.change_company_page)

        self.init_career_tab(self.career_tab)
        if path.resolve()==DEFAULT_DB.resolve() and path.is_file() and __import__("os").environ.get("JOBAGGREGATOR_LIVE")=="1":
            from ai_rank import RankTab
            ai_tab=ttk.Frame(tabs,padding=8);tabs.add(ai_tab,text='AI ranked jobs')
            ready_tab=ttk.Frame(tabs,padding=8);tabs.add(ready_tab,text='Ready to Apply')
            self.ai_rank=RankTab(self,ai_tab,path,ready_tab)
            self.rank_tabs=(str(ai_tab),str(ready_tab))
            self.priority_tab=ttk.Frame(tabs,padding=8);tabs.add(self.priority_tab,text='Priority watchers')
            self.init_priority(self.priority_tab)
            self.alert_tab=ttk.Frame(tabs,padding=8);tabs.add(self.alert_tab,text='LinkedIn alert leads')
            self.init_alerts(self.alert_tab)

            def rank_new():
                self.ai_rank.start()
                tabs.select(ai_tab)
            ttk.Button(header,text='Rank unreviewed jobs',command=rank_new).pack(side='right',padx=4)
            tabs.bind('<<NotebookTabChanged>>',lambda _:self.ai_rank.refresh() if tabs.select() in (str(ai_tab),str(ready_tab)) else None,add='+')
        self.error_text=tk.StringVar()
        ttk.Label(shell,textvariable=self.error_text,foreground='#89521a').pack(anchor='w',pady=(7,0))
        root.protocol('WM_DELETE_WINDOW',self.close)
        self.refresh();self.tabs.select(self.career_tab);self.refresh_career(force=True);self.tick()
        if hasattr(self,'priority_schedule'):self.poll_priority()
    def init_alerts(self,parent):
        import linkedin_gmail
        self.alert_schedule=linkedin_gmail.GmailSchedule(self.path)
        state=linkedin_gmail.schedule_state(self.path)
        self.alert_enabled=tk.BooleanVar(value=bool(state['enabled']))
        ttk.Checkbutton(parent,text='Local Gmail auto-poll (30 min, after OAuth)',variable=self.alert_enabled,
                        command=self.toggle_alert_poll).pack(anchor='w',pady=(0,4))
        self.alert_note=tk.StringVar(value='Waiting for actual authenticated email. Alerts are unverified and not eligible for ranking/application.')
        ttk.Label(parent,textvariable=self.alert_note,wraplength=1060).pack(anchor='w',pady=(0,8))
        self.alert_tree=self.table(parent,('company','title','location','source','state','id'),
            ('Company','Title','Location (if evidenced)','Intake','Status','LinkedIn job ID'),
            (170,310,220,140,180,150),lambda _:None)
        self.alert_rows={}
        self.alert_tree.bind('<Double-1>',self.open_alert)
        self.alert_tree.bind('<Return>',self.open_alert)
        ttk.Button(parent,text='Open selected job in Edge',command=self.open_alert).pack(anchor='e',pady=(5,0))
        self.refresh_alerts()

    def open_alert(self,event=None):
        if event is not None and getattr(event,'num',None)==1:
            if self.alert_tree.identify_region(event.x,event.y)!='cell':return
            iid=self.alert_tree.identify_row(event.y)
        else:
            selected=self.alert_tree.selection()
            iid=selected[0] if selected else ''
        row=self.alert_rows.get(iid)
        if not row:return
        try:open_alert_in_edge(row.get('url'),iid)
        except (ValueError,OSError,webbrowser.Error):
            messagebox.showwarning('Job link','Could not open the exact LinkedIn job link in Edge.')

    def toggle_alert_poll(self):
        try:self.alert_schedule.configure(self.alert_enabled.get())
        except (sqlite3.Error,OSError,ValueError):
            self.alert_enabled.set(False)
            self.alert_note.set('Local Gmail OAuth setup is required. See README instructions.')

    def refresh_alerts(self):
        import linkedin_alerts,linkedin_gmail
        try:
            poll_state=linkedin_gmail.schedule_state(self.path)
            self.alert_enabled.set(bool(poll_state['enabled']))
            rows=linkedin_alerts.read_leads(self.path)
            updated={r['job_id']:r for r in rows}
            if updated!=self.alert_rows:
                selected=self.alert_tree.selection()
                first=self.alert_tree.yview()[0] if self.alert_tree.get_children() else 0
                self.alert_tree.delete(*self.alert_tree.get_children())
                for r in rows:
                    source=' + '.join(x for x,yes in [('Local Gmail',r['local_gmail']),('Dot Gmail',r['dot_gmail'])] if yes)
                    self.alert_tree.insert('','end',iid=r['job_id'],values=(linkedin_alerts.COMPANIES.get(r['company'],r['company']),r['title'],r['location'] or 'Unknown',source,r['state'],r['job_id']))
                self.alert_rows=updated
                if selected and selected[0] in updated:self.alert_tree.selection_set(selected[0])
                self.alert_tree.yview_moveto(first)
            self.alert_note.set(f'{len(rows)} displayed unverified alert leads. Local Gmail: {poll_state["status"]}. No direct LinkedIn fetch, vacancy verification, or auto apply.')
        except (sqlite3.Error,OSError,ValueError):
            self.alert_note.set('Alert staging temporarily unavailable; retrying.')

    def init_priority(self,parent):
        self.priority_schedule=priority_watch.Schedule(self.path)
        ttk.Label(parent,text='Official employer watchers | independent 30-minute schedule | recent windows, not complete inventories.',
                  wraplength=1060).pack(anchor='w',pady=(0,8))
        controls=ttk.Frame(parent);controls.pack(fill='x',pady=(0,8))
        self.priority_button=ttk.Button(controls,text='Pause / resume selected',command=self.toggle_priority)
        self.priority_button.pack(side='left')
        self.priority_note=tk.StringVar(value='First check is due now.')
        ttk.Label(parent,textvariable=self.priority_note,wraplength=1060).pack(anchor='w',pady=(0,8))
        fields=('company','status','last','next','recent','israel','new','collected','pending','held','source','reason')
        labels=('Company','Status','Last check','Next check','Source listings','Israel links','New','Collected','Pending','Held','Source','Details')
        self.priority_tree=self.table(parent,fields,labels,(160,300,145,145,105,100,80,90,85,80,370,370),lambda _:None)
    def toggle_priority(self):
        try:
            rows=priority_watch.state(self.path)
            if not rows or self.priority_schedule.busy:return
            selected=self.priority_tree.selection()
            row=next((r for r in rows if selected and r["company"]==selected[0]),None)
            if not row:return
            if row["company"] not in ("nvidia",*priority_feed.APPROVED):
                self.priority_note.set("This watcher has not passed activation review.");return
            if row['status'].startswith('Paused -'):
                self.priority_note.set('Access or uncertain request hold requires review before resuming.')
                return
            priority_watch.configure(self.path,not row['enabled'],time.time(),row['company'])
        except (sqlite3.Error,OSError,ValueError) as e:self.priority_note.set(str(e))
    def poll_priority(self):
        try:
            if hasattr(self,'alert_schedule'):self.alert_schedule.start()
            if hasattr(self,'alert_tree') and self.tabs.select()==str(self.alert_tab):self.refresh_alerts()
            rows=priority_watch.state(self.path)
            self.priority_schedule.start()
            busy=self.priority_schedule.busy
            selected=self.priority_tree.selection()
            first=self.priority_tree.yview()[0] if self.priority_tree.get_children() else 0
            self.priority_tree.delete(*self.priority_tree.get_children())
            for r in rows:
                self.priority_tree.insert('', 'end',iid=r['company'],values=(r['label'],r['status'],
                    stamp(r['last']) if r['last'] else 'Never',stamp(r['due']) if r['due'] else 'Off',
                    r['sitemap_total'],r['israel_links'],r['added'],r['collected'],r['pending'],r['held'],r['source_url'],r['error']))
            if not rows:self.priority_tree.insert('','end',values=('NVIDIA','Initializing','Never','Due now',0,0,0,0,0,0,priority_watch.nv.SITEMAP))
            if selected and self.priority_tree.exists(selected[0]):self.priority_tree.selection_set(selected[0])
            self.priority_tree.yview_moveto(first)
            chosen=next((r for r in rows if selected and r["company"]==selected[0]),None)
            self.priority_button.configure(state='disabled' if busy or not chosen or chosen['company'] not in ("nvidia",*priority_feed.APPROVED) or chosen['status'].startswith('Paused -') else 'normal')
            message=chosen['error'] if chosen else '' 
            self.priority_note.set(message or self.priority_schedule.error or 'New verified details enter All jobs and the existing ranking filters. Missing sitemap entries never close jobs.')
            current=sum(r['collected'] for r in rows)
            if current!=getattr(self,'priority_last_count',None):
                self.priority_last_count=current
                if hasattr(self,'ai_rank') and self.tabs.select() in self.rank_tabs:self.ai_rank.refresh()
        except (sqlite3.Error,OSError,ValueError) as e:self.priority_note.set('Watcher state unavailable: '+str(e))
        self.priority_timer=self.root.after(2000,self.poll_priority)

    def init_fetch(self,parent):
        self.schedule=incremental.Schedule(self.path)
        current=incremental.state(self.path) or {}
        self.fetch_enabled=tk.BooleanVar(value=bool(current.get('enabled')))
        self.fetch_minutes=tk.StringVar(value=str(current.get('minutes',30)))
        self.fetch_status=tk.StringVar()
        controls=ttk.Frame(parent)
        controls.pack(fill='x',pady=(8,0))
        ttk.Checkbutton(controls,text='Auto fetch',variable=self.fetch_enabled,
                        command=self.configure_fetch).pack(side='left')
        ttk.Label(controls,text='Every').pack(side='left',padx=(10,4))
        entry=ttk.Entry(controls,textvariable=self.fetch_minutes,width=6)
        entry.pack(side='left')
        entry.bind('<Return>',self.configure_fetch)
        ttk.Label(controls,text='minutes').pack(side='left',padx=4)
        ttk.Button(controls,text='Set timer',command=self.configure_fetch).pack(side='left',padx=6)
        self.fetch_button=ttk.Button(controls,text='Fetch now',command=lambda:self.schedule.start(True))
        self.fetch_button.pack(side='left',padx=6)
        ttk.Label(parent,textvariable=self.fetch_status,wraplength=840).pack(anchor='w',pady=(4,0))
        self.poll_fetch()

    def configure_fetch(self,*_):
        try:
            value=self.fetch_minutes.get().strip()
            if not value.isascii() or not value.isdecimal() or len(value)>4:
                raise ValueError('Enter whole minutes from 1 to 1440')
            incremental.configure(self.path,self.fetch_enabled.get(),int(value),time.time())
        except (ValueError,sqlite3.Error,OSError) as exc:
            current=incremental.state(self.path) or {}
            self.fetch_enabled.set(bool(current.get('enabled')))
            self.fetch_minutes.set(str(current.get('minutes',30)))
            messagebox.showwarning('Auto fetch',str(exc))

    def poll_fetch(self):
        try:
            self.schedule.start()
            current=incremental.state(self.path) or {}
            busy=self.schedule.busy
            self.fetch_button.configure(state='disabled' if busy else 'normal')
            status='Fetching' if busy else self.schedule.error or current.get('status','Idle')
            last=current.get('last')
            if not busy and last!=getattr(self,'rank_fetch_last',None):
                self.rank_fetch_last=last
                if hasattr(self,'ai_rank') and self.tabs.select() in self.rank_tabs:self.ai_rank.refresh()
            due=current.get('due')
            last_text=datetime.fromtimestamp(last).strftime('%d %b %H:%M:%S') if last else 'Never'
            next_text=datetime.fromtimestamp(due).strftime('%d %b %H:%M:%S') if due else 'Off'
            self.fetch_status.set(f"{status}  |  Last fetch {last_text}  |  New jobs {current.get('added',0)}  |  Next {next_text}\n"
                                  f"Status checks this cycle: {current.get('checked',0)} checked  |  {current.get('closed',0)} closed  |  {current.get('unverified',0)} unverified")
        except (sqlite3.Error,OSError,ValueError) as exc:
            self.fetch_status.set('Fetch status unavailable – '+str(exc))
        self.fetch_timer=self.root.after(1000,self.poll_fetch)

    def init_career_tab(self,parent):
        ttk.Label(parent,text='Israel-located jobs only | Read-only shortlist; raw inventory is untouched.',style='Count.TLabel').pack(anchor='w')
        bar=ttk.Frame(parent);bar.pack(fill='x',pady=(8,2))
        self.career_mode=tk.StringVar(value='Balanced CV')
        self.career_choice=ttk.Combobox(bar,textvariable=self.career_mode,
            values=('Balanced CV','Stretch','Baseline','All Israel jobs'),state='readonly',width=18)
        self.career_choice.pack(side='left',padx=(0,12))
        self.career_choice.bind('<<ComboboxSelected>>',self.career_mode_changed)
        self.career_options=ttk.Frame(bar)
        self.career_note=ttk.Label(bar,text='Balanced excludes 2-year minimums. Stretch shows them. Check saved evidence below.')
        self.career_note.pack(side='left')
        self.career_title=tk.BooleanVar(value=True);self.career_experience=tk.BooleanVar(value=True)
        ttk.Checkbutton(self.career_options,text='Engineer / Developer / Programmer titles',variable=self.career_title,command=self.career_toggle).pack(side='left',padx=(0,20))
        ttk.Checkbutton(self.career_options,text='Exclude mandatory minimums above 2 years',variable=self.career_experience,command=self.career_toggle).pack(side='left')
        searchbar=ttk.Frame(parent);searchbar.pack(fill='x',pady=(6,4))
        ttk.Label(searchbar,text='Search shortlist:').pack(side='left')
        self.career_search=tk.StringVar()
        entry=ttk.Entry(searchbar,textvariable=self.career_search);entry.pack(side='left',fill='x',expand=True,padx=8)
        entry.bind('<Return>',lambda _:self.career_toggle())
        ttk.Button(searchbar,text='Search',command=self.career_toggle).pack(side='left')
        ttk.Button(searchbar,text='Clear',command=self.career_clear).pack(side='left',padx=(5,0))
        self.career_counts_text=tk.StringVar(value='Loading shortlist...')
        ttk.Label(parent,textvariable=self.career_counts_text,wraplength=1100).pack(anchor='w',pady=(4,8))
        self.career_tree=self.table(parent,CAREER_FIELDS,CAREER_COLUMNS,(130,155,310,140,125,245,395,160,125,450),self.sort_career)
        self.career_tree.bind('<Double-1>',self.open_career);self.career_tree.bind('<Return>',self.open_career)
        self.career_tree.bind('<<TreeviewSelect>>',self.career_selection_changed)
        self.career_page_text=tk.StringVar(value='Page 1 / 1')
        bottom=ttk.Frame(parent);bottom.pack(fill='x',pady=(7,0))
        ttk.Button(bottom,text='Open selected job',command=self.open_career).pack(side='right')
        self.career_next=ttk.Button(bottom,text='Next >',command=lambda:self.change_career_page(1));self.career_next.pack(side='right',padx=4)
        ttk.Label(bottom,textvariable=self.career_page_text).pack(side='right',padx=6)
        self.career_prev=ttk.Button(bottom,text='< Prev',command=lambda:self.change_career_page(-1));self.career_prev.pack(side='right',padx=4)
        self.career_match_text=tk.StringVar()
        ttk.Label(bottom,textvariable=self.career_match_text).pack(side='left')
        self.career_selection=tk.StringVar(value='Select a job to view its experience evidence.')
        ttk.Label(parent,textvariable=self.career_selection,wraplength=1100).pack(anchor='w',pady=(6,0))
        self.tabs.bind('<<NotebookTabChanged>>',lambda _:self.refresh_career(force=False))
    def career_mode_changed(self,_event=None):
        self.career_options.pack_forget()
        self.career_note.pack_forget()
        if self.career_mode.get()=='Baseline':
            self.career_options.pack(side='left')
        elif self.career_mode.get() in ('Balanced CV','Stretch'):
            self.career_note.pack(side='left')
        self.career_toggle()
    def career_clear(self):
        self.career_search.set('');self.career_toggle()
    def career_toggle(self):
        self.career_page=1;self.refresh_career(force=True)
    def sort_career(self,field):
        self.career_sort=(field,not self.career_sort[1] if self.career_sort[0]==field else field=='last_seen')
        self.career_page=1;self.refresh_career(force=True)
    def change_career_page(self,delta):
        self.career_page=max(1,self.career_page+delta);self.refresh_career(force=True)
    def refresh_career(self,force=False):
        if self.tabs.select()!=str(self.career_tab):return
        sig=db_signature(self.path)
        if not force and sig==self.career_sig:return
        try:
            mode=self.career_mode.get()
            filters=None
            if mode=='Baseline':
                filters=(self.career_title.get(),self.career_experience.get())
            elif mode=='All Israel jobs':
                filters=(False,False)
            snap=load_snapshot(self.path,geo=GEO_ISRAEL,balanced=mode=='Balanced CV',stretch=mode=='Stretch',
                career_filters=filters,
                filters={'text':self.career_search.get()},sort=self.career_sort,page=self.career_page)
        except (sqlite3.Error,OSError,ValueError) as e:
            self.career_counts_text.set('Shortlist unavailable; last displayed results preserved. '+type(e).__name__);return
        self.career_snapshot=snap;self.career_page=snap.page;self.career_sig=sig
        c=snap.career_counts or {}
        if mode in ('Balanced CV','Stretch'):
            self.career_counts_text.set(
                f"{mode}: {snap.filtered_unique:,} of {c.get('base',0):,} Israel jobs | "
                f"Entry hints: {c.get('entry_hints',0):,} | Mid-level hints: {c.get('mid_hints',0):,} | "
                f"Check coding: {c.get('coding_review',0):,}\n"
                f"Unknown / ambiguous experience: {c.get('matching_unknown',0):,} | "
                "Seniority and coding labels are title hints.")
        else:
            self.career_counts_text.set(f"Israel inventory: {c.get('base',0):,} | Title only: {c.get('title_only',0):,} | Experience only: {c.get('experience_only',0):,} | Both: {c.get('both',0):,}\n"
                f"Selected results: {snap.filtered_unique:,} | Unknown / ambiguous experience: {c.get('matching_unknown',0):,} | Low minimum or range: {c.get('matching_known_0_2',0):,} | Entry-level title (may overlap unknown): {c.get('matching_entry_title',0):,}")
        old=self.career_selected();selected=(old['source_key'],old['listing_id']) if old else None
        self.career_tree.delete(*self.career_tree.get_children());self.career_rows.clear()
        for i,r in enumerate(snap.rows):
            iid=str(i);self.career_rows[iid]=r
            values=(stamp(r['last_seen']),r['employer'],r['title'],display_location(r),r['title_status'],
                r['experience_status'],r['experience_reason'],r['source_label'],display_status(r),r['url'])
            self.career_tree.insert('',tk.END,iid=iid,values=values,tags=('historical',) if r['status']=='not_listed' else ())
            if selected==(r['source_key'],r['listing_id']):self.career_tree.selection_set(iid)
        self.career_match_text.set(f'{len(snap.rows):,} rows on page / {snap.filtered_listings:,} matching listings ({snap.filtered_unique:,} unique jobs)')
        self.career_page_text.set(f'Page {snap.page:,} / {snap.pages:,}')
        self.career_prev.configure(state='normal' if snap.page>1 else 'disabled');self.career_next.configure(state='normal' if snap.page<snap.pages else 'disabled')
        columns=CAREER_COLUMNS
        if mode in ('Balanced CV','Stretch'):
            columns=CAREER_COLUMNS[:4]+('CV match',)+CAREER_COLUMNS[5:]
        self.heading_marks(self.career_tree,CAREER_FIELDS,columns,self.career_sort)
        self.career_selection_changed()
    def career_selected(self):
        selected=self.career_tree.selection()
        return self.career_rows.get(selected[0]) if selected else None
    def career_selection_changed(self,*_):
        row=self.career_selected()
        self.career_selection.set(f"{row['experience_reason']} | Source: {row['source_label']} | First discovered: {stamp(row['first_seen'])}" if row else 'Select a job to view its experience evidence.')
    def open_career(self,*_):
        row=self.career_selected()
        if row is None:return
        if not safe_job_url(row.get('url')):
            messagebox.showwarning('Job link','The stored link is not a valid public HTTP(S) URL.');return
        webbrowser.open_new_tab(row['url'])
    def nav(self,parent,text,on_page):
        frame=ttk.Frame(parent);frame.pack(fill='x',pady=(4,0))
        next_button=ttk.Button(frame,text='Next >',command=lambda:on_page(1));next_button.pack(side='right')
        ttk.Label(frame,textvariable=text).pack(side='right',padx=6)
        prev_button=ttk.Button(frame,text='< Prev',command=lambda:on_page(-1));prev_button.pack(side='right')
        return prev_button,next_button
    def table(self,parent,fields,labels,widths,on_sort):
        frame=ttk.Frame(parent);frame.pack(fill='both',expand=True)
        tree=ttk.Treeview(frame,columns=fields,show='headings',selectmode='browse')
        sy=ttk.Scrollbar(frame,orient='vertical',command=tree.yview);sx=ttk.Scrollbar(frame,orient='horizontal',command=tree.xview)
        tree.configure(yscrollcommand=sy.set,xscrollcommand=sx.set)
        tree.grid(row=0,column=0,sticky='nsew');sy.grid(row=0,column=1,sticky='ns');sx.grid(row=1,column=0,sticky='ew')
        frame.columnconfigure(0,weight=1);frame.rowconfigure(0,weight=1)
        for field,label,width in zip(fields,labels,widths):
            tree.heading(field,text=label,command=lambda f=field:on_sort(f))
            tree.column(field,width=width,minwidth=90,stretch=field=='title')
        tree.tag_configure('historical',foreground='#89939e')
        tree.tag_configure('partial',foreground='#ad6318')
        tree.tag_configure('complete',foreground='#247348')
        return tree
    def clear(self):
        self.search.set('')
        for v in (self.employer,self.location,self.source,self.status):v.set(ALL)
    def schedule_filter(self,*_):
        if self.filter_timer is not None:self.root.after_cancel(self.filter_timer)
        self.filter_timer=self.root.after(350,self.apply_filters)
    def sort_by(self,field):
        self.sort=(field,not self.sort[1] if self.sort[0]==field else field=='last_seen')
        self.page=1;self.refresh(force=True)
    def sort_runs_by(self,field):
        self.run_sort=(field,not self.run_sort[1] if self.run_sort[0]==field else field=='captured_at')
        self.source_page=1;self.refresh(force=True)
    def heading_marks(self,tree,fields,labels,sorting):
        for k,label in zip(fields,labels):
            tree.heading(k,text=label+(' ▼' if sorting==(k,True) else ' ▲' if sorting==(k,False) else ''))
    def apply_filters(self):
        self.filter_timer=None;self.page=1;self.refresh(force=True)
    def change_page(self,delta):
        self.page=max(1,self.page+delta);self.refresh(force=True)
    def change_source_page(self,delta):
        self.source_page=max(1,self.source_page+delta);self.refresh(force=True)
    def sort_companies_by(self,field):
        self.company_sort=(field,not self.company_sort[1] if self.company_sort[0]==field else field in ('advertised_jobs','updated_at'))
        self.company_page=1;self.refresh(force=True)
    def sort_collections_by(self,field):
        self.collection_sort=(field,not self.collection_sort[1] if self.collection_sort[0]==field else field in ('updated_at','received','advertised_total'))
        self.collection_page=1;self.refresh(force=True)
    def change_company_page(self,delta):
        self.company_page=max(1,self.company_page+delta);self.refresh(force=True)
    def change_collection_page(self,delta):
        self.collection_page=max(1,self.collection_page+delta);self.refresh(force=True)
    def refresh(self,force=True):
        sig=db_signature(self.path)
        if not force and sig==self.signature:
            self.refresh_career(force=False);return
        filters=dict(text=self.search.get(),employer=self.employer.get(),location=self.location.get(),
                     source=self.source.get(),status=self.status.get())
        try:
            snap=load_snapshot(self.path,filters=filters,sort=self.sort,page=self.page,
                source_sort=self.run_sort,source_page=self.source_page,scope=SCOPE_ALL,geo=self.geo.get(),
                company_sort=self.company_sort,company_page=self.company_page,
                collection_sort=self.collection_sort,collection_page=self.collection_page)
        except (sqlite3.Error,OSError,ValueError) as e:
            self.error_text.set('Database temporarily unavailable; last displayed snapshot retained. '+type(e).__name__)
            return
        self.signature=sig
        self.snapshot=snap;self.page=snap.page;self.source_page=snap.source_page
        self.company_page=snap.company_page;self.collection_page=snap.collection_page
        c=snap.counts or {}
        g=snap.geo_counts or {}
        number=lambda key:g.get(key,{}).get('unique_jobs',0)
        self.count_text.set(f"{number('israel'):,} Israel-located jobs | {number('closed'):,} closed | {number('remote'):,} remote eligible in Israel | "
                            f"{number('uncertain'):,} uncertain | {number('archive'):,} archived worldwide | {c.get('unique_jobs',0):,} all unique")
        if snap.israel_partitions:
            parts=[]
            for r in snap.israel_partitions:
                expected=f"{r['advertised_total']:,}" if r['advertised_total'] is not None else 'unknown'
                parts.append(f"{r['partition_label']}: {r['received']:,}/{expected} ({r['status']})")
            self.scan_text.set(f"Exact Israel source partitions: {len(snap.israel_partitions)}/4 started | "+" | ".join(parts)+" | Provider item counts, not unique jobs.")
        elif snap.israel_collection:
            r=snap.israel_collection;expected=r['advertised_total'] if r['advertised_total'] is not None else 'unknown'
            self.scan_text.set(f"Exact Israel collection: {r['status'].upper()} | provider items {r['received']:,}/{expected} | next offset {r['next_offset'] if r['next_offset'] is not None else '-'} | {stamp(r['updated_at'])} | {r['reason'] or 'No reported issue'}")
        elif snap.geo_applied in (GEO_ISRAEL,GEO_REMOTE,GEO_UNKNOWN):
            self.scan_text.set('Exact Israel collection has no recorded result yet. Previous worldwide collection is retained separately.')
        elif snap.last_run:
            r=snap.last_run;expected=r['advertised_total'] if r['advertised_total'] is not None else 'unknown'
            self.scan_text.set(('DEMO DATA - ' if self.demo else '')+f"Latest source scan: {r['label']} | {r['status'].upper()} | observed {r['observed']}, expected {expected} | {stamp(r['captured_at'])}")
        else:self.scan_text.set('No completed collection records yet.')
        self.error_text.set('No database yet. Run the aggregator to collect/import data.' if snap.missing else 'Filters accept text; suggestions show up to 50 values from the current page.')
        options={'Employer':{r['employer'] for r in snap.rows},
                 'Location':{display_location(r) for r in snap.rows},
                 'Source':{r['source_label'] for r in snap.rows},
                 'Status':{'Closed'} if snap.geo_applied==GEO_CLOSED else {'Listed','Not listed (historical)'}}
        for k,values in options.items():
            self.combo[k].configure(values=(ALL,*sorted(values,key=str.casefold)[:50]))
        labels={GEO_ISRAEL:'Exact IL posting location only, all roles and employers.',
                GEO_CLOSED:'Confirmed closed by Freehire. Reopened jobs return to the active list.',
                GEO_REMOTE:'Explicitly Israel-eligible remote postings; separate from physical locations.',
                GEO_UNKNOWN:'New location evidence held or contradictory.',
                GEO_ARCHIVE:'Previously collected worldwide data retained; not Israel-located proof.',
                GEO_ALL:'Saved postings including the worldwide archive. Confirmed closures are in Closed / history.'}
        self.scope_text.set(labels[snap.geo_applied])
        if not snap.geo_available and snap.geo_applied==GEO_ISRAEL:self.scope_text.set('Waiting for exact Israel posting collection. Prior worldwide data remains in the archive.')
        self.render_jobs();self.render_sources();self.render_catalogue();self.refresh_career(force=force)
    def render_jobs(self):
        if self.filter_timer is not None:
            try:self.root.after_cancel(self.filter_timer)
            except tk.TclError:pass
            self.filter_timer=None
        if self.snapshot is None:return
        old=self.selected_row(); selected=(old['source_key'],old['listing_id']) if old else None
        rows=self.snapshot.rows
        self.tree.delete(*self.tree.get_children());self.row_by_iid.clear()
        for i,r in enumerate(rows):
            iid=str(i);self.row_by_iid[iid]=r
            values=(stamp(r['last_seen']),r['employer'],r['title'],display_location(r),r['geo_status'],r['source_label'],r['scope_status'],display_status(r),r['url'])
            self.tree.insert('',tk.END,iid=iid,values=values,tags=('historical',) if r['status'] in ('not_listed','closed') else ())
            if selected==(r['source_key'],r['listing_id']):self.tree.selection_set(iid)
        count=self.snapshot.filtered_unique
        self.filtered_text.set(f'{len(rows):,} rows on page / {self.snapshot.filtered_listings:,} matching listings ({count:,} unique jobs)')
        self.page_text.set(f'Page {self.snapshot.page:,} / {self.snapshot.pages:,}')
        self.prev_button.configure(state='normal' if self.snapshot.page>1 else 'disabled')
        self.next_button.configure(state='normal' if self.snapshot.page<self.snapshot.pages else 'disabled')
        self.heading_marks(self.tree,JOB_FIELDS,JOB_COLUMNS,self.sort)
        self.selection_changed()
    def render_sources(self):
        if self.snapshot is None:return
        self.runs.delete(*self.runs.get_children())
        for i,r in enumerate(self.snapshot.sources):
            values=(stamp(r['captured_at']),r['label'],r['kind'],r['status'],
                    r['observed'] if r['observed'] is not None else '—',
                    r['advertised_total'] if r['advertised_total'] is not None else 'Unknown',
                    r['error'] or '—')
            self.runs.insert('',tk.END,iid=str(i),values=values,tags=(r['status'],))
        self.heading_marks(self.runs,RUN_FIELDS,RUN_COLUMNS,self.run_sort)
        self.source_page_text.set(f'Page {self.snapshot.source_page:,} / {self.snapshot.source_pages:,}')
        self.source_prev.configure(state='normal' if self.snapshot.source_page>1 else 'disabled')
        self.source_next.configure(state='normal' if self.snapshot.source_page<self.snapshot.source_pages else 'disabled')
    def render_catalogue(self):
        snap=self.snapshot
        if snap is None:return
        summary=snap.catalogue_summary or {}
        parts=[]
        if 'companies' in summary:
            parts.append(f"{summary['companies']:,} company records; {summary['verified'] or 0:,} verified Israel operations; {summary['hiring'] or 0:,} provider-reported hiring in Israel.")
            parts.append(f"{summary['provider_advertised_jobs']:,} provider-advertised positions (not extracted); {summary['scoped_unique_jobs']:,} prior worldwide/company-scope jobs stored, {summary['scoped_listings']:,} company-scope listings (archive).")
        for d in summary.get('discovery',()):
            label='Hiring IL catalogue' if d['kind']=='hiring_il' else 'Israel HQ catalogue'
            expected=d['advertised_total'] if d['advertised_total'] is not None else 'unknown'
            parts.append(f"{label}: {d['received']:,}/{expected} ({d['status']})")
        if 'bulk' in summary:
            b=summary['bulk'];expected=b['advertised'] if b['advertised'] is not None else 'unknown'
            parts.append(f"Submitted collections: {b['groups']} groups; {b['complete']} complete, {b['partial']} partial, {b['held']} held/other. Actual received items: {b['received']:,}/{expected} (not unique jobs).")
        if 'queue' in summary:
            q=summary['queue']
            statuses=', '.join(f'{v:,} {k}' for k,v in sorted(q.items()))
            parts.append(f"Actual bulk queue: {sum(q.values()):,} groups ({statuses or 'none'}).")
        if 'ungrouped_companies' in summary:parts.append(f"{summary['ungrouped_companies']:,} eligible companies not yet assigned to a bulk group.")
        self.catalogue_text.set(' | '.join(parts) if parts else 'No company catalogue or collection progress recorded yet.')
        self.collections.delete(*self.collections.get_children())
        for i,r in enumerate(snap.collection_rows):
            values=(r['kind'],r['status'],r['received'],r['advertised_total'] if r['advertised_total'] is not None else 'Unknown',
                r['next_offset'] if r['next_offset'] is not None else '-',stamp(r['updated_at']),r['reason'] or '-')
            self.collections.insert('',tk.END,iid=str(i),values=values,tags=(r['status'],))
        self.companies.delete(*self.companies.get_children())
        for i,r in enumerate(snap.company_rows):
            values=(r['name'],r['domain'] or UNKNOWN,r['israel_status'],r['evidence_kind'],r['advertised_jobs'],stamp(r['updated_at']))
            self.companies.insert('',tk.END,iid=str(i),values=values)
        self.heading_marks(self.collections,COLLECTION_FIELDS,COLLECTION_COLUMNS,self.collection_sort)
        self.heading_marks(self.companies,COMPANY_FIELDS,COMPANY_COLUMNS,self.company_sort)
        for page,pages,text,prev,nxt in ((snap.collection_page,snap.collection_pages,self.collection_page_text,self.collection_prev,self.collection_next),
                                       (snap.company_page,snap.company_pages,self.company_page_text,self.company_prev,self.company_next)):
            text.set(f'Page {page:,} / {pages:,}');prev.configure(state='normal' if page>1 else 'disabled');nxt.configure(state='normal' if page<pages else 'disabled')
    def selected_row(self):
        selected=self.tree.selection()
        return self.row_by_iid.get(selected[0]) if selected else None
    def selection_changed(self,*_):
        row=self.selected_row()
        self.selection.set(f"Source: {row['source_label']} ({row['source_key']})  |  Listing ID: {row['listing_id']}  |  First discovered: {stamp(row['first_seen'])}" if row else 'Select a job to see its source and first discovery date.')
    def open_job(self,*_):
        row=self.selected_row()
        if row is None:return
        if not safe_job_url(row.get('url')):
            messagebox.showwarning('Job link','The stored link is not a valid public HTTP(S) URL.');return
        webbrowser.open_new_tab(row['url'])
    def tick(self):
        if self.auto.get() and self.filter_timer is None:self.refresh(force=False)
        self.refresh_timer=self.root.after(10000,self.tick)
    def close(self):
        if hasattr(self,'ai_rank'):self.ai_rank.stop.set()
        for handle in (self.refresh_timer,self.filter_timer,self.fetch_timer,self.priority_timer):
            if handle is not None:
                try:self.root.after_cancel(handle)
                except tk.TclError:pass
        self.root.destroy()

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,default=DEFAULT_DB)
    parser.add_argument('--ready-to-apply',action='store_true',help='Open the application shortlist on startup')
    parser.add_argument('--priority-watchers',action='store_true',help='Open priority watcher view')
    args=parser.parse_args(argv)
    root=tk.Tk();app=Dashboard(root,args.db)
    if args.ready_to_apply and hasattr(app,'rank_tabs'):
        app.tabs.select(app.rank_tabs[1]);app.ai_rank.refresh()
    if args.priority_watchers and hasattr(app,'priority_tab'):app.tabs.select(app.priority_tab)
    root.mainloop()
if __name__=='__main__':main()



