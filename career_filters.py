"""Deterministic, non-destructive career shortlist rules for saved job text.

No CV, model, network or inferred experience.  An unknown requirement is
intentionally kept; only clearly mandatory minimum years above two reject.
"""
from dataclasses import dataclass
from functools import lru_cache
from html import unescape
import re
import unicodedata

TITLE_WORDS = re.compile(
    r"(?<!\w)(?:engineers?|developers?|programmers?|"
    r"מהנדס(?:ת|ים|ות)?|מפתח(?:ת|ים|ות)?|מתכנת(?:ת|ים|ות)?)(?!\w)"
    r"|\bengineering\s+(?:graduate|intern|trainee)\b"
    r"|\b(?:graduate|entry[- ]level|junior|trainee)\s+(?:\w+\s+){0,3}engineering\b",
    re.I)
ENTRY_TITLE = re.compile(
    r"\b(?:junior|graduate|entry[- ]level|new[- ]grad(?:uate)?|trainee|intern(?:ship)?)\b"
    r"|(?:^|[^\w])(?:ג[׳'’]וניור|גוניור|בוגר(?:ת|ים|ות)?|מתחיל(?:ה|ים|ות)?)(?:$|[^\w])",
    re.I)
SENIOR_TITLE = re.compile(r"\b(?:senior|staff|principal|lead|director|head|architect)\b|(?:^|[^\w])(?:בכיר(?:ה|ים|ות)?|ראש\s+צוות)(?:$|[^\w])", re.I)
WORD_NUMBERS = dict(zip(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(),
    range(21)))
NUMBER = r"(?:\d{1,2}(?:\.\d+)?|" + "|".join(WORD_NUMBERS) + r")"
YEARS = r"(?:years?|yrs?\.?|שנ(?:ת|ות|ים|ה)|שנתיים)"
# Bound numeric words so e.g. 2025 is not a 25-year requirement.
YEAR_SPAN = re.compile(
    rf"(?<![\w\d.])(?P<prefix>at\s+least|(?:a\s+)?min(?:imum)?(?:\s+of)?|more\s+than|"
    rf"over|up\s+to|at\s+most|less\s+than|no\s+more\s+than|לפחות|מעל|עד|[<>]=?)?\s*"
    rf"(?P<first>{NUMBER})\s*(?P<plus>\+)?"
    rf"(?:\s*(?:[-–—−]|to|through|עד)\s*(?P<second>{NUMBER})\s*\+?)?\s*"
    rf"(?:[-–—]\s*)?{YEARS}(?!\w)", re.I)
EXPERIENCE = re.compile(r"\b(?:experience|experienced)\b|ניסיון|נסיון", re.I)
WORK_CONTEXT = re.compile(
    r"^\s*(?:of\s+)?(?:professional\s+|practical\s+|relevant\s+|hands[- ]on\s+)?"
    r"(?:working\s+(?:with|in|as)|(?:in|as)\s+(?:a[n]?\s+)?(?:[a-zA-Z][\w#+./-]*\s*){1,5}|"
    r"(?:software|firmware|hardware|backend|front[- ]?end|full[- ]?stack|engineering|development|"
    r"programming|coding|testing|automation|design|integration|production|c\+\+|python)\b)", re.I)
PREFERRED = re.compile(r"\b(?:preferred|preferably|desirable|advantage|nice[- ]to[- ]have|"
                       r"bonus|plus|ideally|a\s+plus|optional|not\s+required)\b|יתרון|עדיפות|רצוי",re.I)
MANDATORY = re.compile(r"\b(?:required|requires?|requiring|requirements?|must(?:\s+have)?|mandatory|minimum|"
                       r"essential|at\s+least|need(?:ed)?|qualifications?)\b|חובה|דרוש(?:ים|ות|ה)?|"
                       r"נדרש(?:ים|ות|ת)?|דרישות|לפחות",re.I)
PREF_HEADING = re.compile(r"^\s*(?:preferred(?:\s+(?:qualifications?|skills?|experience))?|what\s+sets\s+you\s+apart|"
                          r"bonus(?:\s+points)?|nice[- ]to[- ]haves?|"
                          r"advantages?|desirable(?:\s+skills)?|יתרונות?|עדיפות)\s*:?\s*$",re.I)
