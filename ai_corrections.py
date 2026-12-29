"""Frozen B+V2 correction rules, copied from validated local experiment."""
import re
from career_filters import experience_decision, clean

def tidy(s):return ' '.join(clean(s).casefold().split())
def compatible_degree(quote):
    q=tidy(quote)
    return bool(re.search(r"\b(?:b\.?\s*sc\.?|b\.?\s*a\.?|bachelor(?:'s)?|bachelors)\b",q) and re.search(r"\b(?:computer science|cs)\b",q) and not re.search(r"\bgpa\b|grade|average|minimum score|honou?rs|(?:m\.?\s*sc|ph\.?d)\b.*\b(?:required|must|only)\b",q))
def zero_range(quote):
    return bool(re.search(r"\b0\s*[-–—−]\s*2\s*(?:years?|yrs?)\b",tidy(quote)))
def correct(j,r,evidence_gate):
    v=r['verdict'];score=r['score'];why='No change';q=r.get('evidence','');barrier=r.get('barrier','');rv=r.get('model_verdict','');reason=r.get('reason','')
    if v!='review' or barrier not in ('degree','two','over_two') or not r.get('valid'):return v,score,why
    exp=experience_decision(j['title'],j['description']);text=tidy(j['description']);quote=tidy(q);fit_quote=bool(quote and quote in text and r.get('verified'))
    # Positive source-backed numeric experience barrier, not a guessed threshold.
    # Don't override explicit alternatives suggesting fresh graduate/project acceptance.
    alternatives=bool(re.search(r"fresh graduates? (?:are )?(?:welcome|accepted|encouraged)|(?:or|alternatively) (?:substantial )?(?:personal|academic|university|student) projects?|(?:or|alternatively) (?:an )?internship",text))
    if barrier in ('two','over_two') and rv in ('reject','stretch') and not alternatives:
        if not exp.eligible and fit_quote and quote in tidy(exp.reason):return 'reject',0,'Verified mandatory >2 years: '+exp.reason
        if exp.stretch and not exp.unknown:return 'stretch',min(59,r.get('uncapped',score)), 'Verified minimum exactly 2 years: '+exp.reason
    # Only promote a model that itself expressed Fit and gave positive source evidence.
    # No automatic promotion when a distinct skill/tenure/GPA requirement is unknown.
    source_gate=evidence_gate(j)
    if rv!='fit' or not fit_quote or source_gate is not None or not exp.eligible or exp.stretch:return v,score,why
    if re.search(r"\bgpa\b|grade point average|minimum (?:grade|average)|\b(?:honours|honors) degree\b",text):return v,score,why
    if re.search(r"\b(?:lacks?|does not meet|not meet|not satisfy|missing|unverified|uncertain|unclear|unknown|insufficient)\b|material gap",reason,re.I):return v,score,why
    if r.get('requirements',0)<3:return v,score,why
    # Year ranges of 1-2 or 1-3 are not 0 years. Never infer that absence = eligibility.
    no_years=exp.label in ('No years stated','Entry-level title','No experience required','Preferred experience only','Senior title; no years stated')
    if barrier=='degree' and compatible_degree(q) and no_years:
        return 'fit',min(100,r.get('uncapped',score)), 'B model explicitly assessed Fit; exact B.Sc. CS qualification is satisfied. '+q
    if barrier in ('two','over_two') and zero_range(q) and exp.label=='0–2 years range':
        # Refuse if any other numeric nonzero experience minimum appears.
        nums=list(re.finditer(r"\b([1-9]\d*)\s*(?:\+|\s*[-–—]\s*\d+)?\s*(?:years?|yrs?)\b",text))
        if nums:return v,score,why
        return 'fit',min(100,r.get('uncapped',score)), 'B model assessed Fit; exact 0–2 range has minimum zero. '+q
    return v,score,why

