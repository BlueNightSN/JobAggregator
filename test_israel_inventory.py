import json,socket,unittest
from unittest.mock import Mock
from aggregator import Store
from israel_inventory import *
def deny(*a,**k):raise AssertionError("network denied")
socket.getaddrinfo=socket.socket.connect=socket.socket.connect_ex=deny
def job(i,countries,location,work="onsite"):
    return {"public_slug":"j"+str(i),"company":"Example","title":"Any role","countries":countries,"location":location,"work_mode":work}
def raw(rows,total=None,offset=0):
    return json.dumps({"data":rows,"meta":{"offset":offset,"limit":100,"total":len(rows) if total is None else total}}).encode()
class T(unittest.TestCase):
 def test_literal_country_and_conflicts(self):
    cases=[(job(1,["il"],"Tel Aviv","onsite"),"local_address"),
      (job(2,["IL"],"Chicago, IL","onsite"),"ambiguous"),
      (job(3,["IL"],"IL - Springfield","onsite"),"ambiguous"),
      (job(4,["IL"],"United States","hybrid"),"ambiguous"),
      (job(5,["IL"],"Remote worldwide","remote"),"remote_eligible"),
      (job(6,["US"],"Chicago, IL","onsite"),"foreign_only"),
      (job(7,["IL","DE"],"Tel Aviv; Germany","onsite"),"multi_country"),
      (job(8,["IL","DE"],"Germany","onsite"),"ambiguous"),
      (job(9,[],"Tel Aviv","onsite"),"ambiguous"),
      (job(10,["IL"],"",""),"ambiguous"),
      (job(11,["IL"],"Schaumburg","onsite"),"ambiguous"),
      (job(12,["IL"],"","onsite"),"ambiguous")]
    for x,expected in cases:
       self.assertEqual(classify(x)[0],expected,x)
 def test_exact_route(self):
    self.assertEqual(url(),"https://freehire.me/api/v1/jobs/search?countries=IL&limit=100&offset=0&sort=created_at&order=asc")
 def test_archive_separate_and_scope(self):
    s=Store(":memory:")
    try:
       from aggregator import Listing,Inventory
       s.ingest({"key":"old","label":"old","kind":"json"},Inventory((Listing("x","X","Job","https://example.com/old","Israel"),)))
       c=IsraelInventory(s)
       p=parse(raw([job(1,["IL"],"Tel Aviv"),job(2,["US"],"Chicago"),job(3,["IL"],"Remote","remote")]))
       r=c.accept(p,"fixture",1)
       self.assertEqual(r["status"],"complete")
       self.assertEqual(s.stats()["open_listings"],4)
       self.assertEqual(s.db.execute("SELECT count(*) FROM israel_listing_scope WHERE location_kind='local_address'").fetchone()[0],1)
       self.assertEqual(s.db.execute("SELECT count(*) FROM israel_listing_scope WHERE source_key='old'").fetchone()[0],0)
    finally:s.close()
 def test_partial_and_drift_preserve(self):
    s=Store(":memory:")
    try:
       c=IsraelInventory(s);rows=[job(i,["IL"],"Tel Aviv") for i in range(100)]
       a=c.accept(parse(raw(rows,201)),"r1",1)
       self.assertEqual(a["next_offset"],100)
       b=c.accept(parse(raw(rows,201,100),100),"r2",2)
       self.assertEqual((b["status"],b["received"],b["next_offset"]),("held",100,None))
       self.assertEqual(s.stats()["open_listings"],100)
    finally:s.close()
 def test_single_live_mock_no_replay(self):
    class Resp:
      status=200
      def geturl(self):return agent_url(url())
      def read(self,n):return raw([dict(job(1,["IL"],"Tel Aviv"),description="Full role requirements"),
                                   dict(job(2,["IL"],"Tel Aviv"),description="")])
      def __enter__(self):return self
      def __exit__(self,*a):pass
    s=Store(":memory:");op=Mock();op.open.return_value=Resp()
    try:
       r=collect_page(s,clock=lambda:1000.,opener_factory=lambda:op)
       self.assertEqual(r["classification_counts"],{"local_address":2});self.assertEqual(op.open.call_count,1)
       self.assertEqual(s.db.execute("SELECT description FROM listings WHERE listing_id='j1'").fetchone()[0],"Full role requirements")
       self.assertEqual(s.db.execute("SELECT status FROM israel_descriptions WHERE listing_id='j2'").fetchone()[0],"missing")
       self.assertEqual(s.db.execute("SELECT count(*) FROM observations WHERE raw_json LIKE '%Full role requirements%'").fetchone()[0],0)
       with self.assertRaises(ValueError):collect_page(s,clock=lambda:1001.,opener_factory=lambda:op)
       self.assertEqual(op.open.call_count,1)
    finally:s.close()
if __name__=="__main__":unittest.main()