REQ_HEADING = re.compile(r"^\s*(?:job requirements?|job skills?|requirments?|about you|required(?:\s+(?:experience|skills?))?|qualifications?|must[- ]haves?|"
                         r"technical experience|what (?:you (?:bring|have|should have|need to have)|"
                         r"we(?: are|'re|’re) looking for)|(?:minimum|required|basic|essential)\s+qualifications?|"
                         r"requirements?|must[- ]have|what\s+you(?:'ll|’ll)?\s+need|"
                         r"דרישות(?:\s+התפקיד)?|חובה)\s*:?\s*$",re.I)
OTHER_HEADING = re.compile(r"^\s*(?:about(?:\s+us|\s+the\s+role)?|benefits?|responsibilities|"
                           r"what\s+we\s+offer|עלינו|תיאור\s+התפקיד|אחריות)\s*:?\s*$",re.I)
COMPANY_TENURE = re.compile(r"\b(?:our\s+(?:company|team|business|organization|firm)|"
                           r"the\s+company|we\s+have|we(?:'ve|’ve)\s+been|founded|"
                           r"established|in\s+business|since|serving\s+customers|"
                           r"years?\s+ago|anniversary)\b|החברה\s+(?:פועלת|קיימת)|"
                           r"שנות\s+פעילות|אנחנו\s+פועלים",re.I)
ALTERNATIVE = re.compile(r"\b(?:degree|diploma|education|equivalent|qualification)\b|תואר|השכלה",re.I)
ALT_JOIN = re.compile(r"\bor\b|או",re.I)
NO_EXPERIENCE = re.compile(r"\b(?:no\s+(?:prior\s+)?experience\s+(?:required|needed|necessary)|"
                          r"without\s+(?:prior\s+)?experience|zero\s+experience)\b|ללא\s+ניסיון|"
                          r"ללא\s+נסיון|אין\s+צורך\s+בניסיון",re.I)

@dataclass(frozen=True)
class Decision:
    eligible: bool
    label: str
    reason: str
    unknown: bool = False
    stretch: bool = False

def clean(text):
    text = unescape(str(text or ""))
    text = re.sub(r"<(?:br\s*/?|/?(?:li|p|div|h[1-6])(?:\s[^>]*)?)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]*>", " ", text)
    return unicodedata.normalize("NFKC", text)

def title_matches(title):
    return bool(TITLE_WORDS.search(clean(title)))

def _number(value):
    return WORD_NUMBERS[value.casefold()] if value.casefold() in WORD_NUMBERS else float(value)

def _clauses(text):
    # Keep the original line for the evidence panel. Split independent
    # requirements for classification, including separate skills on one line.
    for line in re.split(r"[\r\n•●▪]+", text):
        original = line.strip()
        if not original:
            continue
        normalized = re.sub(r"[*_\x60]+", "", original).strip(" \t-–—:")
        normalized = re.sub(r"^\s*\d+[.)]\s+", "", normalized)
        normalized = re.sub(r"^[^\wא-ת]+(?=[a-zA-Zא-ת])", "", normalized)
        normalized = re.sub(r"\s+", " ", normalized).replace("‐", "-").replace("‑", "-")
        for clause in re.split(
            rf";|(?<=[.!?])\s+|(?:,\s*|\s+and\s+)(?=(?:(?:at least|minimum(?: of)?|preferably)\s+)?"
            rf"{NUMBER}\s*\+?\s*{YEARS})", normalized, flags=re.I
        ):
            yield clause.strip(), original


def _near_experience(segment, match):
    before = segment[max(0, match.start()-100):match.start()]
    after = segment[match.end():match.end()+120]
    # Explicit experience within a short phrase, not an unrelated sentence.
    if EXPERIENCE.search(before) and not re.search(r"[,;.!?]", before[EXPERIENCE.search(before).end():]):
        return True
    if EXPERIENCE.search(after) and not re.search(r"[,;.!?]", after[:EXPERIENCE.search(after).start()]):
        return True
    # "5+ years in software development", "3 years working with Python".
    return bool(WORK_CONTEXT.match(after) or re.match(
        r"^\s*(?:of\s+)?(?:hands[- ]on\s+)?(?:building|developing|designing|writing|embedded|manual|automated|"
        r"creating|managing|leading|delivering|using|implementing|maintaining|working)\b", after, re.I)
        or re.search(r"\b(?:minimum|at least|requires?|experience|experienced)\s*(?:of\s*)?$",before,re.I)
        or re.match(r"^\s*(?:required|mandatory|preferred|experience)\b",after,re.I)
        or re.match(r"^\s*(?:of\s+)?(?:C\+\+|C#|[A-Za-z]+)\s+(?:required|preferred|mandatory)\b",after,re.I))

