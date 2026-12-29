from pathlib import Path
import hashlib
import tempfile
import unittest
from career_filters import title_matches,experience_decision
from aggregator import Store,Listing,Inventory
from dashboard import load_snapshot,il_base,GEO_ISRAEL,GEO_ALL


class CareerRuleTest(unittest.TestCase):
    def test_title_whole_words_and_hebrew(self):
        for title in ("Software Engineer", "Principal Engineer", "Developers - Full Stack",
                      "Senior Programmer", "Engineering Graduate", "Graduate Software Engineering",
                      "מהנדס/ת תוכנה", "מפתחת Backend", "מתכנתים", "מפתח Full Stack"):
            with self.subTest(title=title):
                self.assertTrue(title_matches(title))
        for title in ("Business Development Manager", "Development", "Reengineering", "Engineerish",
                      "Program Manager", "Recruiter", "מכירות", "Product Designer"):
            with self.subTest(title=title):
                self.assertFalse(title_matches(title))

    def test_explicit_minimum_above_two_excluded(self):
        for desc in ("3+ years of experience required", "Requires 4–6 years of relevant experience",
                     "Requirements:\n• 5 years of experience with Python",
                     "You have three years of software development experience.",
                     "More than 2 years of experience required.",
                     "3.5 years of professional experience.",
                     "3 שנות ניסיון חובה", "נדרש ניסיון של 4 שנים"):
            with self.subTest(desc=desc):
                self.assertFalse(experience_decision("Junior Engineer",desc).eligible)
        self.assertFalse(experience_decision("Engineer (3+ years)","").eligible)

    def test_0_2_year_ranges_and_title(self):
        for desc, label in (
            ("0–2 years of experience", "0–2 years range"),
            ("1-3 years of professional experience.", "0–1 year minimum"),
            ("1-2 שנות ניסיון חובה", "0–2 years range"),
            ("2+ years working with Python", "Stretch · 2 years required"),
            ("At least two years of experience", "Stretch · 2 years required"),
            ("* Minimum 2 years of experience as Fullstack developer", "Stretch · 2 years required"),
            ("* **2+ years** of experience in firmware", "Stretch · 2 years required"),
            ("Preferred qualifications:\nMinimum 5 years of experience", "Preferred experience only"),
            ("2+ years of C++ required and 5+ years of Python preferred", "Stretch · 2 years required"),
            ("3+ years of Python preferred and 2+ years of C++ required", "Stretch · 2 years required"),
        ):
            with self.subTest(desc=desc):
                d=experience_decision("Junior Engineer",desc)
                self.assertTrue(d.eligible)
                self.assertEqual(d.label,label)
                self.assertEqual(d.stretch,label.startswith("Stretch"))
        self.assertTrue(experience_decision("Software Engineer (C#/.NET) 1-3 Years","").eligible)
        self.assertFalse(experience_decision("Junior Engineer","2+ years of Python experience and 5+ years of C++ experience required").eligible)
        self.assertFalse(experience_decision("Junior Engineer","Required\n5+ years of experience developing large-scale projects within development teams").eligible)
        alternative="* M.Sc. in Electrical Engineering; alternatively, at least 2 years of experience in embedded programming."
        decision=experience_decision("Engineer",alternative)
        self.assertTrue(decision.stretch)
        self.assertEqual(decision.reason,alternative)

    def test_preferred_alternative_and_unrelated_years(self):
        for desc in ("At least 3 years of experience preferred.",
                     "Preferred qualifications:\n5+ years of experience.",
                     "3+ years of experience is a plus.",
                     "3+ years of experience not required.",
                     "3 שנות ניסיון יתרון",
                     "Our company has 10 years of experience serving customers.",
                     "Established 15 years ago.",
                     "A 5-year warranty is included.",
                     "Bachelor's degree or 5+ years of equivalent experience.",
                     "3+ years of experience or 1 year of experience with a degree.",
                     "Up to 3 years of experience.",
                     "3+ years experience preferred, 2+ years experience required"):
            with self.subTest(desc=desc):
                self.assertTrue(experience_decision("Engineer",desc).eligible)

    def test_mandatory_wins_when_preferred_is_separate(self):
        d=experience_decision("Junior Developer","Required qualifications:\n3+ years experience\nPreferred qualifications:\n5 years experience")
        self.assertFalse(d.eligible)
        self.assertFalse(experience_decision("Developer","2 years of Python experience preferred; 4+ years of software development experience required").eligible)
    def test_unknown_kept_and_distinguished(self):
        self.assertTrue(experience_decision("Engineer","").unknown)
        self.assertTrue(experience_decision("Junior Engineer","").unknown)
        self.assertIn("Entry-level title",experience_decision("Junior Engineer","").label)
        self.assertIn("Senior title",experience_decision("Senior Engineer","").label)
        self.assertTrue(experience_decision("Senior Engineer","").eligible)
        self.assertEqual(experience_decision("Developer","Create delightful interfaces.").label,"No years stated")
        self.assertEqual(experience_decision("Developer","No prior experience required.").label,"No experience required")


