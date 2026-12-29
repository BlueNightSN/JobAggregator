"""Durable single-worker queue for confirmed company catalogue groups.

Runs only explicit bounded authorized bulk pages. Stops the entire provider
queue on source failures/unknown transport, and preserves all committed pages.
"""
from __future__ import annotations
import argparse,json,time,sqlite3,subprocess,sys
from pathlib import Path
from contextlib import contextmanager
from aggregator import Store,DEFAULT_DB
from company_catalogue import Catalogue,group_key,group_slugs
from company_collect import collect_page
QUEUE_SCHEMA="""
CREATE TABLE IF NOT EXISTS company_bulk_queue(
 group_key TEXT PRIMARY KEY, slugs_json TEXT NOT NULL, parent_key TEXT,
 estimated_jobs INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS company_bulk_events(group_key TEXT NOT NULL,old_status TEXT NOT NULL,new_status TEXT NOT NULL,reason TEXT NOT NULL,receipt_id TEXT NOT NULL,observed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS company_unknown_reviews(old_group TEXT PRIMARY KEY,old_receipt TEXT NOT NULL,new_group TEXT NOT NULL,new_receipt TEXT NOT NULL,expected_total INTEGER NOT NULL,reviewed_at REAL NOT NULL,classification TEXT NOT NULL);
"""
def plan_groups(rows):
    """Disjoint groups of ≤20; advertised job counts only planning estimates."""
    group=[];total=0
    for slug,count in rows:
        if group and (len(group)>=20 or total+count>9000):
            yield tuple(group),total;group=[];total=0
        group.append(slug);total+=count
    if group:yield tuple(group),total

