"""Explicit, bounded, local-only live bulk collection. No automatic retries."""
from __future__ import annotations
from pathlib import Path
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError,URLError
import argparse,hashlib,sqlite3,time,uuid,json
from aggregator import Store
from sources_live import (Response,MAX_BYTES,FreeHireAdapter,RemotiveAdapter,freehire_url,
                          REMOTIVE_URL,FREEHIRE_SOURCE,REMOTIVE_SOURCE)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

class LivePermit:
    def __init__(self,db,source,endpoint,*,clock=time.time,opener_factory=None,company_bulk=False):
        self.db=db;self.source=source;self.endpoint=endpoint;self.clock=clock
        self.opener_factory=opener_factory or (lambda:build_opener(NoRedirect()))
        self.attempt=None;self.called=False
        self.company_bulk=company_bulk is True and source==FREEHIRE_SOURCE["key"]
        db.execute("""CREATE TABLE IF NOT EXISTS live_attempts(
            id TEXT PRIMARY KEY, source_key TEXT NOT NULL, endpoint TEXT NOT NULL,
            reserved_at REAL NOT NULL, terminal_at REAL, state TEXT NOT NULL,
            http_status INTEGER, body_sha256 TEXT, body_bytes INTEGER, error TEXT)""")
        db.commit()
    def reserve(self,url,*,resume=False):
        if self.attempt or url!=self.endpoint:return False
        now=self.clock();self.db.execute("BEGIN IMMEDIATE")
        try:
            held=self.db.execute("SELECT count(*) FROM live_attempts WHERE source_key=? AND state IN ('reserved','uncertain')",(self.source,)).fetchone()[0]
            history=[r[0] for r in self.db.execute("SELECT reserved_at FROM live_attempts WHERE source_key=? ORDER BY reserved_at",(self.source,))]
            # Independent local limiter: no automatic retry or catch-up. Remotive
            # documents max 4/day; FreeHire pilot is deliberately one per minute.
            cap=4 if self.source==REMOTIVE_SOURCE["key"] else 60 if self.company_bulk else 1
            window=86400 if self.source==REMOTIVE_SOURCE["key"] else 60
            spacing=1 if self.company_bulk else 60
            replay=self.company_bulk and not resume and self.db.execute("SELECT 1 FROM live_attempts WHERE source_key=? AND endpoint=?",(self.source,url)).fetchone()
            if self.source==FREEHIRE_SOURCE["key"]:
                from descriptions import cooling_down
                if cooling_down(self.db,now):
                    self.db.rollback();return False
            if replay or held or any(t>now for t in history) or sum(t>now-window for t in history)>=cap or (history and now-history[-1]<spacing):
                self.db.rollback();return False
            aid=uuid.uuid4().hex
            self.db.execute("INSERT INTO live_attempts VALUES(?,?,?,?,NULL,'reserved',NULL,NULL,NULL,NULL)",
                            (aid,self.source,url,now));self.db.commit();self.attempt=aid
            return True
        except BaseException:self.db.rollback();raise
    def _finish(self,state,*,status=None,body=None,error=""):
        self.db.execute("""UPDATE live_attempts SET terminal_at=?,state=?,http_status=?,body_sha256=?,body_bytes=?,error=?
                           WHERE id=? AND state='reserved'""",
                        (self.clock(),state,status,hashlib.sha256(body).hexdigest() if body is not None else None,
                         len(body) if body is not None else None,error,self.attempt))
        self.db.commit()
    def transport(self,url,*,status_probe=False):
        if not self.attempt or self.called or url!=self.endpoint:raise ValueError("no fresh exact reservation")
        self.called=True
        try:
            req=Request(url,method="GET",headers={"Accept":"application/json","User-Agent":"JobAggregator/1.0 (personal local inventory)"})
            with self.opener_factory().open(req,timeout=45) as res:
                if res.geturl()!=url:raise ValueError("response route changed")
                status=res.status
                body=res.read(MAX_BYTES+1)
                if len(body)>MAX_BYTES:raise ValueError("response body exceeds limit")
                headers = getattr(res,"headers",None)
                retry_after = headers.get("Retry-After") if headers else None
                self._finish("received",status=status,body=body,
                             error="Retry-After: "+str(retry_after)[:100] if retry_after else "")
                if retry_after:
                    raise RuntimeError("Retry-After received")
                return Response(url,status,body)
        except HTTPError as e:
            retry_after=e.headers.get("Retry-After","") if e.headers else ""
            self._finish("http_error",status=e.code,error="HTTP error; no retry or redirect"+(" | Retry-After: "+str(retry_after)[:100] if retry_after else ""))
            e.close()
            return Response(url,e.code,b"")
        except BaseException as e:
            if not self.db.execute("SELECT terminal_at FROM live_attempts WHERE id=?",(self.attempt,)).fetchone()[0]:
                timeout=isinstance(e,TimeoutError) or (isinstance(e,URLError) and isinstance(e.reason,TimeoutError))
                # A timed-out status GET ends this cycle. The next rotation may check a different slug.
                self._finish("timeout" if status_probe and timeout else "uncertain",error=type(e).__name__)
            raise

def collect_one(store,key,*,clock=time.time,opener_factory=None):
    """One source, one previously reviewed exact route, no pagination or retries."""
    if key=="remotive":
        source=dict(REMOTIVE_SOURCE,verified_provider_snapshot=True)
        endpoint=REMOTIVE_URL; cls=RemotiveAdapter
    elif key=="freehire":
        source=dict(FREEHIRE_SOURCE,verified_provider_snapshot=True)
        endpoint=freehire_url(0); cls=FreeHireAdapter
    else:raise ValueError("unknown live source")
    if key=="freehire" and "countries=" in endpoint:raise ValueError("FreeHire catalog must not be country-filtered")
    permit=LivePermit(store.db,source["key"],endpoint,clock=clock,opener_factory=opener_factory)
    inv=cls(permit.transport,permit.reserve).collect()
    result=store.ingest(source,inv,now=clock())
    result["provider_scope_complete"]=inv.complete
    result["endpoint"]=endpoint
    result["advertised_total"]=inv.advertised_total
    result["attempt_id"]=permit.attempt
    result["employer_current_verified"]=False
    return result

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",choices=("remotive","freehire"))
    p.add_argument("--db",type=Path,default=Path(__file__).resolve().parent/"data"/"jobs.sqlite3")
    p.add_argument("--approved-one-get",action="store_true",required=True)
    a=p.parse_args(argv)
    s=Store(a.db)
    try:
        result=collect_one(s,a.source)
        print(json.dumps(result,indent=2));return 0 if result["attempt_id"] else 2
    finally:s.close()
if __name__=="__main__":raise SystemExit(main())