class CareerViewTest(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.path=Path(t.name)/"jobs.sqlite3";store=Store(self.path)
        data=(
            ("a","Engineer","1-2 years experience required","local_address"),
            ("b","Developer","4+ years of experience required","local_address"),
            ("c","Programmer","","local_address"),
            ("d","Designer","No prior experience required","local_address"),
            ("e","Junior Engineer","5+ years required experience","multi_country"),
            ("f","Engineer","", "remote_eligible"),
            ("g","Engineer","", "ambiguous"),
            ("h","Senior Engineer","", "local_address"),
            ("i","Engineer","3 years of experience preferred","local_address"),
            ("j","Engineer","1-2 years experience required","local_address"),
        )
        rows=[Listing(i,"Example",t,"https://example.com/"+i,"Israel [IL]",description=d) for i,t,d,g in data]
        store.ingest({"key":"freehire_il_location","label":"IL source","kind":"aggregator","authoritative_snapshot":False},
                     Inventory(tuple(rows),False,len(rows)),now=5000)
        store.ingest({"key":"archive","label":"Archive","kind":"aggregator","authoritative_snapshot":False},
                    Inventory((Listing("archive","Example","Engineer","https://example.com/archive","Tel Aviv [IL]",description=""),),False,1),now=5001)
        c=store.db
        c.executescript("""CREATE TABLE live_attempts(id TEXT PRIMARY KEY,source_key TEXT,endpoint TEXT,state TEXT,http_status INTEGER,terminal_at REAL,body_sha256 TEXT);
            CREATE TABLE israel_pages(scope_key TEXT,offset INTEGER,receipt_id TEXT,endpoint TEXT);
            CREATE TABLE israel_page_items(scope_key TEXT,item_id TEXT,offset INTEGER);
            CREATE TABLE israel_collections(scope_key TEXT,status TEXT,next_offset INTEGER,advertised_total INTEGER,received INTEGER,reason TEXT,updated_at REAL);
            CREATE TABLE israel_listing_scope(source_key TEXT,listing_id TEXT,country_code TEXT,location_kind TEXT,receipt_id TEXT,geography_json TEXT,PRIMARY KEY(source_key,listing_id));""")
        ep=il_base(0)
        c.execute("INSERT INTO live_attempts VALUES('actual','freehire_global',?,'received',200,5001,?)",(ep,'a'*64))
        c.execute("INSERT INTO israel_pages VALUES('freehire_il_location',0,'actual',?)",(ep,))
        c.execute("INSERT INTO israel_collections VALUES('freehire_il_location','partial',100,500,10,'',5001)")
        c.executemany("INSERT INTO israel_page_items VALUES('freehire_il_location',?,0)",((i,) for i,t,d,g in data))
        c.executemany("INSERT INTO israel_listing_scope VALUES('freehire_il_location',?,'IL',?,'actual','{}')",((i,g) for i,t,d,g in data))
        c.commit();store.close()
    def test_balanced_uses_title_hints_and_preserves_baseline(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany('UPDATE listings SET title=?, description=? WHERE listing_id=?', (
                ('Backend Intern', '', 'a'),
                ('Malware Researcher', '', 'b'),
                ('QA Automation', '', 'c'),
                ('Software Engineer (C#/.NET) 1-3 Years', '', 'd'),
                ('Junior Embedded Firmware Engineer', '', 'e'),
                ('Senior C++ Developer', '', 'h'),
                ('Backend Engineer - Night Shift', '', 'i'),
                ('Network Security Engineer', 'At least 2 years of experience', 'j'),
            ))
            db.commit()
        before=hashlib.sha256(self.path.read_bytes()).digest()
        result=load_snapshot(self.path,balanced=True)
        self.assertEqual(result.filtered_unique,5)
        stretch=load_snapshot(self.path,stretch=True)
        self.assertEqual(stretch.filtered_unique,1)
        self.assertEqual(stretch.rows[0]['experience_reason'],'At least 2 years of experience')
        self.assertEqual(result.career_counts['entry_hints'],2)
        self.assertEqual(result.career_counts['coding_review'],0)
        self.assertEqual(result.career_counts['matching_unknown'],5)
        self.assertTrue(all(row['experience_status']=='Unknown' for row in result.rows))
        self.assertEqual(load_snapshot(self.path,balanced=True,filters={'text':'Malware'}).filtered_unique,1)
        self.assertEqual(load_snapshot(self.path,career_filters=(True,True)).filtered_unique,5)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(),before)

    def test_both_filters_exact_scope_and_counts_no_changes(self):
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        a=load_snapshot(self.path,geo=GEO_ALL,career_filters=(True,True),page_size=2)
        self.assertEqual(a.geo_applied,GEO_ISRAEL)
        self.assertEqual(a.filtered_unique,5);self.assertEqual(a.pages,3);self.assertEqual(len(a.rows),2)
        self.assertEqual(a.career_counts['base'],8)
        self.assertEqual(a.career_counts['title_only'],7)
        self.assertEqual(a.career_counts['experience_only'],6)
        self.assertEqual(a.career_counts['both'],5)
        self.assertEqual(a.career_counts['matching_unknown'],2)
        self.assertEqual(a.career_counts['matching_known_0_2'],2)
        self.assertTrue(all('experience_reason' in r for r in a.rows))
        self.assertEqual(load_snapshot(self.path,career_filters=(True,False)).filtered_unique,7)
        self.assertEqual(load_snapshot(self.path,career_filters=(False,True)).filtered_unique,6)
        self.assertEqual(load_snapshot(self.path,career_filters=(False,False)).filtered_unique,8)
        sorted_view=load_snapshot(self.path,career_filters=(True,True),sort=('experience_status',False))
        self.assertEqual({r['listing_id'] for r in sorted_view.rows},{'a','c','h','i','j'})
        self.assertEqual(load_snapshot(self.path,career_filters=(True,True),filters={'text':'Programmer'}).filtered_unique,1)
        self.assertEqual(load_snapshot(self.path,geo=GEO_ALL).filtered_listings,11)
        self.assertEqual(before,hashlib.sha256(self.path.read_bytes()).hexdigest())


if __name__=="__main__":
    unittest.main()