def _preferred(segment, match, section):
    # A preferred technology in parentheses or a trailing qualifier does
    # not make the preceding years of work optional.
    before = segment[:match.start()]
    after = segment[match.end():]
    if re.search(r"(?:(?:not\s+required|לא\s+חובה)|\bno\s+minimum\b)", segment, re.I):
        return True
    if PREFERRED.search(before):
        return True
    after = re.sub(r"\([^)]*\)", "", after)
    qualifier = PREFERRED.search(after)
    if qualifier and not re.search(r"\b(?:required|mandatory|must)\b|חובה|נדרש", after[:qualifier.start()], re.I):
        if not re.search(r"\b(?:with|including|ideally|preferably)\b", after[:qualifier.end()], re.I):
            return True
        if re.match(r"^\s*(?:of\s+)?(?:ideally|preferably)\b", after, re.I):
            return True
    return section == "preferred" and not re.search(
        r"\b(?:required|mandatory|must)\b|חובה|נדרש", segment, re.I)


STRETCH_LABEL = "Stretch · 2 years required"
OVER_LIMIT_LABEL = "Over 2 years required"
RANGE_LABEL = "0–2 years range"
LOW_MINIMUM_LABEL = "0–1 year minimum"
EXPERIENCE_LABEL = "Minimum below 2 years"


@lru_cache(maxsize=8192)
def experience_decision(title, description):
    title = clean(title)
    description = clean(description).strip()
    explicit_entry = bool(ENTRY_TITLE.search(title))
    mandatory = []
    preferred = []
    uncertain = []
    for text, is_title in ((description, False), (title, True)):
        if is_title and (mandatory or preferred or uncertain or NO_EXPERIENCE.search(description)):
            break
        section = ""
        for seg, evidence in _clauses(text):
            if not seg:
                continue
            if PREF_HEADING.fullmatch(seg):
                section = "preferred"
                continue
            if REQ_HEADING.fullmatch(seg):
                section = "required"
                continue
            if OTHER_HEADING.fullmatch(seg):
                section = "other"
                continue
            if COMPANY_TENURE.search(seg) and not re.search(r"\byou(?:r|\s+must|\s+have|\s+need)|נדרש|דרישות", seg, re.I):
                continue
            spans = list(YEAR_SPAN.finditer(seg))
            for m in spans:
                if not _near_experience(seg, m) and not (
                    is_title and (m["plus"] or m["second"] or m["prefix"])
                ):
                    continue
                n = _number(m["first"])
                prefix = (m["prefix"] or "").casefold()
                if prefix in ("up to","at most","less than","no more than","עד","<","<=") or (
                    m["second"] and _number(m["second"]) < n
                ):
                    uncertain.append(evidence)
                    continue
                if _preferred(seg, m, section):
                    preferred.append(evidence)
                    continue
                # A degree alternative can span a semicolon. Preserve the
                # complete wording when a two-year path needs review.
                alternative = bool(re.search(r"\b(?:degree|diploma|education|qualification)\b|תואר|השכלה",evidence,re.I)
                                   and ALT_JOIN.search(evidence))
                alternative |= bool(re.search(r"\balternatively\b", evidence, re.I))
                if len(spans) > 1 and any(ALT_JOIN.search(seg[a.end():b.start()])
                                          for a, b in zip(spans, spans[1:])):
                    alternative |= any(_number(a["first"]) < 2 for a in spans)
                if alternative and n > 2:
                    uncertain.append(evidence)
                    continue
                direct = not seg[:m.start()].strip() or bool(re.fullmatch(
                    r"\s*(?:minimum|at\s+least|have|you\s+(?:have|bring|possess|offer)|with|required|experience\s*(?:of|:)?|ניסיון(?:\s+של)?|נדרש(?:\s+ניסיון)?|לפחות)\s*",
                    seg[:m.start()], re.I))
                direct |= bool(re.fullmatch(r"(?:experienced|job skills|requirements?|experience|must[- ]haves?)\s*:\s*", seg[:m.start()], re.I))
                required = is_title or MANDATORY.search(seg) or section == "required" or (
                    direct and section != "other")
                if not required:
                    uncertain.append(evidence)
                    continue
                exceeds = n > 2 or (n == 2 and prefix in ("more than","over","מעל",">"))
                if exceeds:
                    label = OVER_LIMIT_LABEL
                elif n == 2:
                    label = STRETCH_LABEL
                elif m["second"] and _number(m["second"]) == 2:
                    label = RANGE_LABEL
                else:
                    label = LOW_MINIMUM_LABEL if n <= 1 else EXPERIENCE_LABEL
                mandatory.append((exceeds, n, label, evidence, alternative))
    if mandatory:
        exceeds, n, label, evidence, alternative = max(
            mandatory, key=lambda item: (item[0], item[1], item[2] == RANGE_LABEL))
        if alternative and n == 2 and not exceeds:
            label = "Stretch · degree or 2 years"
        return Decision(not exceeds, label, evidence, stretch=n == 2 and not exceeds)
    if preferred:
        return Decision(True, "Preferred experience only", preferred[0])
    if uncertain:
        return Decision(True, "Experience ambiguous", uncertain[0], True)
    if NO_EXPERIENCE.search(description):
        return Decision(True,"No experience required","Saved description explicitly allows no experience.")
    if not description:
        senior = bool(SENIOR_TITLE.search(title))
        label = "Entry-level title; unknown" if explicit_entry else "Senior title; unknown" if senior else "Experience unknown"
        reason = "Entry-level title; description unavailable." if explicit_entry else "Senior title is a hint only; description unavailable." if senior else "Description unavailable; no numeric requirement verified."
        return Decision(True,label,reason,True)
    if explicit_entry:
        return Decision(True,"Entry-level title","Entry-level title; no explicit numeric requirement found in saved description.",True)
    if SENIOR_TITLE.search(title):
        return Decision(True,"Senior title; no years stated","Senior title is a hint only; no explicit minimum years found in saved description.",True)
    return Decision(True,"No years stated","No explicit minimum years found in saved description.",True)



