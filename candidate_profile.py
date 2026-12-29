"""Local-only profile; the bundled example is fictional."""
import json
from pathlib import Path
ROOT=Path(__file__).resolve().parent
EXAMPLE=ROOT/"candidate_profile.example.json"
LOCAL=ROOT/"data"/"candidate_profile.json"
def load():
    sample=json.loads(EXAMPLE.read_text(encoding="utf-8"))
    if not LOCAL.is_file():return sample
    profile=json.loads(LOCAL.read_text(encoding="utf-8"))
    if set(profile)!=set(sample) or set(profile["facts"])!=set(sample["facts"]):raise ValueError("Invalid candidate profile keys")
    if any(not isinstance(v,str) for v in profile["facts"].values()):raise ValueError("Candidate facts must be strings")
    if type(profile["professional_months"]) is not int or profile["professional_months"]<0:raise ValueError("Invalid professional months")
    gpa=profile["gpa_out_of_100"]
    if gpa is not None and (type(gpa) not in (int,float) or not 0<=gpa<=100):raise ValueError("Invalid GPA")
    return profile
PROFILE=load()