class BulkQueue:
    def __init__(self,store):
        self.s=store;self.db=store.db;self.cat=Catalogue(store)
        self.db.executescript(QUEUE_SCHEMA)
    def _insert(self,slugs,estimate,parent,now):
        s=group_slugs(slugs);key=group_key(s)
        self.db.execute("INSERT OR IGNORE INTO company_bulk_queue VALUES(?,?,?,?,?,?,?,?)",
            (key,json.dumps(s),parent,estimate,"queued","",now,now))
        return key
    def plan(self,now=None):
        now=time.time() if now is None else now
        for k in ("hiring_il","hq_il"):
            state=self.cat.state(k)
            if not state or state["status"]!="complete":raise RuntimeError("company discovery not complete: "+k)
        rows=[(r["slug"],r["advertised_jobs"]) for r in self.db.execute("SELECT slug,advertised_jobs FROM company_catalog WHERE israel_status IN ('candidate','verified') ORDER BY slug")]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            known={s for r in self.db.execute("SELECT slugs_json FROM company_bulk_queue") for s in json.loads(r[0])}
            estimates=dict(rows)
            # Adopt preexisting reviewed first groups rather than re-fetching.
            for r in self.db.execute("SELECT slugs_json,status,collection_key FROM company_collections WHERE kind='jobs'").fetchall():
                slugs=tuple(json.loads(r[0]))
                if not any(x in known for x in slugs):
                    key=self._insert(slugs,sum(estimates[x] for x in slugs),None,now);known.update(slugs)
                    if r["status"]=="partial":self.db.execute("UPDATE company_bulk_queue SET status='partial' WHERE group_key=?",(key,))
            for slugs,estimate in plan_groups((r for r in rows if r[0] not in known)):
                self._insert(slugs,estimate,None,now)
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return self.stats()
    def stats(self):
        counts={r[0]:r[1] for r in self.db.execute("SELECT status,count(*) FROM company_bulk_queue GROUP BY status")}
        return {"groups":counts,"catalogue_companies":self.db.execute("SELECT count(*) FROM company_catalog WHERE israel_status IN ('candidate','verified')").fetchone()[0],
                "estimated_jobs":self.db.execute("SELECT coalesce(sum(advertised_jobs),0) FROM company_catalog WHERE israel_status IN ('candidate','verified')").fetchone()[0]}
    def _set(self,key,status,reason,now):
        self.db.execute("UPDATE company_bulk_queue SET status=?,reason=?,updated_at=? WHERE group_key=?",(status,reason,now,key));self.db.commit()
    def drift_receipt(self,key):
        """Only exact terminal HTTP200 inventory consistency failures are drift."""
        state=self.cat.state(key)
        if not state or state["status"]!="held" or state["next_offset"] is not None or state["reason"] not in ("overlapping page IDs","total changed","page count inconsistent with exact pagination"):
            return None
        try:
            row=self.db.execute("""SELECT p.receipt_id,p.offset,p.observed,p.advertised_total FROM company_pages p JOIN live_attempts a ON a.id=p.receipt_id
                WHERE p.collection_key=? AND p.valid=0 AND p.offset=(SELECT max(offset) FROM company_pages WHERE collection_key=?)
                AND a.source_key='freehire_global' AND a.state='received' AND a.http_status=200 AND a.endpoint=p.endpoint
                AND a.terminal_at IS NOT NULL AND a.terminal_at>=a.reserved_at AND p.captured_at>=a.terminal_at AND length(a.body_sha256)=64
                AND a.body_bytes>0""",(key,key)).fetchone()
            if not row:return None
            if state["reason"]=="page count inconsistent with exact pagination":
                diag=self.db.execute("SELECT diagnostic_json FROM company_page_diagnostics WHERE receipt_id=?",(row["receipt_id"],)).fetchone()
                d=json.loads(diag[0]) if diag else {}
                total=d.get("total");offset=d.get("offset");count=d.get("data_count");limit=d.get("limit")
                if not (d.get("code")=="page_count_mismatch" and d.get("meta_object") is True and d.get("data_array") is True
                    and d.get("provider_error_field") is False and d.get("ignored_filter") is False and (d.get("lower_bound") is None or d.get("lower_bound") is False)
                    and all(type(x) is int for x in (total,offset,count,limit)) and 0<=offset<=total and 0<=count<=100
                    and limit==100 and offset==d.get("requested_offset")==row["offset"] and total==row["advertised_total"]
                    and row["observed"]==0 and count!=min(limit,total-offset)):return None
            return row["receipt_id"]
        except (sqlite3.Error,ValueError,TypeError,KeyError):return None
    def reclassify_drift(self,key,*,now=None):
        """Explicit local review only, no dispatch or original-group replay."""
        now=time.time() if now is None else now
        self.db.execute("BEGIN IMMEDIATE")
        try:
            q=self.db.execute("SELECT status,reason FROM company_bulk_queue WHERE group_key=?",(key,)).fetchone()
            receipt=self.drift_receipt(key)
            if not q or q["status"]!="held_provider" or not receipt:
                raise ValueError("exact terminal inventory drift evidence required")
            state=self.cat.state(key)
            if q["reason"]!=state["reason"]:raise ValueError("hold reason changed")
            self.db.execute("INSERT INTO company_bulk_events VALUES(?,?,?,?,?,?)",(key,"held_provider","held_inventory_drift",q["reason"],receipt,now))
            self.db.execute("UPDATE company_bulk_queue SET status='held_inventory_drift',updated_at=? WHERE group_key=?",(now,key))
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return {"group":key,"status":"held_inventory_drift","receipt":receipt,"reason":q["reason"]}
    def acknowledge_unknown(self,key,old_receipt,new_group,new_receipt,*,now=None):
        """Explicit reviewed independent diagnostic; never replays the unknown page."""
        now=time.time() if now is None else now
        self.db.execute("BEGIN IMMEDIATE")
        try:
            q=self.db.execute("SELECT * FROM company_bulk_queue WHERE group_key=?",(key,)).fetchone()
            old=self.cat.state(key);new=self.cat.state(new_group)
            qnew=self.db.execute("SELECT * FROM company_bulk_queue WHERE group_key=?",(new_group,)).fetchone()
            if (not q or q["status"]!="held_provider" or q["reason"]!="invalid jobs envelope"
                or not old or old["status"]!="held" or old["reason"]!="invalid jobs envelope" or old["next_offset"] is not None
                or not qnew or qnew["status"]!="queued" or not new or new["status"] not in ("partial","complete") or key==new_group):
                raise ValueError("exact historical unknown hold and distinct diagnostic group required")
            if set(json.loads(old["slugs_json"])) & set(json.loads(new["slugs_json"])):
                raise ValueError("diagnostic group overlaps original")
            def receipt(group,rid):
                row=self.db.execute("""SELECT p.*,a.source_key,a.state,a.http_status,a.terminal_at,a.reserved_at,a.body_sha256,a.body_bytes
                   FROM company_pages p JOIN live_attempts a ON a.id=p.receipt_id
                   WHERE p.collection_key=? AND p.receipt_id=? AND a.endpoint=p.endpoint
                     AND a.source_key='freehire_global' AND a.state='received' AND a.http_status=200
                     AND a.terminal_at>=a.reserved_at AND p.captured_at>=a.terminal_at
                     AND length(a.body_sha256)=64 AND a.body_bytes>0""",(group,rid)).fetchone()
                if not row:raise ValueError("exact terminal HTTP200 receipt required")
                return row
            prior=receipt(key,old_receipt);fresh=receipt(new_group,new_receipt)
            last_old=self.db.execute("SELECT max(offset) FROM company_pages WHERE collection_key=?",(key,)).fetchone()[0]
            if prior["valid"]!=0 or prior["offset"]!=last_old or prior["observed"]!=0:
                raise ValueError("original receipt is not the unknown terminal page")
            if not (fresh["valid"]==1 and fresh["offset"]==0 and fresh["observed"]>0
                    and prior["terminal_at"]<fresh["reserved_at"]<=fresh["terminal_at"]<=now
                    and now-fresh["terminal_at"]<=900):
                raise ValueError("current later normal diagnostic required")
            diag=self.db.execute("SELECT diagnostic_json FROM company_page_diagnostics WHERE receipt_id=?",(new_receipt,)).fetchone()
            d=json.loads(diag[0]) if diag else {}
            if not (d.get("code")=="valid_envelope" and d.get("meta_object") is True and d.get("data_array") is True
                and d.get("provider_error_field") is False and d.get("ignored_filter") is False and d.get("lower_bound") in (None,False)
                and d.get("offset")==d.get("requested_offset")==0 and d.get("limit")==100
                and d.get("data_count")==fresh["observed"] and d.get("total")==fresh["advertised_total"]):
                raise ValueError("diagnostic structure not independently established")
            totals=[r[0] for r in self.db.execute("SELECT DISTINCT advertised_total FROM company_pages WHERE collection_key=? AND valid=1 AND advertised_total IS NOT NULL",(key,))]
            if len(totals)!=1 or totals[0]<old["received"]:raise ValueError("previous expected inventory total unresolved")
            expected=totals[0]
            self.db.execute("INSERT INTO company_unknown_reviews VALUES(?,?,?,?,?,?,?)",(key,old_receipt,new_group,new_receipt,expected,now,"held_unknown_response"))
            self.db.execute("INSERT INTO company_bulk_events VALUES(?,?,?,?,?,?)",(key,"held_provider","held_unknown_response",q["reason"],old_receipt,now))
            self.db.execute("UPDATE company_bulk_queue SET status='held_unknown_response',updated_at=? WHERE group_key=?",(now,key))
            # Restore only the earlier verified expected total; the rejected page
            # remains invalid, with original body digest and observed count intact.
            self.db.execute("UPDATE company_collections SET advertised_total=? WHERE collection_key=? AND advertised_total IS NULL",(expected,key))
            self.db.execute("UPDATE company_bulk_queue SET status=?,updated_at=? WHERE group_key=?",("partial" if new["status"]=="partial" else "complete",now,new_group))
            self.db.commit()
        except BaseException:self.db.rollback();raise
        return {"group":key,"status":"held_unknown_response","original_receipt":old_receipt,"diagnostic_group":new_group,
                "diagnostic_receipt":new_receipt,"expected_total":expected,"original_received":old["received"]}
    def _hold_status(self,key,state):
        if state and state["reason"]=="public deep paging cap or missing terminal proof":return "held_depth"
        if self.drift_receipt(key):return "held_inventory_drift"
        return "held_provider"
    def step(self,*,clock=time.time,collect=collect_page):
        # A held provider failure stays held across restarts until reviewed.
        if self.db.execute("SELECT 1 FROM company_bulk_queue WHERE status='held_provider'").fetchone():
            return {"status":"held_provider","reason":"provider batch held; manual review required"}
        item=self.db.execute("""SELECT * FROM company_bulk_queue WHERE status IN ('running','queued','partial')
          ORDER BY CASE WHEN status IN ('running','partial') THEN 0 ELSE 1 END,created_at,group_key LIMIT 1""").fetchone()
        if not item:return {"status":"finished",**self.stats()}
        key=item["group_key"];slugs=tuple(json.loads(item["slugs_json"]));now=clock()
        state=self.cat.state(key)
        # Recover a committed terminal page if process crashed before queue update.
        if state and state["status"]=="complete":
            self._set(key,"complete","",now);return {"status":"complete","group":key,"reconciled":True}
        if state and state["status"]=="held":
            status=self._hold_status(key,state)
            self._set(key,status,state["reason"],now)
            return {"status":status,"group":key,"reason":state["reason"]}
        # Split based on actual provider total, not employer estimates. First
        # partial page remains preserved; children have disjoint slug scopes.
        if state and state["advertised_total"] is not None and state["advertised_total"]>10000 and len(slugs)>1:
            half=len(slugs)//2
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for part in (slugs[:half],slugs[half:]):
                    estimate=sum(self.db.execute("SELECT advertised_jobs FROM company_catalog WHERE slug=?",(x,)).fetchone()[0] for x in part)
                    self._insert(part,estimate,key,now)
                self.db.execute("UPDATE company_bulk_queue SET status='split',reason='actual provider total exceeds 10000',updated_at=? WHERE group_key=?",(now,key));self.db.commit()
            except BaseException:self.db.rollback();raise
            return {"status":"split","group":key,"total":state["advertised_total"]}
        self._set(key,"running","",now)
        try:r=collect(self.s,"jobs",slugs,clock=clock)
        except Exception as e:
            self._set(key,"held_provider",type(e).__name__,clock());return {"status":"held_provider","group":key,"reason":type(e).__name__}
        if r["status"]=="complete":
            self._set(key,"complete","",clock())
        elif r["status"]=="partial":
            self._set(key,"partial","",clock())
        else:
            state=self.cat.state(key)
            status=self._hold_status(key,state)
            self._set(key,status,r.get("reason","held"),clock())
            return {**r,"status":status}
        return r