# Balanced CV shortlist. These are title signals only, independent of the
# existing experience parser and the original career filters.
def _words(pattern):
    return re.compile(r"(?<!\w)(?:" + pattern + r")(?!\w)", re.I)


_BALANCED_SHIFT = re.compile(r"\b(?:shifts?|night[s]?|24\s*[/x]\s*7)\b|משמר[תו]", re.I)
_BALANCED_RULES = {
    "senior": _words(r"sr|mgr|founding|experienced|team lead|tl|head of|ראש צוות|manager|vp|chief|"
        r"team leader|tech leader|group leader|expert|distinguished|ר[״\x22]?צ|מנהל(?:ת)?"),
    "entry": _words(r"jr|early career|new college grad"),
    "student": _words(r"students?|סטודנט(?:ית|ים)?"),
    "role": _words(r"engineer(?:s|ing)?|developer[s]?|programmer[s]?|sde|swe|sdet|intern|trainee|"
        r"מהנדס(?:ת|ים|ות)?|מפתח(?:ת|ים|ות)?|מתכנת(?:ת|ים|ות)?"),
    "research": _words(r"research(?:er|ers)?|analyst"),
    "systems": _words(r"c\+\+|c\s*/\s*c\+\+|c#|python|linux|kernel|low[- ]level|embedded|firmware|"
        r"drivers?|network(?:ing)?|tcp|protocols?|packet|malware|reverse engineering|"
        r"security|cyber(?:security)?|cryptography|vulnerability|system[s]? programming|"
        r"rtos"),
    "software": _words(r"software|sw|swe|sde|backend|back[- ]end|full[- ]?stack|front[- ]?end|react|"
        r"javascript|typescript|\.net|dotnet|web|תוכנה"),
    "code": _words(r"sdet|automation|software|sw|python|c\+\+|c#|code|coding|developer|programmer|"
        r"test development|test infrastructure|test tools"),
    "exclude": _words(r"sales|pre[- ]?sales|support|customer|success|solutions?|services?|field|"
        r"implementation|consultant|consulting|it|noc|soc|grc|compliance|analyst|"
        r"product manager|marketing|business|operations?|technician|maintenance|"
        r"facility|mechanical|civil|electrical|electronic[s]?|hardware|vlsi|asic|fpga|"
        r"rtl|dft|physical design|analog|silicon|pcb|chip|optical|rf|power|"
        r"manufacturing|production|process|construction|medical|clinical|biomedical|"
        r"data engineer|data scientist|machine learning|ml|deep learning|ai engineer|"
        r"ai researcher|ai platform|applied ai|algorithms?|computer vision|nlp|llm|"
        r"devops|sre|cloud infrastructure|platform operations|sap|salesforce|erp|rpa|"
        r"mobile|ios|android|java|golang|ruby|php|scala|rust|angular|vue|kotlin|swift|"
        r"unity|unreal|security guard|אבטחה|תמיכה|מכירות|חומרה"),
    "exclude_more": _words(r"physical|ic|npi|test equipment|test jig|radar|ai & automation|ai & software|"
        r"ai datacenter|penetration tester|equipment engineer|harness|"
        r"automated test equipment|design automation|test product|4g phy|mlops|quantum|"
        r"ux|ai kernel|ai security|security and ai|design verification|"
        r"automation architect|noc|network operations|secops|product support|"
        r"electro[- ]?optics|desktop support|data platform|embedded hardware|"
        r"software & data|software / data|automation and control"),
    "exclude_network": _words(r"cloud security|network & security|network ip|network engineer|system network|"
        r"network automation|product research|data & automation|"
        r"automation infrastructure|infrastructure & automation|gcp|waf|"
        r"network security engineer"),
    "security": _words(r"security|cyber(?:security)?|malware|reverse engineering|vulnerability|"
        r"cryptography"),
    "qa": _words(r"qa|sdet|test(?:ing)?|quality assurance|validation|verification|integration|"
        r"בדיקות"),
    "automation": _words(r"automation"),
    "automation_qa": _words(r"sdet|qa automation|test automation|automation qa"),
    "extra": _words(r"backend intern|r&d developer|"
        r"software development|full[- ]?stack developer|software development in test"),
    "qa_role": _words(r"qa|test|integration"),
    "qa_check": _words(r"system integration|integration engineer|manual|qa engineer|qa / validation|"
        r"qa performance|qa e2e|qa / e2e"),
    "network": _words(r"network automation engineer|network security engineer"),
    "network_exception": _words(r"network automation|network security engineer"),
    "integration": _words(r"system integration engineer|integration engineer|network & linux integrator|"
        r"network integration specialist|junior switch system validation engineer"),
    "research_extra": _words(r"security researcher|security research|cyber research|malware research"),
    "mixed": _words(r"network automation|network security|networking|integration|qa|test"),
    "network_roles": _words(r"network automation|network security"),
    "defense": _words(r"radar|defense systems"),
    "manual": _words(r"manual"),
    "junior_switch": _words(r"junior switch system validation engineer"),
    "integration_check": _words(r"system integration engineer|integration engineer"),
    "junior_qa": _words(r"junior qa"),
    "mid": _words(r"mid[- ]level"),
}


