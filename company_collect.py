"""One approved, resumable exact company catalogue or grouped jobs page."""
from __future__ import annotations
import argparse,json,time
from aggregator import Store,DEFAULT_DB
from live_collect import LivePermit
from sources_live import FREEHIRE_SOURCE
from company_catalogue import Catalogue,parse_discovery,parse_jobs

def collect_page(store,kind,slugs=(),*,clock=time.time,opener_factory=None):
    cat=Catalogue(store)
    key,offset,url=cat.plan(kind,slugs)
    permit=LivePermit(store.db,FREEHIRE_SOURCE["key"],url,clock=clock,opener_factory=opener_factory,company_bulk=True)
    if not permit.reserve(url):return {"collection_key":key,"status":"held","reason":"shared local pacing, previous attempt, or uncertain reservation","attempt_id":None}
    try:
        response=permit.transport(url)
    except Exception:
        return {"collection_key":key,"status":"held","reason":"transport uncertain; no replay","attempt_id":permit.attempt}
    if response.status!=200:
        return {"collection_key":key,"status":"held","reason":"HTTP "+str(response.status)+"; no replay","attempt_id":permit.attempt}
    # The real exact request was durably recorded terminal before parsing.
    receipt=store.db.execute("SELECT endpoint,state,http_status FROM live_attempts WHERE id=?",(permit.attempt,)).fetchone()
    if not receipt or tuple(receipt)!=(url,"received",200):
        raise RuntimeError("exact terminal receipt missing")
    p=parse_jobs(response.body,slugs,offset,stable_order="&sort=created_at&order=asc" in url) if kind=="jobs" else parse_discovery(response.body,kind,offset)
    result=cat.accept(kind,p,permit.attempt,slugs=slugs,now=clock())
    result["attempt_id"]=permit.attempt;result["endpoint"]=url
    result["page_observed"]=len(p.items)
    result["page_diagnostic"]=p.diagnostic
    return result

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind",choices=("hiring_il","hq_il","jobs"))
    p.add_argument("--slug",action="append",default=[])
    p.add_argument("--next-group",action="store_true")
    p.add_argument("--approved-one-get",action="store_true",required=True)
    a=p.parse_args(argv)
    s=Store(DEFAULT_DB)
    try:
        if a.next_group and (a.kind!="jobs" or a.slug):p.error("--next-group requires jobs and no explicit slugs")
        slugs=Catalogue(s).eligible() if a.next_group else tuple(a.slug)
        if a.kind=="jobs" and not slugs:p.error("no verified company group")
        if a.kind!="jobs" and a.slug:p.error("discovery scope does not accept slugs")
        result=collect_page(s,a.kind,slugs)
        print(json.dumps(result,indent=2));return 0 if result.get("attempt_id") else 2
    finally:s.close()
if __name__=="__main__":raise SystemExit(main())


