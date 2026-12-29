import json,socket,unittest
from aggregator import Store
from israel_inventory import *
from israel_partitions import make_plan,parse_facets,Plan,FACET_URL
from test_israel_inventory import job,raw
def deny(*a,**k):raise AssertionError("network denied")
socket.getaddrinfo=socket.socket.connect=socket.socket.connect_ex=deny
class T(unittest.TestCase):
 def test_plan_disjoint_complement(self):
    data={"total":19636,"facets":{"source":{"jobgether":5600,"linkedin":4148,"comeet":2823},"source_type":{"ats":8861}}}
    p=make_plan(data)
    self.assertEqual(sum(x[1] for x in p),19636)
    self.assertEqual({s.source_in for s,_ in p[:-1]},{("jobgether",),("linkedin",),("comeet",)})
    self.assertEqual(set(p[-1][0].source_out),{"jobgether","linkedin","comeet"})
    self.assertTrue(all(x[1]<=10000 for x in p))
 def test_exact_scopes_and_membership(self):
    s=Scope(source_in=("comeet",))
    self.assertIn("countries=IL",s.endpoint());self.assertTrue(s.endpoint().endswith("&source=comeet"))
    a=job(1,["IL"],"Tel Aviv");a["source"]="comeet"
    b=job(2,["IL"],"Tel Aviv");b["source"]="linkedin"
    self.assertEqual(len(parse(raw([a]),scope=s).rows),1)
    self.assertTrue(parse(raw([b]),scope=s).reason)
    self.assertTrue(parse(raw([a]),scope=Scope(source_out=("comeet",))).reason)
    self.assertTrue(parse(raw([job(3,["IL"],"Tel Aviv")]),scope=Scope(source_out=("comeet",))).reason)
 def test_base_dedupe_and_partition_progress(self):
    store=Store(":memory:")
    try:
       a=job(1,["IL"],"Tel Aviv");a["source"]="comeet"
       IsraelInventory(store).accept(parse(raw([a],2 if False else 1)),"base",1)
       scope=Scope(source_in=("comeet",))
       p=IsraelInventory(store,scope).accept(parse(raw([a]),scope=scope),"p1",2)
       self.assertEqual(p["status"],"complete")
       self.assertEqual(store.stats()["open_listings"],1)
       self.assertEqual(store.db.execute("SELECT count(*) FROM israel_page_items").fetchone()[0],2)
       self.assertEqual(store.db.execute("SELECT receipt_id FROM israel_listing_scope").fetchone()[0],"p1")
    finally:store.close()
 def test_bad_facets_held(self):
    with self.assertRaises(ValueError):parse_facets(b'{"error":"limit"}')
    with self.assertRaises(ValueError):parse_facets(b'{"data":{"total":5,"facets":{"source":{"x":-1},"source_type":{}}}}')
 def test_status_does_not_claim_base_coverage(self):
    s=Store(":memory:")
    try:
       IsraelInventory(s).accept(parse(raw([job(1,["IL"],"Tel Aviv")])),"r1",1)
       q=Plan(s);scope=Scope(source_in=("comeet",))
       s.db.execute("INSERT INTO israel_partition_plan VALUES(?,?,?,?,?,?,?,?)",(scope.key,'["comeet"]','[]',1,"fixture","queued","",1));s.db.commit()
       self.assertFalse(q.status()["provider_counts_reconciled"])
       self.assertEqual(q.status()["partition_rows"],0)
    finally:s.close()
if __name__=="__main__":unittest.main()