def old_writer_quiet():
    """Conservative Windows process observation; known old local writer only."""
    if sys.platform!="win32":return False
    command=r"""$ErrorActionPreference='Stop'; try {$x=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object {$_.CommandLine -match 'local_scan_runner\.py|local_scan_operational\.py|local_v5_factory_worker\.py|local_factory_journey\.py|local_factory_journey_runner\.py|local_v5_source_discovery_worker\.py|local_refinement_coordinator\.py|company_collect\.py|live_collect\.py'}); if($x.Count){exit 1}else{exit 0}} catch {exit 1}"""
    try:return subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",command],
        capture_output=True,timeout=20,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).returncode==0
    except (OSError,subprocess.SubprocessError):return False

@contextmanager
def process_lock(path):
    import msvcrt
    with path.open("a+b") as f:
        f.seek(0)
        try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:raise RuntimeError("bulk collector already running")
        try:yield
        finally:f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=("plan","status","run","reclassify-drift","acknowledge-unknown"))
    p.add_argument("--max-pages",type=int,default=500)
    p.add_argument("--group",help="exact held group for local reviewed reclassification")
    p.add_argument("--old-receipt")
    p.add_argument("--diagnostic-group")
    p.add_argument("--diagnostic-receipt")
    p.add_argument("--approved-bulk",action="store_true")
    p.add_argument("--stop-at",type=float,help="absolute epoch deadline; stop before next old scheduler slot")
    a=p.parse_args(argv)
    if a.command=="reclassify-drift" and (not a.group or not a.approved_bulk):p.error("explicit reviewed drift group required")
    if a.command=="acknowledge-unknown" and not (a.approved_bulk and a.group and a.old_receipt and a.diagnostic_group and a.diagnostic_receipt):p.error("exact reviewed original and diagnostic receipts required")
    if a.command=="run" and (not a.approved_bulk or not 1<=a.max_pages<=1000000):p.error("explicit approved bounded bulk run required")
    if a.command=="run" and (a.stop_at is None or not time.time()<a.stop_at):p.error("future safe stop deadline required")
    if a.command=="run" and not old_writer_quiet():p.error("old/local collector overlap or unavailable inventory")
    s=Store(DEFAULT_DB);q=BulkQueue(s)
    try:
        if a.command=="plan":print(json.dumps(q.plan(),indent=2));return 0
        if a.command=="status":print(json.dumps(q.stats(),indent=2));return 0
        if a.command=="reclassify-drift":print(json.dumps(q.reclassify_drift(a.group),indent=2));return 0
        if a.command=="acknowledge-unknown":print(json.dumps(q.acknowledge_unknown(a.group,a.old_receipt,a.diagnostic_group,a.diagnostic_receipt),indent=2));return 0
        with process_lock(DEFAULT_DB.parent/"company-bulk.lock"):
            count=0
            while count<a.max_pages:
                if time.time()>=a.stop_at:
                    print(json.dumps({"status":"deadline_reached","pages":count,**q.stats()}),flush=True);return 0
                if not old_writer_quiet():
                    print(json.dumps({"status":"held_provider","reason":"old/local collector appeared"}),flush=True);return 2
                r=q.step()
                print(json.dumps(r),flush=True)
                if r["status"] in ("held_provider","finished"):return 0 if r["status"]=="finished" else 2
                if r.get("attempt_id"):count+=1;time.sleep(1.26)
            print(json.dumps({"status":"budget_complete","pages":count,**q.stats()}),flush=True)
        return 0
    finally:s.close()
if __name__=="__main__":raise SystemExit(main())









