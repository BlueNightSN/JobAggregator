from pathlib import Path
import hashlib,tempfile,unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace
from dashboard import Dashboard,safe_alert_job_url,open_alert_in_edge
from aggregator import Store,Listing,Inventory
from dashboard import load_snapshot,matches,sort_rows,safe_job_url,display_location,display_status,UNKNOWN,ALL,SCOPE_VERIFIED,SCOPE_ALL,SCOPE_UNKNOWN,GEO_ISRAEL,GEO_REMOTE,GEO_UNKNOWN,GEO_ARCHIVE,GEO_ALL,exact_il_endpoint,IL_PARTITIONS,il_base,partition_key
class DashboardTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/'jobs.sqlite3';self.s=Store(self.path);self.addCleanup(self.s.close)
        a={'key':'a','label':'Employer feed','kind':'json','authoritative_snapshot':True}
        b={'key':'b','label':'Public reference','kind':'json','authoritative_snapshot':False}
        self.s.ingest(a,Inventory((Listing('1','Example','Engineer','https://example.com/jobs/1','Tel Aviv, IL'),
                                   Listing('2','Example','Researcher','https://example.com/jobs/2','Warsaw, PL'),
                                   Listing('3','Second','Unknown location','https://example.net/jobs/3','')),True,3),now=1000)
        self.s.ingest(b,Inventory((Listing('r1','Example','Engineer','https://example.com/jobs/1?utm_source=x','Tel Aviv, IL'),
                                   Listing('4','Third','Designer','https://example.org/jobs/4','Berlin, DE')),False,None),now=2000)
        # Last partial run preserves positives; authoritative complete run marks
        # one missing listing historically rather than deleting its job.
        self.s.ingest(a,Inventory((Listing('1','Example','Engineer','https://example.com/jobs/1','Tel Aviv, IL'),
                                   Listing('2','Example','Researcher','https://example.com/jobs/2','Warsaw, PL')),True,2),now=3000)
    def test_all_jobs_and_counts(self):
        a=load_snapshot(self.path)
        self.assertEqual(len(a.rows),5); self.assertEqual(a.counts['unique_jobs'],4)
        self.assertEqual(a.counts['current_jobs'],3);self.assertEqual(a.counts['current_listings'],4)
        self.assertEqual(a.counts['employers'],3);self.assertEqual(a.counts['sources'],2)
        self.assertEqual(a.counts['complete_runs'],2);self.assertEqual(a.counts['partial_runs'],1)
    def test_latest_source_status(self):
        a=load_snapshot(self.path); self.assertEqual(a.last_run['label'],'Employer feed')
        self.assertEqual(a.last_run['status'],'complete');self.assertEqual(a.last_run['observed'],2)
        rows={x['key']:x for x in a.sources}
        self.assertEqual(rows['a']['status'],'complete');self.assertEqual(rows['b']['status'],'partial')
        self.assertIsNone(rows['b']['advertised_total'])
    def test_filter_foreign_unknown_and_history(self):
        rows=load_snapshot(self.path).rows
        self.assertEqual([r['title'] for r in matches(rows,location='Warsaw, PL')],['Researcher'])
        self.assertEqual([r['title'] for r in matches(rows,location=UNKNOWN)],['Unknown location'])
        self.assertEqual([r['title'] for r in matches(rows,status='Not listed (historical)')],['Unknown location'])
        self.assertEqual(len(list(matches(rows,source='Public reference'))),2)
        self.assertEqual(len(list(matches(rows,employer='Example'))),3)
        self.assertEqual(len(list(matches(rows,text='Engineer tel aviv'))),2)
    def test_sort_date_location_title(self):
        rows=load_snapshot(self.path).rows
        self.assertEqual(sort_rows(rows,'last_seen',True)[0]['last_seen'],3000)
        self.assertEqual(sort_rows(rows,'location',False)[0]['location'],'')
        self.assertEqual(sort_rows(rows,'title',False)[0]['title'],'Designer')
    def test_read_only_and_missing(self):
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        load_snapshot(self.path);self.assertEqual(before,hashlib.sha256(self.path.read_bytes()).hexdigest())
        missing=self.path.parent/'absent.sqlite3'
        self.assertTrue(load_snapshot(missing).missing);self.assertFalse(missing.exists())
    def test_job_url(self):
        for u in ('https://example.com/jobs/1','https://example.com/jobs/hello%20world','http://example.com/jobs?id=1'):
            self.assertTrue(safe_job_url(u))
        for u in ('javascript:alert(1)','file:///C:/Users/example/secret','https://user:pass@example.com','https://example.com/\nfoo','https://example.com\\evil','noturl'):
            self.assertFalse(safe_job_url(u))

    def test_alert_open_exact_link_only(self):
        job='4505225876';url='https://www.linkedin.com/jobs/view/'+job
        self.assertTrue(safe_alert_job_url(url,job))
        for invalid in (url+'?trk=test',url+'/',url.replace('https','http'),
                        url.replace('www.linkedin.com','evil.com'),url.replace('/jobs/','/comm/jobs/'),
                        url+'#x','https://www.linkedin.com/jobs/view/4505225877'):
            self.assertFalse(safe_alert_job_url(invalid,job))
        with patch('dashboard.os.name','nt'),patch('dashboard.os.startfile',create=True) as start:
            open_alert_in_edge(url,job);start.assert_called_once_with('microsoft-edge:'+url)
            with self.assertRaises(ValueError):open_alert_in_edge(url+'?trk=x',job)
            self.assertEqual(start.call_count,1)

    def test_alert_double_click_and_keyboard(self):
        first='4505225876';second='4505225877';base='https://www.linkedin.com/jobs/view/'
        ui=SimpleNamespace(alert_tree=Mock(),alert_rows={i:{'url':base+i} for i in (first,second)})
        ui.alert_tree.selection.return_value=(first,)
        ui.alert_tree.identify_region.return_value='cell'
        ui.alert_tree.identify_row.return_value=second
        with patch('dashboard.open_alert_in_edge') as opening:
            Dashboard.open_alert(ui,SimpleNamespace(num=1,x=20,y=50))
            opening.assert_called_with(base+second,second)
            Dashboard.open_alert(ui,SimpleNamespace(num='??'))
            opening.assert_called_with(base+first,first)
            ui.alert_tree.identify_region.return_value='heading'
            Dashboard.open_alert(ui,SimpleNamespace(num=1,x=20,y=0))
            self.assertEqual(opening.call_count,2)

    def test_sql_filter_and_pagination(self):
        rows=load_snapshot(self.path,filters={'text':'Engineer Tel Aviv'},page_size=1)
        self.assertEqual(rows.filtered_listings,2);self.assertEqual(rows.filtered_unique,1);self.assertEqual(rows.pages,2)
        second=load_snapshot(self.path,filters={'text':'Engineer Tel Aviv'},page_size=1,page=2)
        self.assertNotEqual(rows.rows[0]['source_key'],second.rows[0]['source_key'])
        self.assertEqual(load_snapshot(self.path,filters={'location':UNKNOWN}).filtered_listings,1)
        self.assertEqual(load_snapshot(self.path,filters={'location':'Warsaw'}).filtered_listings,1)
        self.assertEqual(load_snapshot(self.path,filters={'source':'Public reference'}).filtered_listings,2)
        self.assertEqual(load_snapshot(self.path,filters={'text':"%' OR 1=1 --"}).filtered_listings,0)
        with self.assertRaises(ValueError):load_snapshot(self.path,sort=('l.title;DROP TABLE listings',True))
    def test_scope_only_exact_link_no_geo_filter(self):
        c=self.s.db
        c.executescript("""CREATE TABLE company_catalog(company_key TEXT PRIMARY KEY,israel_status TEXT,evidence_kind TEXT);
            CREATE TABLE company_listing_scope(source_key TEXT,listing_id TEXT,company_key TEXT,
            PRIMARY KEY(source_key,listing_id,company_key));""")
        c.executemany("INSERT INTO company_catalog VALUES(?,?,?)",[('verified','verified','provider_hq_il'),('candidate','candidate','provider_open_il_jobs'),('held','held','unreviewed')])
        c.executemany("INSERT INTO company_listing_scope VALUES(?,?,?)",[('a','2','verified'),('a','1','candidate'),('b','4','held')]);c.commit()
        scoped=load_snapshot(self.path,scope=SCOPE_VERIFIED)
        self.assertTrue(scoped.scope_available);self.assertEqual(scoped.filtered_listings,2)
        self.assertEqual({r['location'] for r in scoped.rows},{'Warsaw, PL','Tel Aviv, IL'});self.assertEqual({r['scope_status'] for r in scoped.rows},{'Israel operation verified','Hiring in Israel (provider)'})
        all_rows=load_snapshot(self.path,scope=SCOPE_ALL)
        self.assertEqual(all_rows.filtered_listings,5)
        held=load_snapshot(self.path,scope=SCOPE_UNKNOWN)
        self.assertEqual(held.filtered_listings,3)
        self.assertEqual({r['scope_status'] for r in held.rows},{'Company held','Unclassified'})
    def test_scope_unavailable_defaults_all(self):
        p=load_snapshot(self.path,scope=SCOPE_VERIFIED)
        self.assertFalse(p.scope_available);self.assertEqual(p.scope_applied,SCOPE_ALL);self.assertEqual(p.filtered_listings,5)
    def test_large_database_bounded_pages(self):
        c=self.s.db;n=10001
        c.executemany("INSERT INTO jobs VALUES(?,?)",((f'bulk{i}',4000+i) for i in range(n)))
        run=c.execute("SELECT id FROM runs WHERE source_key='a' LIMIT 1").fetchone()[0]
        c.executemany("INSERT INTO listings(source_key,listing_id,job_id,employer,title,url,canonical_url,location,employer_key,requisition_id,description,raw_json,first_seen,last_seen,last_run,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (('a',f'bulk{i}',f'bulk{i}',f'Employer {i%100}',f'Job {i:05d}',f'https://example.com/jobs/b{i}',f'https://example.com/jobs/b{i}',
              'Overseas','','','','{}',4000+i,4000+i,run,'open') for i in range(n)));c.commit()
        first=load_snapshot(self.path,page_size=200)
        last=load_snapshot(self.path,page_size=200,page=999)
        self.assertEqual(first.filtered_listings,n+5);self.assertEqual(first.filtered_unique,n+4)
        self.assertEqual(len(first.rows),200);self.assertEqual(len(last.rows),(n+5)%200)
        self.assertEqual(last.page,last.pages)
        self.assertEqual(first.rows[0]['listing_id'],f'bulk{n-1}')
        a=load_snapshot(self.path,filters={'location':'Overseas'},sort=('title',False),page_size=100,page=2)
        self.assertEqual(a.filtered_listings,n);self.assertEqual(len(a.rows),100);self.assertEqual(a.rows[0]['title'],'Job 00100')


    def test_company_and_collection_progress_bounded(self):
        c=self.s.db
        c.executescript("""CREATE TABLE company_catalog(company_key TEXT PRIMARY KEY,name TEXT,domain TEXT,israel_status TEXT,evidence_kind TEXT,advertised_jobs INTEGER,updated_at REAL);
            CREATE TABLE company_listing_scope(source_key TEXT,listing_id TEXT,company_key TEXT);
            CREATE TABLE company_collections(collection_key TEXT PRIMARY KEY,kind TEXT,status TEXT,received INTEGER,advertised_total INTEGER,next_offset INTEGER,updated_at REAL,reason TEXT);
            CREATE TABLE company_bulk_queue(group_key TEXT PRIMARY KEY,status TEXT,slugs_json TEXT);""")
        c.executemany("INSERT INTO company_catalog VALUES(?,?,?,?,?,?,?)",((f'c{i}',f'Company {i:03d}','example.com','verified' if i%2 else 'candidate','provider_hq_il' if i%2 else 'provider_open_il_jobs',i,5000+i) for i in range(401)))
        c.executemany("INSERT INTO company_collections VALUES(?,?,?,?,?,?,?,?)",[('hiring_il','hiring_il','partial',300,4502,300,8000,''),('hq_il','hq_il','complete',69,69,None,8001,''),('group-a','jobs','partial',100,350,100,8002,'')]);c.executemany("INSERT INTO company_bulk_queue VALUES(?,?,?)",[('g1','running','[]'),('g2','queued','[]'),('g3','held','[]')]);c.commit()
        a=load_snapshot(self.path,company_page=2,page_size=200)
        self.assertEqual(a.catalogue_summary['companies'],401)
        self.assertEqual(a.catalogue_summary['verified'],200);self.assertEqual(a.catalogue_summary['hiring'],201)
        self.assertEqual(a.catalogue_summary['provider_advertised_jobs'],sum(range(401)));self.assertEqual(a.catalogue_summary['scoped_unique_jobs'],0)
        self.assertEqual(a.company_page,2);self.assertEqual(a.company_pages,3);self.assertEqual(len(a.company_rows),200)
        self.assertEqual(a.company_rows[0]['name'],'Company 200')
        self.assertEqual(a.catalogue_summary['discovery'][0]['received'],300)
        self.assertEqual(a.catalogue_summary['bulk'],{'groups':1,'received':100,'complete':0,'partial':1,'held':0,'advertised':350})
        self.assertEqual(len(a.collection_rows),3);self.assertEqual(a.catalogue_summary['queue'],{'held':1,'queued':1,'running':1})


    def test_exact_il_endpoint_only(self):
        base='https://freehire.me/api/v1/jobs/search?countries=IL&limit=100&offset=100&sort=created_at&order=asc'
        self.assertEqual(exact_il_endpoint(base,100),1)
        for _,suffix in IL_PARTITIONS:
            self.assertEqual(exact_il_endpoint(base+suffix,100,partition_key(suffix)),1)
            self.assertEqual(exact_il_endpoint(base+suffix,100,'freehire_il_location'),0)
            self.assertEqual(exact_il_endpoint(base+suffix,100,'israel_partition:'+'f'*24),0)
        self.assertEqual(exact_il_endpoint(base+'&source=greenhouse',100,partition_key('&source=greenhouse')),0)
        self.assertEqual(exact_il_endpoint(base+'&source=jobgether&role=developer',100,partition_key('&source=jobgether&role=developer')),0)
        self.assertEqual(exact_il_endpoint(base+'&source_exclude=jobgether&source_exclude=comeet&source_exclude=linkedin',100,partition_key('&source_exclude=jobgether&source_exclude=comeet&source_exclude=linkedin')),0)
        for url,offset in ((base,0),(base.replace('countries=IL','countries=US'),100),(base+'&company_slug=foo',100),(base.replace('100&sort','101&sort'),101),(base.replace('offset=100','offset=0100'),100)):
            self.assertEqual(exact_il_endpoint(url,offset),0)
    def test_default_israel_requires_new_trusted_scope_not_old_labels(self):
        # Old location labels including Israel/[IL] are archived, even if plausible.
        self.s.db.execute("UPDATE listings SET location='Tel Aviv [IL]' WHERE source_key='a' AND listing_id='1'");self.s.db.commit()
        israel=load_snapshot(self.path,geo=GEO_ISRAEL)
        self.assertEqual(israel.filtered_listings,0);self.assertEqual(israel.geo_counts['archive']['listings'],5)
        self.assertFalse(israel.geo_available)
        archive=load_snapshot(self.path,geo=GEO_ARCHIVE)
        self.assertEqual(archive.filtered_listings,5);self.assertEqual(archive.rows[0]['geo_status'],'Prior worldwide / unclassified archive')
    def test_exact_israel_location_multi_remote_and_conflicts(self):
        c=self.s.db
        src={'key':'freehire_il_location','label':'Exact IL provider','kind':'aggregator','authoritative_snapshot':False}
        input_rows=(Listing('local','New','Local','https://example.org/local','Tel Aviv [IL]'),
                    Listing('multi','New','Multi','https://example.org/multi','Tel Aviv or Berlin [DE, IL]'),
                    Listing('remote','New','Remote','https://example.org/remote','Remote [IL]'),
                    Listing('illinois','US Company','Chicago','https://example.org/chicago','Chicago, IL [IL]'),
                    Listing('foreign','US Company','US','https://example.org/us','USA [US]'),
                    Listing('bad-receipt','New','Unbound','https://example.org/unbound','Israel [IL]'))
        self.s.ingest(src,Inventory(input_rows,False,6),now=5000)
        c.executescript("""CREATE TABLE live_attempts(id TEXT PRIMARY KEY,source_key TEXT,endpoint TEXT,state TEXT,http_status INTEGER,terminal_at REAL,body_sha256 TEXT);
            CREATE TABLE israel_pages(scope_key TEXT,offset INTEGER,receipt_id TEXT,endpoint TEXT);
            CREATE TABLE israel_page_items(scope_key TEXT,item_id TEXT,offset INTEGER);
            CREATE TABLE israel_collections(scope_key TEXT,status TEXT,next_offset INTEGER,advertised_total INTEGER,received INTEGER,reason TEXT,updated_at REAL);
            CREATE TABLE israel_listing_scope(source_key TEXT,listing_id TEXT,country_code TEXT,location_kind TEXT,receipt_id TEXT,geography_json TEXT,PRIMARY KEY(source_key,listing_id));""")
        endpoint='https://freehire.me/api/v1/jobs/search?countries=IL&limit=100&offset=0&sort=created_at&order=asc'
        c.execute("INSERT INTO live_attempts VALUES('actual','freehire_global',?,'received',200,5001,?)",(endpoint,'a'*64,))
        c.execute("INSERT INTO live_attempts VALUES('failed','freehire_global',?,'held',403,5001,?)",(endpoint,'b'*64,))
        c.execute("INSERT INTO israel_pages VALUES('freehire_il_location',0,'actual',?)",(endpoint,))
        c.executemany("INSERT INTO israel_page_items VALUES('freehire_il_location',?,0)",((x.listing_id,) for x in input_rows))
        c.execute("INSERT INTO israel_collections VALUES('freehire_il_location','partial',100,500,5,'',5001)")
        suffix='&source=linkedin'; partition=partition_key(suffix); pe=il_base(0)+suffix
        c.execute("INSERT INTO live_attempts VALUES('partition','freehire_global',?,'received',200,5002,?)",(pe,'c'*64))
        c.execute("INSERT INTO israel_pages VALUES(?,0,'partition',?)",(partition,pe))
        c.execute("INSERT INTO israel_page_items VALUES(?,'multi',0)",(partition,))
        c.execute("INSERT INTO israel_collections VALUES(?,'partial',100,200,1,'',5002)",(partition,))
        c.executemany("INSERT INTO israel_listing_scope VALUES(?,?,?,?,?,?)",[
            ('freehire_il_location','local','IL','local_address','actual','{}'),('freehire_il_location','multi','IL','multi_country','partition','{}'),
            ('freehire_il_location','remote','IL','remote_eligible','actual','{}'),('freehire_il_location','illinois','IL','ambiguous','actual','{}'),
            ('freehire_il_location','foreign','IL','foreign_only','actual','{}'),('freehire_il_location','bad-receipt','IL','local_address','failed','{}')]);c.commit()
        a=load_snapshot(self.path,geo=GEO_ISRAEL)
        self.assertEqual({r['listing_id'] for r in a.rows},{'local','multi'})
        self.assertEqual(a.geo_counts['israel']['unique_jobs'],2)
        self.assertEqual(a.geo_counts['remote']['unique_jobs'],1)
        self.assertEqual(a.geo_counts['uncertain']['unique_jobs'],3)
        self.assertEqual(a.geo_counts['archive']['listings'],5);self.assertEqual(a.israel_collection['received'],5);self.assertEqual(a.israel_partitions[0]['partition_label'],'LinkedIn');self.assertEqual(a.israel_partitions[0]['received'],1);self.assertEqual(a.israel_collection['status'],'partial')
        self.assertEqual([r['listing_id'] for r in load_snapshot(self.path,geo=GEO_REMOTE).rows],['remote'])
        held=load_snapshot(self.path,geo=GEO_UNKNOWN)
        self.assertEqual({r['listing_id'] for r in held.rows},{'illinois','foreign','bad-receipt'})
        self.assertEqual(load_snapshot(self.path,geo=GEO_ALL).filtered_listings,11)

if __name__=='__main__':unittest.main()
