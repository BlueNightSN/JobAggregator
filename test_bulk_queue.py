import json,socket,unittest
from aggregator import Store
from company_catalogue import Catalogue,parse_discovery,parse_jobs,group_key
from bulk_queue import BulkQueue,plan_groups
from test_company_catalogue import raw,co,job
def deny(*a,**k):raise AssertionError("network denied")
socket.getaddrinfo=socket.socket.connect=socket.socket.connect_ex=deny
class T(unittest.TestCase):
 def setUp(self):
    self.s=Store(":memory:");self.c=Catalogue(self.s)
 def tearDown(self):self.s.close()
 def seed(self,rows):
    self.c.accept("hiring_il",parse_discovery(raw(rows),"hiring_il"),"r1")
    self.c.accept("hq_il",parse_discovery(raw([]),"hq_il"),"r2")
 def test_plan_disjoint_bounds(self):
    groups=list(plan_groups([("a",8000),("b",3000),("c",12000),("d",0)]))
    self.assertEqual([g[0] for g in groups],[("a",),("b",),("c",),("d",)])
 def test_adopt_existing_partial(self):
    self.seed([co("a"),co("b")])
    self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],101),("a",)),"r3",slugs=("a",))
    q=BulkQueue(self.s);q.plan();q.plan()
    groups=[json.loads(r[0]) for r in self.s.db.execute("select slugs_json from company_bulk_queue")]
    self.assertCountEqual(groups,[["a"],["b"]])
    def collect(s,kind,slugs,clock):
      self.assertEqual(slugs,("a",))
      return self.c.accept("jobs",parse_jobs(raw([job(100,"a")],101,100),slugs,100),"r4",slugs=slugs)
    self.assertEqual(q.step(collect=collect)["status"],"complete")
 def test_split_actual_total(self):
    self.seed([co("a"),co("b")])
    q=BulkQueue(self.s);q.plan()
    def collect(s,kind,slugs,clock):
      return self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],10001),slugs),"r3",slugs=slugs)
    self.assertEqual(q.step(collect=collect)["status"],"partial")
    self.assertEqual(q.step(collect=collect)["status"],"split")
    rows=self.s.db.execute("select slugs_json,status from company_bulk_queue").fetchall()
    self.assertEqual({tuple(json.loads(r[0])):r[1] for r in rows},{("a","b"):"split",("a",):"queued",("b",):"queued"})
 def test_provider_stop_durable(self):
    self.seed([co("a")]);q=BulkQueue(self.s);q.plan();calls=[]
    def collect(*a,**k):calls.append(1);return {"status":"held","reason":"HTTP 429; no replay","attempt_id":"r3"}
    self.assertEqual(q.step(collect=collect)["status"],"held_provider")
    self.assertEqual(BulkQueue(self.s).step(collect=collect)["status"],"held_provider")
    self.assertEqual(calls,[1])
 def test_incomplete_catalogue_no_plan(self):
    with self.assertRaises(RuntimeError):BulkQueue(self.s).plan()
 def test_restart_reconcile_completed(self):
    self.seed([co("a")]);q=BulkQueue(self.s);q.plan()
    self.c.accept("jobs",parse_jobs(raw([]),("a",)),"r3",slugs=("a",))
    r=q.step(collect=lambda *a,**k:deny())
    self.assertTrue(r["reconciled"]);self.assertEqual(q.step()["status"],"finished")
 def test_drift_exact_receipt_reclassifies_without_replay(self):
    self.seed([co("a"),co("b")])
    q=BulkQueue(self.s);q.plan()
    slugs=("a","b");key=group_key(slugs)
    self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],201),slugs),"r3",slugs=slugs)
    second=parse_jobs(raw([job(i,"a") for i in range(50,150)],201,100),slugs,100)
    self.c.accept("jobs",second,"r4",slugs=slugs)
    q._set(key,"held_provider","overlapping page IDs",100)
    with self.assertRaises(ValueError):q.reclassify_drift(key)
    from live_collect import LivePermit
    LivePermit(self.s.db,"freehire_global",second.endpoint)
    self.s.db.execute("INSERT INTO live_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",("r4","freehire_global",second.endpoint,99,100,"received",200,"a"*64,12,""))
    self.s.db.commit()
    r=q.reclassify_drift(key,now=101)
    self.assertEqual(r["status"],"held_inventory_drift")
    self.assertEqual(self.c.state(key)["received"],150)
    self.assertEqual(q.step(collect=lambda *a,**k:deny())["status"],"finished")
 def test_drift_200_wrong_route_not_reclassified(self):
    self.seed([co("a")]);q=BulkQueue(self.s);q.plan();slugs=("a",);key=group_key(slugs)
    self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],101),slugs),"r3",slugs=slugs)
    second=parse_jobs(raw([job(0,"a")],101,100),slugs,100)
    self.c.accept("jobs",second,"r4",slugs=slugs)
    q._set(key,"held_provider","overlapping page IDs",100)
    from live_collect import LivePermit
    LivePermit(self.s.db,"freehire_global",second.endpoint)
    self.s.db.execute("INSERT INTO live_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",("r4","freehire_global","https://example.net/",99,100,"received",200,"a"*64,12,""))
    self.s.db.commit()
    with self.assertRaises(ValueError):q.reclassify_drift(key)
 def test_existing_unsorted_group_resumes_original_order(self):
    self.seed([co("a")]);slugs=("a",)
    # Historical collection created before stable ordering was introduced.
    old=parse_jobs(raw([job(i,"a") for i in range(100)],101),slugs,stable_order=False)
    self.assertNotIn("sort=",old.endpoint)
    from company_catalogue import jobs_url
    key=group_key(slugs)
    self.s.db.execute("INSERT INTO company_collections VALUES(?,?,?,?,?,?,?,?,?)",(key,"jobs",json.dumps(slugs),"partial",100,101,100,1,""))
    self.s.db.execute("INSERT INTO company_pages VALUES(?,?,?,?,?,?,?,?,?)",(key,0,"r3",old.endpoint,100,101,1,1,None));self.s.db.commit()
    self.assertEqual(self.c.plan("jobs",slugs)[2],jobs_url(slugs,100,stable_order=False))
    self.assertIn("sort=created_at&order=asc",jobs_url(("new",)))
 def test_unknown_review_exact_disjoint_fresh_evidence(self):
    self.seed([co("a"),co("b")]);q=BulkQueue(self.s)
    old=q._insert(("a",),1543,None,1);new=q._insert(("b",),1134,None,1);self.s.db.commit()
    from company_catalogue import Page,jobs_url
    from live_collect import LivePermit
    self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],1543),("a",)),"p1",slugs=("a",),now=10)
    rejected=Page(jobs_url(("a",),100),100,None,(),"invalid jobs envelope")
    self.c.accept("jobs",rejected,"old_receipt",slugs=("a",),now=20)
    self.s.db.execute("UPDATE company_collections SET advertised_total=NULL WHERE collection_key=?",(old,));self.s.db.commit()
    q._set(old,"held_provider","invalid jobs envelope",20)
    good=parse_jobs(raw([job(i+100,"b") for i in range(100)],1134),("b",))
    self.c.accept("jobs",good,"new_receipt",slugs=("b",),now=30)
    LivePermit(self.s.db,"freehire_global",rejected.endpoint)
    for rid,endpoint,start,end in (("old_receipt",rejected.endpoint,18,19),("new_receipt",good.endpoint,28,29)):
       self.s.db.execute("INSERT INTO live_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",(rid,"freehire_global",endpoint,start,end,"received",200,"a"*64,123,""))
    self.s.db.commit()
    with self.assertRaises(ValueError):q.acknowledge_unknown(old,"old_receipt",new,"new_receipt",now=1000)
    with self.assertRaises(ValueError):q.acknowledge_unknown(old,"old_receipt",new,"wrong",now=31)
    r=q.acknowledge_unknown(old,"old_receipt",new,"new_receipt",now=31)
    self.assertEqual(r["status"],"held_unknown_response")
    self.assertEqual(self.c.state(old)["advertised_total"],1543)
    self.assertEqual((self.c.state(old)["status"],self.c.state(old)["received"],self.c.state(old)["next_offset"]),("held",100,None))
    self.assertEqual(self.s.db.execute("SELECT status FROM company_bulk_queue WHERE group_key=?",(new,)).fetchone()[0],"partial")
    self.assertEqual(self.s.db.execute("SELECT count(*) FROM company_unknown_reviews").fetchone()[0],1)
    self.assertEqual(self.s.db.execute("SELECT observed,advertised_total FROM company_pages WHERE receipt_id='old_receipt'").fetchone()[:],(0,None))
    with self.assertRaises(ValueError):q.acknowledge_unknown(old,"old_receipt",new,"new_receipt",now=32)
 def test_exact_normal_page_count_mismatch_is_group_drift(self):
    self.seed([co("a")]);q=BulkQueue(self.s);q.plan();slugs=("a",);key=group_key(slugs)
    self.c.accept("jobs",parse_jobs(raw([job(i,"a") for i in range(100)],301),slugs),"r3",slugs=slugs,now=10)
    second=parse_jobs(raw([job(i,"a") for i in range(100,199)],300,100),slugs,100)
    self.c.accept("jobs",second,"r4",slugs=slugs,now=20)
    self.assertEqual(second.diagnostic["code"],"page_count_mismatch")
    q._set(key,"held_provider",second.error,20)
    from live_collect import LivePermit
    LivePermit(self.s.db,"freehire_global",second.endpoint)
    self.s.db.execute("INSERT INTO live_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",("r4","freehire_global",second.endpoint,18,19,"received",200,"a"*64,123,""));self.s.db.commit()
    # No structural evidence or tampered count must not become drift.
    old=self.s.db.execute("SELECT diagnostic_json FROM company_page_diagnostics WHERE receipt_id='r4'").fetchone()[0]
    d=json.loads(old);d["data_count"]=100
    self.s.db.execute("UPDATE company_page_diagnostics SET diagnostic_json=? WHERE receipt_id='r4'",(json.dumps(d),));self.s.db.commit()
    self.assertIsNone(q.drift_receipt(key))
    self.s.db.execute("UPDATE company_page_diagnostics SET diagnostic_json=? WHERE receipt_id='r4'",(old,));self.s.db.commit()
    self.assertEqual(q.drift_receipt(key),"r4")
    self.assertEqual(q.reclassify_drift(key,now=21)["status"],"held_inventory_drift")
    self.assertEqual((self.c.state(key)["received"],self.c.state(key)["advertised_total"],self.c.state(key)["next_offset"]),(100,301,None))
if __name__=="__main__":unittest.main()



