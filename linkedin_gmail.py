"""Optional Gmail read-only pull. Nothing sends, modifies, traverses links or stores raw mail."""
import argparse,json,os,sqlite3,time
from contextlib import closing
from threading import Thread
from pathlib import Path
import linkedin_alerts as intake
from aggregator import DEFAULT_DB

SCOPE="https://www.googleapis.com/auth/gmail.readonly"
def roots():
    return Path(os.environ.get("LOCALAPPDATA",Path.home()/".local"/"share"))/"JobAggregator"/"gmail-alerts"
def service(*,authorize=False,client=None):
    # Optional imports: deterministic import works without Google packages.
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    folder=roots();token=folder/"token.json"
    updated=False
    if authorize:
        if client is None or not client.is_file():raise ValueError("Provide existing desktop OAuth client JSON")
        if token.exists():raise ValueError("Existing token; remove it manually if reauthorization is needed")
        updated=True
        creds=InstalledAppFlow.from_client_secrets_file(str(client),[SCOPE]).run_local_server(port=0)
    elif token.is_file():
        creds=Credentials.from_authorized_user_file(str(token),[SCOPE])
        if not creds.valid:
            if not creds.refresh_token:raise ValueError("Authorization required")
            creds.refresh(Request())
            updated=True
    else:raise ValueError("No local Gmail authorization. Setup required.")
    if set(creds.scopes or [])!={SCOPE}:raise ValueError("Unexpected OAuth scope")
    if updated:
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        # Use user-profile local storage and inherited private Windows ACL; never repository or logs.
        tmp=token.with_suffix(".tmp")
        with os.fdopen(os.open(tmp,os.O_CREAT|os.O_WRONLY|os.O_TRUNC,0o600),"w",encoding="utf-8") as f:f.write(creds.to_json())
        os.replace(tmp,token)
    return build("gmail","v1",credentials=creds,cache_discovery=False)
def pull(api,db):
    query="newer_than:14d {"+ " ".join("from:"+x for x in sorted(intake.SENDERS)) + "}"
    ids=api.users().messages().list(userId="me",q=query,maxResults=100).execute().get("messages",[])
    count={"messages":0,"accepted":0,"new":0,"repeat":0,"rejected":0,"skipped":0}
    for m in ids:
        enc=api.users().messages().get(userId="me",id=m["id"],format="raw").execute().get("raw","")
        try:
            raw=intake.decode_raw(enc.encode("ascii"))
            result=intake.import_eml(db,raw,"local_gmail")
        except (ValueError,UnicodeError):
            count["skipped"]+=1
            continue
        if result.get("reason"):
            count["skipped"]+=1
            continue
        count["messages"]+=1
        for key in ("accepted","new","repeat","rejected"):count[key]+=result[key]
    return count
POLL_SECONDS=1800
SETTING_SCHEMA='''CREATE TABLE IF NOT EXISTS linkedin_gmail_schedule(
    id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    due REAL,status TEXT NOT NULL);'''
def schedule_state(path):
    p=Path(path)
    if not p.is_file():return {"enabled":0,"due":None,"status":"Off - OAuth setup required"}
    with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        db.row_factory=sqlite3.Row
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='linkedin_gmail_schedule'").fetchone():
            row=db.execute("SELECT enabled,due,status FROM linkedin_gmail_schedule WHERE id=1").fetchone()
            if row:return dict(row)
    return {"enabled":0,"due":None,"status":"Off - enable after OAuth"}

class GmailSchedule:
    def __init__(self,path,worker=None,clock=time.time,authorized=None):
        self.path=path;self.worker=worker or (lambda path:pull(service(),path));self.clock=clock
        self.authorized=authorized or (lambda:(roots()/"token.json").is_file())
        self.busy=False
    def configure(self,enabled):
        if enabled and not self.authorized():raise ValueError("Local Gmail OAuth setup required")
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            db.executescript(SETTING_SCHEMA)
            with db:
                db.execute('''INSERT INTO linkedin_gmail_schedule VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE
                    SET enabled=excluded.enabled,due=excluded.due,status=excluded.status''',
                    (int(enabled),self.clock() if enabled else None,"Waiting" if enabled else "Off"))
    def start(self):
        if self.busy:return False
        state=schedule_state(self.path)
        if not state["enabled"] or state["due"] is None or state["due"]>self.clock():return False
        if not self.authorized():
            self.configure(False);return False
        # Claim the future slot atomically, so another UI instance won't repeat it.
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            with db:
                n=db.execute("UPDATE linkedin_gmail_schedule SET due=?,status='Reading Gmail alerts' WHERE id=1 AND enabled=1 AND due<=?",
                    (self.clock()+POLL_SECONDS,self.clock())).rowcount
        if not n:return False
        self.busy=True
        def run():
            try:
                result=self.worker(self.path);status=f"Read {result['messages']} authenticated messages; {result['new']} new leads, {result['repeat']} repeated observations"
            except Exception as exc:status="Poll failed ("+type(exc).__name__+"); retry next interval"
            try:
                with closing(sqlite3.connect(self.path,timeout=5)) as db:
                    with db:db.execute("UPDATE linkedin_gmail_schedule SET status=? WHERE id=1 AND enabled=1",(status,))
            finally:self.busy=False
        Thread(target=run,name="Local Gmail alert intake",daemon=True).start();return True

def cli():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,default=DEFAULT_DB)
    p.add_argument("--authorize",type=Path,help="Explicit one-time authorization with your existing desktop OAuth client")
    args=p.parse_args()
    api=service(authorize=args.authorize is not None,client=args.authorize)
    if args.authorize:print("Authorized read-only Gmail. No messages fetched.")
    else:print(json.dumps(pull(api,args.db)))
if __name__=="__main__":cli()