def req_evidence(job,quote):
    """Return source line if it quotes direct qualifications and not an optional section."""
    target=tidy(quote);section=''
    if not target:return ''
    for raw in job['description'].splitlines():
        line=tidy(raw).strip(' *#_:-')
        if not line:continue
        if re.fullmatch(r'(?:preferred (?:qualifications|requirements)|advantages?|nice to have|bonus|optional|יתרונות?)[: ]*',line):
            section='optional';continue
        if re.fullmatch(r'(?:minimum qualifications|key requirements(?: & qualifications)?|job requirements|requirements(?: & qualifications)?|qualifications|what you bring|what you need|what we(?: are|.re) looking for|what will you need|your qualifications|must have|דרישות(?: התפקיד)?|תנאי סף)[: ]*',line):
            section='required';continue
        if target in line or (len(line)>15 and line in target):
            if section=='optional':return ''
            if re.search(r'\b(?:not required|not mandatory|optional|nice to have)\b|לא חובה',line):return ''
            # Direct credentials and experience bullets are requirement-shaped even
            # if the job board stripped headings. Do not infer from company tenure.
            direct=bool(re.match(r"(?:min(?:imum)?\s+|at least\s+|education\s*:\s*)?(?:\d+\s*(?:[+–—-]|years?)|b\.?\s*sc|bachelor|m\.?\s*sc|master|ph\.?d|ניסיון)",line))
            if section=='required' or re.search(r'\b(?:must|required|mandatory|minimum)\b|חובה|נדרש',line) or direct:return raw.strip()
    return ''
def correction(j,b,prev):
    v=prev['verdict'];score=prev['score'];why=prev['reason']
    # Keep the first audit's positive outcomes; inspect only remaining reviews
    # for explicit exclusions that the model independently identified.
    if v!='review' or b.get('model_verdict')!='reject' or not b.get('valid'):return v,score,why
    barrier=b.get('barrier');q=b.get('evidence','');text=tidy(j['description']);quote=tidy(q)
    if not quote or quote not in text or not b.get('verified'):return v,score,why
    line=req_evidence(j,q);l=tidy(line)
    # Hebrew language shift mandate, explicit work context, not mere coverage description.
    if barrier=='shift' and re.search(r'משמרות',quote) and re.search(r'(?:התפקיד כולל|עבודה|נדרש|נדרשת|זמינות)',quote) and not re.search(r'יתרון|לא חובה|ללא משמרות|אין משמרות',quote):
        return 'reject',0,'Explicit shift-work requirement: '+q
    if not line:return v,score,why
    if barrier=='degree':
        if re.search(r'\b(?:preferred|advantage|equivalent|related field|alternative(?:ly)?|or equivalent)\b|יתרון|תואר מקביל|תחום דומה',l):return v,score,why
        # Don't exclude if a separately stated alternative degree/experience path may be available.
        if re.search(r'\balternatively\b|\bor equivalent\b|\bor (?:relevant |equivalent )?(?:experience|work experience|professional experience)\b|לחלופין',text):return v,score,why
        bachelor=bool(re.search(r"\b(?:b\.?\s*sc|bachelor(?:'s)?|bachelors)\b",l))
        advanced=bool(re.search(r"\b(?:m\.?\s*sc|master(?:'s)?|masters|ph\.?d)\b",l))
        cs=bool(re.search(r"\b(?:computer science|cs|software engineering)\b|מדעי המחשב",l))
        other=bool(re.search(r"\b(?:mechanical|electrical|electronics|civil|chemical|physics|mathematics)\b|הנדסת חשמל",l))
        if advanced and not bachelor:return 'reject',0,'Required advanced degree; B.Sc. only: '+line
        if bachelor and other and not cs:return 'reject',0,'Explicit degree discipline excludes CS: '+line
    if barrier in ('two','over_two'):
        # Analyze the experience requirement itself. A preferred skill in parentheses,
        # or preference for more years, does not make the minimum optional.
        part=re.sub(r'\([^)]*\)','',l)
        part=re.split(r'[,;]\s*(?:more|additional|extra|higher)\s+years',part,maxsplit=1)[0]
        if re.search(r'\b(?:preferred|advantage|optional|bonus|nice to have|up to|at most|less than)\b|יתרון',part):return v,score,why
        m=re.match(r'^(?:[* -]*)(?:minimum\s+|at least\s+)?(\d{1,2})\s*(?:\+|[-–—]\s*\d+)?\s*(?:years?|yrs?)\b',part)
        if not m or not re.search(r'\bexperience\b|\bworking\b|\bdevelopment\b',part):return v,score,why
        if re.search(r'\b(?:fresh graduates? (?:are )?(?:welcome|accepted|encouraged)|no experience required|or (?:substantial )?(?:academic|personal|university) projects?)\b',text):return v,score,why
        minimum=int(m.group(1))
        if minimum>2:return 'reject',0,'Source-backed mandatory years minimum: '+line
        if minimum==2:return 'stretch',min(59,b.get('uncapped',score)),'Source-backed minimum exactly two years: '+line
    return v,score,why
