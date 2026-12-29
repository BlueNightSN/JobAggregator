"""Disjoint technical source partitions for the Israel-location catalogue."""
from __future__ import annotations
import argparse,json,re,time,hashlib,sqlite3,subprocess,sys
from urllib.parse import urlencode
from aggregator import Store,DEFAULT_DB
from live_collect import LivePermit
from israel_inventory import Scope,IsraelInventory,collect_page,KEY
from bulk_queue import process_lock
from sources_live import FREEHIRE_SOURCE,doc,integer
FACET_URL="https://freehire.me/api/v1/jobs/facets?countries=IL&facets=source,source_type"
FIELDS=("source","source_type")
def parse_facets(body):
    x=doc(body);d=x.get("data");meta=x.get("meta") or {}
    if "error" in x or type(d) is not dict or type(meta) is not dict or meta.get("ignored_params") or meta.get("ignored_values"):raise ValueError("invalid or ignored facet scope")
    total=d.get("total");f=d.get("facets")
    if not integer(total) or type(f) is not dict:raise ValueError("invalid facet envelope")
    out={}
    for field in FIELDS:
        values=f.get(field)
        if type(values) is not dict:raise ValueError("missing facet "+field)
        if any(not isinstance(k,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",k) or not integer(v) for k,v in values.items()):
            raise ValueError("invalid facet value")
        out[field]=dict(values)
    return {"total":total,"facets":out}
def collect_facets(store,*,clock=time.time,opener_factory=None):
    store.db.execute("CREATE TABLE IF NOT EXISTS israel_facet_receipts(receipt_id TEXT PRIMARY KEY,endpoint TEXT NOT NULL,facet_json TEXT NOT NULL,captured_at REAL NOT NULL)")
    store.db.commit()
    permit=LivePermit(store.db,FREEHIRE_SOURCE["key"],FACET_URL,clock=clock,opener_factory=opener_factory,company_bulk=True)
    if not permit.reserve(FACET_URL):raise RuntimeError("facet request not permitted or already attempted")
    r=permit.transport(FACET_URL)
    if r.status!=200:raise RuntimeError("facet HTTP error; no replay")
    result=parse_facets(r.body)
    store.db.execute("INSERT INTO israel_facet_receipts VALUES(?,?,?,?)",(permit.attempt,FACET_URL,json.dumps(result,sort_keys=True),clock()));store.db.commit()
    return {"receipt_id":permit.attempt,**result}
PLAN_SCHEMA="""
CREATE TABLE IF NOT EXISTS israel_partition_plan(scope_key TEXT PRIMARY KEY,source_in TEXT NOT NULL,source_out TEXT NOT NULL,
 estimated_total INTEGER NOT NULL,facet_receipt TEXT NOT NULL,status TEXT NOT NULL,reason TEXT NOT NULL,updated_at REAL NOT NULL);
"""
def make_plan(data):
    """Distinct exact source values plus complement, no filters lost."""
    total=data["total"];sources=data["facets"]["source"]
    selected=[];remaining=total
    for name,count in sorted(sources.items(),key=lambda x:(-x[1],x[0])):
        if remaining<=8000:break
        if count>10000:raise ValueError("single source above cap; additional documented partition needed")
        if count>0:
            selected.append((name,count));remaining-=count
    if not selected or remaining<0 or remaining>10000:raise ValueError("facet counts cannot establish bounded partition plan")
    out=[(Scope(source_in=(name,)),count) for name,count in sorted(selected,key=lambda x:x[1])]
    out.append((Scope(source_out=tuple(name for name,_ in selected)),remaining))
    return out

class Plan:
    def __init__(self,store):
        self.s=store;self.db=store.db;IsraelInventory(store);self.db.executescript(PLAN_SCHEMA)
    def create(self,now=None):
        now=time.time() if now is None else now
        facet=self.db.execute("""SELECT f.receipt_id,f.facet_json FROM israel_facet_receipts f JOIN live_attempts a ON a.id=f.receipt_id
          WHERE f.endpoint=? AND a.endpoint=f.endpoint AND a.source_key='freehire_global' AND a.state='received' AND a.http_status=200
          ORDER BY f.captured_at DESC LIMIT 1""",(FACET_URL,)).fetchone()
        if not facet:raise ValueError("exact facet receipt unavailable")
        data=json.loads(facet["facet_json"]);base=IsraelInventory(self.s).state()
        if not base or base["advertised_total"]!=data["total"]:raise ValueError("base and facet totals differ; review snapshot scope")
        plans=make_plan(data)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT count(*) FROM israel_partition_plan").fetchone()[0]:
                existing={r[0] for r in self.db.execute("SELECT scope_key FROM israel_partition_plan")}
                if existing!={scope.key for scope,_ in plans}:raise ValueError("partition plan changed")
            else:
                for scope,estimate in plans:
                    self.db.execute("INSERT INTO israel_partition_plan VALUES(?,?,?,?,?,?,?,?)",(scope.key,json.dumps(scope.source_in),json.dumps(scope.source_out),estimate,facet["receipt_id"],"queued","",now))
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return self.status()
    def status(self):
        rows=[dict(r) for r in self.db.execute("""SELECT p.*,c.received,c.advertised_total,c.next_offset FROM israel_partition_plan p
            LEFT JOIN israel_collections c ON c.scope_key=p.scope_key ORDER BY estimated_total,scope_key""")]
        total=sum(r["advertised_total"] or 0 for r in rows)
        unique=self.db.execute("SELECT count(DISTINCT i.item_id) FROM israel_page_items i JOIN israel_partition_plan p ON p.scope_key=i.scope_key").fetchone()[0]
        count=self.db.execute("SELECT count(*) FROM israel_page_items i JOIN israel_partition_plan p ON p.scope_key=i.scope_key").fetchone()[0]
        base=IsraelInventory(self.s).state()
        loc={r[0]:r[1] for r in self.db.execute("SELECT location_kind,count(*) FROM israel_listing_scope GROUP BY location_kind")}
        return {"partitions":rows,"partition_rows":count,"partition_unique":unique,"partition_reported_total":total,
          "base_reported_total":base["advertised_total"] if base else None,"classification_counts":loc,
          "employer_current_verified":False,"provider_counts_reconciled":bool(rows and all(r["status"]=="complete" for r in rows) and total==unique==count==(base["advertised_total"] if base else None))}
    def step(self,*,collect=collect_page,clock=time.time):
        if self.db.execute("SELECT 1 FROM israel_partition_plan WHERE status='held_provider'").fetchone():
            return {"status":"held_provider","reason":"provider queue held; review required"}
        row=self.db.execute("SELECT * FROM israel_partition_plan WHERE status IN ('queued','partial','running') ORDER BY CASE WHEN status IN ('partial','running') THEN 0 ELSE 1 END,estimated_total,scope_key LIMIT 1").fetchone()
        if not row:return {"status":"finished",**self.status()}
        scope=Scope(tuple(json.loads(row["source_in"])),tuple(json.loads(row["source_out"])))
        self.db.execute("UPDATE israel_partition_plan SET status='running',updated_at=? WHERE scope_key=?",(clock(),scope.key));self.db.commit()
        old=IsraelInventory(self.s,scope).state()
        if old and old["status"]=="complete":
            result={"status":"complete","scope_key":scope.key,"reconciled":True}
        elif old and old["status"]=="held":
            result=old
        else:
            try:result=collect(self.s,clock=clock,scope=scope)
            except Exception as e:result={"status":"held","reason":type(e).__name__}
        state=result["status"];reason=result.get("reason","")
        if state=="partial" and result.get("advertised_total",0)>10000:
            state="held_depth";reason="actual partition total exceeds public depth"
        if state=="held":
            reason=result.get("reason","held")
            # Only exact received HTTP200 with a known consistency failure is
            # local inventory drift; malformed scope/transport stops all.
            proof=self.db.execute("""SELECT p.diagnostic_json,p.offset,p.advertised_total,p.observed FROM israel_pages p JOIN live_attempts a ON a.id=p.receipt_id
              WHERE p.scope_key=? AND p.valid=0 AND a.endpoint=p.endpoint AND a.source_key='freehire_global' AND a.state='received' AND a.http_status=200
              AND a.terminal_at>=a.reserved_at AND p.captured_at>=a.terminal_at AND length(a.body_sha256)=64
              ORDER BY p.offset DESC LIMIT 1""",(scope.key,)).fetchone()
            local=False
            if proof:
                d=json.loads(proof[0])
                if reason in ("overlapping page IDs","total changed") and d.get("code")=="valid_envelope":local=True
                elif reason=="page count inconsistent with exact pagination":
                    t=d.get("total");off=d.get("offset");n=d.get("data_count")
                    local=(d.get("code")=="page_count_mismatch" and d.get("meta_object") is True and d.get("data_array") is True
                           and d.get("provider_error_field") is False and d.get("ignored_filter") is False and d.get("lower_bound") in (None,False)
                           and all(type(x) is int for x in (t,off,n)) and 0<=off<=t and 0<=n<=100 and d.get("limit")==100
                           and off==d.get("requested_offset")==proof["offset"] and t==proof["advertised_total"] and proof["observed"]==0 and n!=min(100,t-off))
            state="held_inventory_drift" if local else "held_provider"
        self.db.execute("UPDATE israel_partition_plan SET status=?,reason=?,updated_at=? WHERE scope_key=?",(state,reason,clock(),scope.key));self.db.commit()
        return {**result,"status":state,"reason":reason}

def quiet():
    if sys.platform!="win32":return False
    cmd=r"""$ErrorActionPreference='Stop'; try {$x=@(Get-CimInstance Win32_Process -Filter 'Name="python.exe" OR Name="pythonw.exe"' | Where-Object {$_.CommandLine -match 'bulk_queue\.py|company_collect\.py|live_collect\.py|israel_inventory\.py|local_scan_runner\.py|local_scan_operational\.py|local_v5_factory_worker\.py|local_factory_journey_runner\.py|local_v5_source_discovery_worker\.py|local_refinement_coordinator\.py'}); if($x.Count){exit 1}else{exit 0}} catch {exit 1}"""
    try:return subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",cmd],capture_output=True,timeout=20,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).returncode==0
    except (OSError,subprocess.SubprocessError):return False
def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",nargs="?",choices=("facet","plan","status","run"),default="facet")
    p.add_argument("--approved-facet-get",action="store_true")
    p.add_argument("--approved-bulk",action="store_true")
    p.add_argument("--max-pages",type=int,default=300);p.add_argument("--stop-at",type=float)
    a=p.parse_args(argv)
    if a.command=="facet" and not a.approved_facet_get:p.error("explicit facet request approval required")
    if a.command=="run" and (not a.approved_bulk or not a.stop_at or a.stop_at<=time.time() or not 1<=a.max_pages<=1000):p.error("explicit bounded bulk and deadline required")
    s=Store(DEFAULT_DB)
    try:
        if a.command=="facet":print(json.dumps(collect_facets(s),indent=2));return 0
        q=Plan(s)
        if a.command=="plan":print(json.dumps(q.create(),indent=2));return 0
        if a.command=="status":print(json.dumps(q.status(),indent=2));return 0
        with process_lock(DEFAULT_DB.parent/"israel-collect.lock"):
            count=0
            while count<a.max_pages and time.time()<a.stop_at:
                if not quiet():print(json.dumps({"status":"held_provider","reason":"writer overlap or unavailable"}),flush=True);return 2
                r=q.step();print(json.dumps(r),flush=True)
                if r["status"]=="held_provider":return 2
                if r["status"]=="finished":return 0
                if r.get("attempt_id"):count+=1;time.sleep(1.26)
            print(json.dumps({"status":"deadline_or_budget","pages":count,**q.status()}),flush=True)
        return 0
    finally:s.close()
if __name__=="__main__":raise SystemExit(main())