@lru_cache(maxsize=8192)
def balanced_title_status(title):
    """Return a review label for matches, or an empty string for exclusions."""
    title = clean(title)
    if _BALANCED_SHIFT.search(title) or SENIOR_TITLE.search(title):
        return ""

    def matches(rule):
        return bool(_BALANCED_RULES[rule].search(title))

    if matches("senior"):
        return ""
    if matches("junior_switch"):
        return "Entry hint"
    if matches("student") or matches("exclude") or matches("exclude_more"):
        return ""

    entry = bool(ENTRY_TITLE.search(title)) or matches("entry")
    coding = matches("code")
    role = matches("role")
    software = matches("software")
    network = matches("network")
    if matches("exclude_network") and not (software or (network and matches("network_exception"))):
        return ""
    if matches("manual") and not matches("automation"):
        return ""
    if matches("defense") and not coding:
        return ""
    if matches("integration_check") and not (coding or entry):
        return ""

    technical = role and (software or matches("systems") or matches("automation"))
    research = matches("research_extra") or (matches("research") and matches("security"))
    testing = matches("qa") and (
        (coding and (role or matches("automation"))) or (role and matches("qa_role"))
    )
    if matches("qa_check") and not (coding or entry):
        technical = research = testing = False
    related = role and (matches("network_roles") or (coding and matches("mixed")))
    if not (technical or research or testing or related or network or matches("integration")
            or matches("extra") or matches("automation_qa") or matches("junior_qa")):
        return ""
    if entry:
        return "Entry hint"
    if matches("mid"):
        return "Mid-level hint"
    if not coding and (matches("qa") or matches("integration") or network):
        return "Check coding"
    return "Balanced"

