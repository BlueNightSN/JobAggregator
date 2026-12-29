import json, sqlite3, tempfile, unittest
from contextlib import closing
from pathlib import Path
from linkedin_alerts import authenticated, job_id, import_envelope, import_eml, read_leads, extract_html, company_key, COMPANIES
from linkedin_gmail import pull,GmailSchedule,schedule_state
AUTH="mx.google.com; dkim=pass header.i=@linkedin.com header.s=abc; dmarc=pass (p=reject) header.from=linkedin.com"
SENDER="LinkedIn <jobs-noreply@linkedin.com>"
URL="https://www.linkedin.com/jobs/view/network-engineer-123456789?trk=abc"
def envelope(provider="local_gmail",company="NVIDIA",title="Network Engineer",url=URL,location="Tel Aviv, Israel"):
    return {"provider":provider,"sender":SENDER,"authentication_results":AUTH,"jobs":[{"url":url,"company":company,"title":title,"location":location}]}
class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/"jobs.sqlite3"
    def test_allowlist(self):
        self.assertEqual(len(COMPANIES),16);self.assertNotIn("hailo",COMPANIES)
        for label,key in [("Check Point Software","checkpoint"),("Elbit Systems Israel","elbit"),("Applied Materials - Israel","applied"),("Marvell Technology","marvell"),("Amazon Web Services (AWS)","aws"),("Annapurna Labs","aws")]:
            self.assertEqual(company_key(label),key)
    def test_auth_required(self):
        self.assertTrue(authenticated(SENDER,AUTH))
        for bad in ("evil.com; "+AUTH,AUTH.replace("dmarc=pass","dmarc=fail"),AUTH.replace("@linkedin.com","@evil.com")):
            self.assertFalse(authenticated(SENDER,bad))
        self.assertFalse(authenticated("attacker@example.com",AUTH))
        data=envelope();data["authentication_results"]="";self.assertEqual(import_envelope(self.db,data)["accepted"],0)
        self.assertFalse(self.db.exists())
    def test_url_validation(self):
        self.assertEqual(job_id(URL),"123456789")
        for url in ("https://linkedin.com.evil.com/jobs/view/123456789","https://www.linkedin.com@evil.com/jobs/view/123456789","http://www.linkedin.com/jobs/view/123456789","https://www.linkedin.com/redirect?url=123456789"):
            self.assertIsNone(job_id(url))
    def test_dedupe_providers_and_staging_only(self):
        self.assertEqual(import_envelope(self.db,envelope(),now=10)["new"],1)
        self.assertEqual(import_envelope(self.db,envelope("dot_gmail"),now=20)["repeat"],1)
        rows=read_leads(self.db);self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["url"],"https://www.linkedin.com/jobs/view/123456789")
        self.assertEqual(rows[0]["state"],"Unverified alert")
        self.assertEqual((rows[0]["local_gmail"],rows[0]["dot_gmail"],rows[0]["first_seen"],rows[0]["last_seen"]),(1,1,10,20))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[("linkedin_alert_leads",)])
    def test_unknown_company_and_conflict(self):
        self.assertEqual(import_envelope(self.db,envelope(company="Hailo"))["rejected"],1)
        import_envelope(self.db,envelope())
        self.assertEqual(import_envelope(self.db,envelope(company="Apple"))["rejected"],1)
        self.assertEqual(read_leads(self.db)[0]["company"],"nvidia")
    def test_missing_location_never_inferred(self):
        import_envelope(self.db,envelope(location=""))
        self.assertEqual(read_leads(self.db)[0]["location"],"")
    def test_extraction(self):
        html='<table><tr><td><a href="'+URL+'">Network Engineer</a><div>NVIDIA</div><div>Tel Aviv, Israel</div></td></tr></table>'
        # Separate heading lines not in the same card are insufficient.
        self.assertEqual(extract_html(html),[envelope()["jobs"][0]])
        self.assertEqual(extract_html('<a href="'+URL+'">Engineer</a><p>NVIDIA</p>'),[])
        self.assertEqual(extract_html(html.replace("NVIDIA","Other employer")),[])
    def test_observed_nested_comm_template(self):
        # Scrubbed structural fixture: repeated card wrappers, explicit title and company/city.
        url="https://www.linkedin.com/comm/jobs/view/4505225876/?tracking=fixture"
        def card(link,title,employer,city):
            return ('<table><tr><td><a href="'+link+'"><table><tr><td><a href="'+link+'">'
                    '<table><tr><td><a href="'+link+'">'+title+'</a></td>'
                    '<td><p>'+employer+' &middot; '+city+'</p></td></tr></table>'
                    '</a></td></tr></table></a></td></tr></table>')
        html='<table><tr><td>'+card(url,"System Software Engineer","NVIDIA","Yokneam Ilit")
        html+=card(url.replace("4505225876","4505225877"),"Network Engineer","Unrelated Inc","Paris")+'</td></tr></table>'
        rows=extract_html(html)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0],{"url":url,"title":"System Software Engineer","company":"NVIDIA","location":"Yokneam Ilit"})
        self.assertEqual(job_id(url),"4505225876")
        self.assertEqual(import_envelope(self.db,dict(envelope(),jobs=rows))["new"],1)
        self.assertEqual(read_leads(self.db)[0]["url"],"https://www.linkedin.com/jobs/view/4505225876")
        self.assertEqual(read_leads(self.db)[0]["location"],"Yokneam Ilit")
    def test_cta_and_mixed_cards_rejected(self):
        html='<table><tr><td><a href="'+URL+'">View job</a><p>NVIDIA &middot; Yokneam Ilit</p></td></tr></table>'
        self.assertEqual(extract_html(html),[])
        mixed='<table><tr><td><a href="'+URL+'">Engineer</a><a href="'+URL.replace("123456789","123456790")+'">View job</a><p>NVIDIA &middot; Yokneam Ilit</p></td></tr></table>'
        self.assertEqual(extract_html(mixed),[])
        ambiguous='<table><tr><td><a href="'+URL+'">Engineer</a><a href="'+URL+'">Researcher</a><p>NVIDIA &middot; Yokneam Ilit</p></td></tr></table>'
        self.assertEqual(extract_html(ambiguous),[])
        conflicting='<table><tr><td><a href="'+URL+'">Engineer</a><p>NVIDIA &middot; Yokneam Ilit</p></td><td><a href="'+URL+'">Other title</a><p>NVIDIA &middot; Yokneam Ilit</p></td></tr></table>'
        self.assertEqual(extract_html(conflicting),[])
    def test_scheduler_default_off_and_authorization(self):
        schedule=GmailSchedule(self.db,authorized=lambda:False)
        self.assertFalse(schedule.start())
        self.assertFalse(self.db.exists())
        with self.assertRaises(ValueError):schedule.configure(True)
        self.assertFalse(schedule_state(self.db)["enabled"])
    def test_scheduler_fixture_poll(self):
        import time
        seen=[]
        def worker(path):
            seen.append(path)
            return {"messages":1,"accepted":1,"new":1,"repeat":0}
        schedule=GmailSchedule(self.db,worker=worker,authorized=lambda:True,clock=lambda:100)
        schedule.configure(True);self.assertTrue(schedule.start())
        for _ in range(100):
            if not schedule.busy:break
            time.sleep(.01)
        self.assertEqual(seen,[self.db])
        self.assertFalse(schedule.start())
        self.assertEqual(schedule_state(self.db)["due"],1900)
        schedule.configure(False);self.assertFalse(schedule_state(self.db)["enabled"])
    def test_gmail_fixture_only(self):
        import base64
        html='<table><td><a href="'+URL+'">Network Engineer</a><div>NVIDIA</div><div>Tel Aviv, Israel</div></td></table>'
        from email.message import EmailMessage
        msg=EmailMessage();msg["From"]=SENDER;msg["Authentication-Results"]=AUTH;msg.set_content(html,subtype="html")
        raw=msg.as_bytes();encoded=base64.urlsafe_b64encode(raw).decode()
        class Api:
            def users(self):return self
            def messages(self):return self
            def list(self,**kwargs):
                self.current={"messages":[{"id":"fixture"}]};return self
            def get(self,**kwargs):
                self.current={"raw":encoded};return self
            def execute(self):return self.current
        self.assertEqual(pull(Api(),self.db)["accepted"],1)
        self.assertEqual(import_eml(self.db,raw,"dot_gmail")["accepted"],1)
        rows=read_leads(self.db);self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]["local_gmail"],rows[0]["dot_gmail"]),(1,1))
if __name__=="__main__":unittest.main()

