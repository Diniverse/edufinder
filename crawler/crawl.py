#!/usr/bin/env python3
"""UK MRes / PhD finder crawler.

Runs unattended (GitHub Actions cron). Two sources:

1. jobs.ac.uk  - every run. Reads the public sitemap, opens new studentship
   adverts and reads their schema.org JobPosting data (title, university,
   department, deadline, stipend).
2. University websites - a slice per run. For each UK university it reads the
   sitemaps listed in robots.txt and keeps pages whose URL looks like an MRes /
   Master's-by-Research course. Each university is revisited about once a day.

Everything respects robots.txt, waits between requests to the same host and
identifies itself with a clear User-Agent. Sites behind bot challenges
(e.g. FindAPhD / FindAMasters) are deliberately not crawled.

Output: data/positions.json (read by the web page) and data/crawl_report.json.
State between runs: state/*.json (committed back to the repo by the workflow).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from universities import UNIVERSITIES  # noqa: E402
from notices import check_notices

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE = ROOT / "state"

CONTACT = os.environ.get("CRAWLER_CONTACT_URL", "open-source research degree index")
UA = f"UK-MRes-Finder/1.0 (+{CONTACT})"
HOST_DELAY = 1.0          # seconds between requests to the same host
TIMEOUT = 25
MAX_BYTES = 40_000_000    # per response (sitemaps can be large)

NOW = datetime.now(timezone.utc)
TODAY = NOW.date().isoformat()

# ---------------------------------------------------------------- patterns
MRES_RE = re.compile(
    r"\bM\.?\s?Res\b|master'?s? (?:degree )?by research|\bM(?:Sc|A)? by research\b|"
    r"\bresearch master'?s\b|\b1\s*\+\s*3\b", re.I)
MPHIL_RE = re.compile(r"\bM\.?\s?Phil\b", re.I)
ANY_MASTERS_RE = re.compile(MRES_RE.pattern + r"|" + MPHIL_RE.pattern, re.I)
MRES_COMBO_RE = re.compile(
    r"\b1\s*\+\s*3\b|MRes\s*(?:/|\+|and|followed by|then|leading to)\s*(?:a\s)?PhD|"
    r"integrated MRes|MRes year|(?:four|4)[- ]year (?:integrated )?MRes", re.I)
NOT_STUDENT_RE = re.compile(
    r"post[- ]?doc|pre[- ]?doc|research (?:assistant|associate|fellow|scientist|engineer|officer)|"
    r"\bfellow(?:ship)?\b|lecturer|professor|technician|manager|officer|administrator|coordinator|"
    r"\bdirector\b|\bhead of\b|\badvis[eo]r\b|supervisor|\bchair\b", re.I)
STUDENT_TITLE_RE = re.compile(
    r"studentship|ph\.?\s?d (?:student|position|place|project|opportunit|candidate|scholarship|programme)|"
    r"doctoral (?:scholarship|studentship|training|candidate|programme|position)|\bM\.?\s?Res\b|\bM\.?\s?Phil\b|by research|"
    r"funded ph\.?\s?d|ph\.?\s?d (?:in|on)\b|^ph\.?\s?d\b", re.I)
STAFF_RE = re.compile(r"professor|lecturer|\bdirector\b|manager|administrator|coordinator|technician|"
                      r"\bofficer\b|\bhead of\b|post[- ]?doc|research (?:assistant|associate|fellow)", re.I)
PARSER_VERSION = 5  # bump to re-read every cached jobs.ac.uk advert
UNI_VERSION = 3  # bump to re-read every university page
NON_UK_REGION_RE = re.compile(r"europe|asia|america|africa|australasia|middle east|overseas|"
                              r"^(?:republic of )?ireland$|china|hong kong|worldwide|international", re.I)
PHD_RE = re.compile(r"\bPh\.?\s?D\b|\bDPhil\b|\bEngD\b|\bdoctora(?:l|te)\b|\bstudentship\b", re.I)
RESEARCH_DEGREE_TITLE_RE = re.compile(
    r"\bPh\.?\s?D\b|studentship|doctoral|doctorate|\bDPhil\b|\bM\.?\s?Res\b|\bM\.?\s?Phil\b|by research|"
    r"research degree|\bEngD\b|\bCDT\b|\bDTP\b|\b1\s*\+\s*3\b|research master", re.I)
JOB_SLUG_RE = re.compile(
    r"phd|studentship|doctoral|doctorate|dphil|mres|m-res|mphil|research-master|by-research|"
    r"engd|cdt|dtp|1-3|scholarship|research-degree|funded", re.I)
FUNDED_RE = re.compile(
    r"fully[- ]funded|funded (?:phd|studentship|place|position)|\bstipend\b|tax[- ]free|"
    r"\bUKRI\b|\bEPSRC\b|\bBBSRC\b|\bNERC\b|\bESRC\b|\bAHRC\b|\bMRC\b|\bSTFC\b|"
    r"fees? (?:are |will be )?(?:covered|paid|waived)", re.I)
SELF_FUNDED_RE = re.compile(r"self[- ]funded|no funding (?:is )?(?:available|attached)", re.I)

# University course URLs: MRes / research master's in the path
MRES_URL_RE = re.compile(
    r"(?:^|[/_\-.])m-?(?:res|phil)(?:[/_\-.]|$)|masters?-by-research|msc-by-research|ma-by-research|"
    r"mphil-by-research|research-masters?(?:[/_\-.]|$)|masters?-research(?:[/_\-.]|$)", re.I)
BAD_URL_RE = re.compile(
    r"/(?:news|events?|blogs?|stories|staff|people|profiles?|alumni|press|media|"
    r"search|tag|tags|author|archive|calendar|vacanc|jobs?)/|\.(?:pdf|docx?|jpe?g|png)$", re.I)
SITEMAP_PRIORITY_RE = re.compile(
    r"study|course|postgrad|graduate|pg|programme|program|degree|research|prospect|page", re.I)
SITEMAP_SKIP_RE = re.compile(r"news|event|blog|staff|people|profile|image|video|alumni|story|press", re.I)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def uid(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


# ---------------------------------------------------------------- polite fetcher
class Fetcher:
    def __init__(self):
        self.local = threading.local()
        self.robots: dict[str, robotparser.RobotFileParser | None] = {}
        self.robots_raw: dict[str, str] = {}
        self.last: dict[str, float] = {}
        self.lock = threading.Lock()
        self.host_locks: dict[str, threading.Lock] = {}

    @property
    def s(self) -> requests.Session:
        if not hasattr(self.local, "s"):
            s = requests.Session()
            s.headers.update({"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.8"})
            self.local.s = s
        return self.local.s

    def _host_lock(self, host):
        with self.lock:
            return self.host_locks.setdefault(host, threading.Lock())

    def _wait(self, host):
        with self._host_lock(host):
            gap = time.time() - self.last.get(host, 0)
            if gap < HOST_DELAY:
                time.sleep(HOST_DELAY - gap)
            self.last[host] = time.time()

    def _raw(self, url) -> requests.Response | None:
        host = urlparse(url).netloc
        self._wait(host)
        try:
            r = self.s.get(url, timeout=TIMEOUT, stream=True, allow_redirects=True)
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    break
            r._content = body
            return r
        except requests.RequestException:
            return None

    def robots_for(self, url) -> robotparser.RobotFileParser | None:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self.robots:
            rp = robotparser.RobotFileParser()
            r = self._raw(base + "/robots.txt")
            txt = r.text if (r is not None and r.status_code == 200) else ""
            if r is not None and r.status_code in (401, 403):
                txt = "User-agent: *\nDisallow: /"
            rp.parse(txt.splitlines())
            self.robots[base] = rp
            self.robots_raw[base] = txt
        return self.robots[base]

    def allowed(self, url) -> bool:
        rp = self.robots_for(url)
        return rp is None or rp.can_fetch(UA, url)

    def get(self, url) -> requests.Response | None:
        if not self.allowed(url):
            return None
        r = self._raw(url)
        if r is None or r.status_code != 200:
            return None
        if "challenge-platform" in r.text[:5000] or "Just a moment..." in r.text[:500]:
            return None  # bot challenge: never try to get around it
        return r

    def sitemaps_from_robots(self, base) -> list[str]:
        self.robots_for(base + "/")
        return re.findall(r"(?im)^\s*sitemap:\s*(\S+)", self.robots_raw.get(base, ""))


def parse_sitemap(content: bytes):
    """Returns (child_sitemaps, [(loc, lastmod)])."""
    if content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except OSError:
            return [], []
    try:
        root = etree.fromstring(content, parser=etree.XMLParser(recover=True, huge_tree=True))
    except etree.XMLSyntaxError:
        return [], []
    if root is None:
        return [], []
    kids, urls = [], []
    tag = etree.QName(root).localname if isinstance(root.tag, str) else ""
    for el in root:
        if not isinstance(el.tag, str):
            continue
        loc = lastmod = None
        for c in el:
            if not isinstance(c.tag, str):
                continue
            name = etree.QName(c).localname
            if name == "loc":
                loc = (c.text or "").strip()
            elif name == "lastmod":
                lastmod = (c.text or "").strip()
        if not loc:
            continue
        (kids if tag == "sitemapindex" else urls).append(loc if tag == "sitemapindex" else (loc, lastmod))
    return kids, urls


# ---------------------------------------------------------------- dates & dependants
MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"])}
MONTHS.update({m[:3]: v for m, v in list(MONTHS.items())})
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DMY_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + MON + r",?\s+(20\d\d)\b", re.I)
MDY_RE = re.compile(r"\b" + MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)\b", re.I)
MY_RE = re.compile(r"\b" + MON + r"\s+(20\d\d)\b", re.I)
DEADLINE_CUE_RE = re.compile(r"application deadline|deadline for applications|closing date|applications? close|"
                             r"apply (?:by|before)|deadline\s*:|submit (?:your )?application by", re.I)
START_CUE_RE = re.compile(r"start date|start(?:ing|s)? (?:in|on|from|date)|programme starts|course starts|"
                          r"commenc(?:e|es|ing)|entry (?:date|point)s?|intake", re.I)


def _mon(s):
    return MONTHS.get(s.lower()[:3]) if s else None


def find_deadline(text: str) -> str:
    """First explicit closing date written after a deadline cue, as YYYY-MM-DD."""
    for cue in DEADLINE_CUE_RE.finditer(text):
        window = text[cue.end(): cue.end() + 160]
        for rx, order in ((DMY_RE, "dmy"), (MDY_RE, "mdy")):
            m = rx.search(window)
            if not m:
                continue
            if order == "dmy":
                d, mo, y = int(m.group(1)), _mon(m.group(2)), int(m.group(3))
            else:
                mo, d, y = _mon(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                iso = datetime(y, mo, d).date().isoformat()
            except (TypeError, ValueError):
                continue
            if TODAY <= iso <= (NOW + timedelta(days=730)).date().isoformat():
                return iso
    return ""


def find_start(text: str) -> str:
    """Programme start month written after a start cue, as YYYY-MM."""
    lo = NOW.strftime("%Y-%m")
    hi = (NOW + timedelta(days=3 * 365)).strftime("%Y-%m")
    for cue in START_CUE_RE.finditer(text):
        m = MY_RE.search(text[cue.end(): cue.end() + 90])
        if m:
            ym = f"{int(m.group(2))}-{_mon(m.group(1)):02d}"
            if lo <= ym <= hi:
                return ym
    return ""


# UK Student visa: since Jan 2024 dependants are only allowed on PhD / other doctoral or
# research-based higher degrees (or government-funded scholarships). Pages are read
# sentence by sentence and generic policy sentences ("taught master's students can't
# bring dependants unless ...") are ignored, so only statements about the course count.
DEP_WORD = r"(?:dependan?ts?|dependents?|family members?)"
DEP_YES_RE = re.compile(
    r"(?:you|students?|applicants?)\s+(?:can|may|are able to|will be able to|are eligible to|is eligible to)\s+"
    r"(?:also\s+)?bring\s+(?:your\s+|their\s+)?(?:partner\s+and\s+children|" + DEP_WORD + r")|"
    r"(?:this|the)\s+(?:course|programme|program|degree)\s+(?:is\s+eligible|qualifies|allows|permits)\b[^.]{0,40}" + DEP_WORD + r"|"
    + DEP_WORD + r"\s+(?:are|is)\s+(?:permitted|allowed|eligible)", re.I)
DEP_NO_RE = re.compile(
    r"(?:cannot|can't|can not|not be able to|unable to|not eligible to|won't be able to|will not be able to)\s+"
    r"bring\s+(?:your\s+|any\s+)?" + DEP_WORD + r"|"
    r"(?:this|the)\s+(?:course|programme|program|degree)\s+(?:is\s+not\s+eligible|does\s+not\s+(?:qualify|allow|permit))\b[^.]{0,40}" + DEP_WORD + r"|"
    + DEP_WORD + r"\s+(?:are|is)\s+not\s+(?:permitted|allowed|eligible)", re.I)
GENERIC_DEP_RE = re.compile(r"\bunless\b|\bonly\b|\bexcept\b|\bif (?:you|your)\b|taught|from january 2024|"
                            r"government[- ]funded|new rules|changes? to", re.I)


BY_RESEARCH_TITLE_RE = re.compile(r"\bby research\b|\bresearch master|master'?s? \(?research\)?|\(research\)", re.I)
TAUGHT_URL_RE = re.compile(r"(?:^|/)(?:postgraduate[-_]?)?taught(?:[-_]?(?:courses?|degrees?|programmes?|masters?))?(?:/|$)|/pgt/|"
                           r"postgraduate-taught|taught-degrees|taught-masters", re.I)
RESEARCH_URL_RE = re.compile(r"(?:^|/)(?:postgraduate[-_]?)?research(?:[-_]?(?:degrees?|programmes?|courses?|opportunities))?(?:/|$)|"
                             r"/pgr/|postgraduate-research|research-degrees", re.I)
RESEARCH_SHARE_RE = re.compile(
    r"(\d{2,3})\s?%\s+(?:of\s+(?:your|the)\s+(?:time|course|programme|degree|credits|study)\s+)?"
    r"(?:\w+\s+){0,6}?(?:research|project|dissertation|thesis)", re.I)


def find_dependants(text: str, levels: list, url: str = "", title: str = "") -> str:
    """Can an international Student-visa holder bring dependants on this programme?

    UK rule (since Jan 2024): only on a PhD / other doctorate, or a "research-based higher
    degree" (research is the larger part of the course), or with some government-funded
    scholarships. Returns:
      'yes'      - the page itself says dependants can come
      'no'       - the page itself says they can't
      'likely'   - doctoral, master's by research, or listed as a research degree / >50% research
      'unlikely' - listed as a taught course, or research is stated as 50% or less
      ''         - not enough to tell
    """
    yes = no = False
    for sent in re.split(r"(?<=[.!?])\s+", text):
        if len(sent) > 400 or not re.search(DEP_WORD, sent, re.I) or GENERIC_DEP_RE.search(sent):
            continue
        yes = yes or bool(DEP_YES_RE.search(sent))
        no = no or bool(DEP_NO_RE.search(sent))
    if no and not yes:
        return "no"
    if yes and not no:
        return "yes"
    if "PhD" in levels or BY_RESEARCH_TITLE_RE.search(title):
        return "likely"
    path = urlparse(url).path if url else ""
    if TAUGHT_URL_RE.search(path):
        return "unlikely"
    m = RESEARCH_SHARE_RE.search(text)
    if m and 10 <= int(m.group(1)) <= 100:
        return "likely" if int(m.group(1)) > 50 else "unlikely"
    if RESEARCH_URL_RE.search(path):
        return "likely"
    return ""


# Tuition fees: UK pages list a Home (UK) and an International fee, usually per year full-time.
MONEY_RE = re.compile(r"£\s?(\d{1,3}(?:,\d{3})+|\d{4,6})(?:\.\d{2})?")
FEE_HOME_RE = re.compile(r"\bhome\b|\bUK\b|\brUK\b|\bdomestic\b|\bScottish\b|\bEngland\b|\bWales\b|\bChannel Islands\b", re.I)
FEE_INTL_RE = re.compile(r"\binternational\b|\boverseas\b|\bnon[- ](?:EU|UK)\b", re.I)
FEE_VERSION = 2  # the page only shows fees read with these rules
FEE_SKIP_RE = re.compile(r"part[- ]time|deposit|re-?assessment|thesis|resubmi|application fee|bench|"
                         r"registration|exam only|accommodation|living|stipend|salary|scholarship|bursary|"
                         r"discount|award|per (?:module|credit|month|week)", re.I)


def find_fees(text: str, url: str = ""):
    """(home_fee, international_fee) in GBP, full-time, or None where not clearly stated.
    Usually per year, but some pages quote a whole-course total.

    A price counts as international only if the words before it name international students
    and not home students. If both are named it is a table heading: that is trusted only when
    two prices follow side by side (home, international). Anything unclear is left out.
    """
    if re.search(r"part-?time", urlparse(url).path, re.I):
        return None, None
    year_now = NOW.year if NOW.month >= 8 else NOW.year - 1  # start of the current academic year
    home = intl = None
    ms = list(MONEY_RE.finditer(text))
    i = 0
    while i < len(ms) and not (home and intl):
        m = ms[i]
        prev_end = ms[i - 1].end() if i else 0
        seg = text[max(prev_end, m.start() - 90): m.start()]
        after = text[m.end(): m.end() + 25]
        amount = int(m.group(1).replace(",", ""))
        i += 1
        if not (1500 <= amount <= 80000) or FEE_SKIP_RE.search(seg):
            continue
        if re.match(r"\s*(?:per|a|an)\s+(?:module|credit|month|week)", after, re.I):
            continue
        if not re.search(r"fee|tuition|full[- ]time|per year|a year", seg + " " + after, re.I) \
                and not re.search(r"fees", text[max(0, m.start() - 400): m.start()], re.I):
            continue
        years = re.findall(r"\b(20\d\d)\s?[/\-–]\s?(?:20)?\d\d\b", text[max(0, m.start() - 160): m.start()])
        if years and int(years[-1]) < year_now:
            continue  # a past year's price
        is_home, is_intl = bool(FEE_HOME_RE.search(seg)), bool(FEE_INTL_RE.search(seg))
        if is_home and is_intl:
            if re.search(r"(?:international|overseas)(?: students)?(?: fees?)?\s*:\s*$", seg, re.I):
                intl = intl or amount  # "UK: to be confirmed. International: £36,100"
                continue
            heading = re.search("(?:" + FEE_HOME_RE.pattern + r").{0,60}?(?:" + FEE_INTL_RE.pattern + ")", seg, re.I)
            if heading and i < len(ms):
                between = text[m.end(): ms[i].start()]
                second = int(ms[i].group(1).replace(",", ""))
                if len(between) <= 25 and not re.search(r"20\d\d", between) and amount <= second <= 80000:
                    home, intl = home or amount, intl or second
                    i += 1
            continue
        if is_intl:
            intl = intl or amount
        elif is_home:
            home = home or amount
    if home and intl and intl < home:
        intl = None
    return home, intl


FEES_COVERED_RE = re.compile(r"fees? (?:are |will be |is )?(?:covered|paid|waived|included)|fee (?:waiver|scholarship)|"
                             r"(?:covers?|cover|including|includes|plus|and) (?:the )?(?:full )?(?:UK |home |tuition )*fees|"
                             r"tuition fees? (?:at|for) (?:the )?(?:home|UK)", re.I)


# ---------------------------------------------------------------- jobs.ac.uk
def split_org(name: str):
    """'Warwick Business School, The University of Warwick' -> (uni, dept)."""
    parts = [p.strip() for p in clean(name).split(",") if p.strip()]
    if len(parts) <= 1:
        return clean(name), ""
    uni_idx = len(parts) - 1
    for i in range(len(parts) - 1, -1, -1):
        if re.search(r"universit|college|institute|imperial|school of (?:economics|hygiene|oriental)|"
                     r"conservatoire|\bLSE\b|\bUCL\b|\bKCL\b", parts[i], re.I):
            uni_idx = i
            break
    uni = parts[uni_idx]
    if re.fullmatch(r"(?:the )?university of", uni, re.I) and uni_idx + 1 < len(parts):
        uni = f"{uni} {parts[uni_idx + 1]}"
    dept = ", ".join(p for j, p in enumerate(parts) if j != uni_idx)
    return re.sub(r"^The\s+", "", uni), dept


def parse_job(url: str, page: str):
    m = None
    for m_ in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(m_.group(1))
        except json.JSONDecodeError:
            continue
        for obj in (d if isinstance(d, list) else [d]):
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting":
                m = obj
                break
        if m:
            break
    if not m:
        return None
    title = clean(m.get("title"))
    desc = clean(BeautifulSoup(m.get("description") or "", "lxml").get_text(" "))[:8000]
    if not RESEARCH_DEGREE_TITLE_RE.search(title):
        return {"skip": True}
    if STAFF_RE.search(title) and not re.search(r"studentship", title, re.I):
        return {"skip": True}  # staff job about a degree programme, e.g. "Course Director, MPhil in X"
    if NOT_STUDENT_RE.search(title) and not STUDENT_TITLE_RE.search(title):
        return {"skip": True}  # postdoc / staff job that merely mentions a PhD
    levels = []
    if MRES_RE.search(title):  # only when the advert's title says MRes; a mention in the text is usually a PhD's training year
        levels.append("MRes")
    if MPHIL_RE.search(title):
        levels.append("MPhil")
    if PHD_RE.search(title) or (PHD_RE.search(desc) and not levels) or MRES_COMBO_RE.search(title + " " + desc):
        levels.append("PhD")
    if not levels:
        return {"skip": True}

    countries = []
    locs = m.get("jobLocation") or []
    for loc in (locs if isinstance(locs, list) else [locs]):
        addr = (loc or {}).get("address") or {}
        countries.append(clean(addr.get("addressCountry") if isinstance(addr, dict) else ""))
    if countries and not any(c in ("United Kingdom", "UK", "GB", "") for c in countries):
        return {"skip": True}
    region = ""
    if locs:
        addr = ((locs[0] if isinstance(locs, list) else locs) or {}).get("address") or {}
        if NON_UK_REGION_RE.search(clean(addr.get("addressRegion") or "")):
            return {"skip": True}  # jobs.ac.uk labels overseas adverts by region
        region = clean(addr.get("addressLocality") or addr.get("addressRegion") or "")

    uni, dept = split_org((m.get("hiringOrganization") or {}).get("name", ""))
    funded = True if FUNDED_RE.search(title + " " + desc) else (False if SELF_FUNDED_RE.search(title + " " + desc) else None)
    stipend = ""
    sal = m.get("baseSalary") or {}
    val = sal.get("value") if isinstance(sal, dict) else None
    if isinstance(val, dict) and (val.get("minValue") or val.get("value")):
        v = val.get("minValue") or val.get("value")
        try:
            stipend = f"£{int(float(v)):,}" + ("/yr" if str(val.get("unitText", "")).upper() == "YEAR" else "")
        except (TypeError, ValueError):
            pass
    if not stipend:
        sm = re.search(r"£\s?(\d{2},\d{3})", desc)
        if sm:
            stipend = f"£{sm.group(1)}"
    if stipend and funded is None:
        funded = True
    return {
        "title": title, "url": url, "university": uni, "department": dept,
        "levels": levels, "kind": "studentship", "funded": funded, "stipend": stipend,
        "deadline": (m.get("validThrough") or "")[:10] or find_deadline(desc),
        "posted": (m.get("datePosted") or "")[:10],
        "start": find_start(desc), "dependants": find_dependants(desc, levels, url, title),
        "fee_home": find_fees(desc)[0], "fee_intl": find_fees(desc)[1], "fee_v": FEE_VERSION,
        "fees_covered": bool(funded and FEES_COVERED_RE.search(desc)),
        "location": region, "source": "jobs.ac.uk",
    }


def crawl_jobs(f: Fetcher, report: dict) -> list[dict]:
    cache = load_json(STATE / "jobs_cache.json", {})
    r = f.get("https://www.jobs.ac.uk/sitemap.xml")
    if r is None:
        report["jobs.ac.uk"] = {"ok": False, "error": "sitemap unavailable"}
        log("jobs.ac.uk: sitemap unavailable")
        return [v for v in cache.values() if v and not v.get("skip")]  # keep last known
    kids, urls = parse_sitemap(r.content)
    for k in kids[:20]:
        rr = f.get(k)
        if rr is not None:
            urls += parse_sitemap(rr.content)[1]
    cands = [(u, lm) for u, lm in urls if "/job/" in u and JOB_SLUG_RE.search(u)]
    log(f"jobs.ac.uk: {len(urls)} adverts in sitemap, {len(cands)} look like research degrees")
    new_cache, items, fetched = {}, [], 0
    for u, lm in cands:
        key = u.split("/job/")[1].split("/")[0]
        hit = cache.get(key)
        if hit is not None and hit.get("_lastmod") == lm and hit.get("_v") == PARSER_VERSION:
            rec = hit
        else:
            rr = f.get(u)
            fetched += 1
            if rr is None:
                rec = hit if hit else None
                if rec is None:
                    continue
            else:
                rec = parse_job(u, rr.text) or {"skip": True}
                rec["_lastmod"] = lm
                rec["_v"] = PARSER_VERSION
        new_cache[key] = rec
        if not rec.get("skip"):
            if rec.get("deadline") and rec["deadline"] < TODAY:
                continue
            items.append({k: v for k, v in rec.items() if not k.startswith("_")})
    save_json(STATE / "jobs_cache.json", new_cache)
    report["jobs.ac.uk"] = {"ok": True, "adverts": len(urls), "candidates": len(cands),
                            "fetched": fetched, "kept": len(items)}
    log(f"jobs.ac.uk: fetched {fetched} new pages, kept {len(items)} MRes/PhD adverts")
    return items


# ---------------------------------------------------------------- university sites
GENERIC_TITLE_RE = re.compile(r"^(?:postgraduate|study|courses?|research|home|programmes?|degrees?|"
                              r"opportunities|a-z|taught|\s|&|and|the|our|at)+$|opportunities a-z|^postgraduate study$", re.I)


def page_title(page: str, hint: str = ""):
    soup = BeautifulSoup(page, "lxml")
    og = soup.find("meta", property="og:title")
    full = clean(soup.title.get_text(" ")) if soup.title else ""
    cands = [clean(h.get_text(" ")) for h in soup.find_all("h1")[:3]]
    cands += [clean(og.get("content")) if og else "", re.split(r"\s[|–—]\s", full)[0], clean(hint), full]
    cands = [c for c in cands if 4 <= len(c) <= 160 and not GENERIC_TITLE_RE.search(c)]
    title = next((c for c in cands if ANY_MASTERS_RE.search(c)), cands[0] if cands else full)
    return title, full, soup


def guess_department(full_title: str, course: str, uni: str) -> str:
    parts = [p.strip() for p in re.split(r"\s[|–—\-:]\s", full_title) if p.strip()]
    skip = re.compile(r"universit|postgraduate|study|course|degree|programme|home|prospectus|"
                      r"research degrees?|^\d{4}", re.I)
    for p in parts:
        if p.lower() == course.lower() or p.lower() in uni.lower() or skip.search(p) or ANY_MASTERS_RE.search(p):
            continue
        if re.search(r"school|department|faculty|institute|centre|college", p, re.I) and len(p) < 90:
            return p
    return ""


COMMON_PATHS = ["/", "/study/", "/postgraduate/", "/study/postgraduate/", "/postgraduate-study/",
                "/courses/", "/study/postgraduate/research/", "/postgraduate/research/", "/research-degrees/",
                "/study/postgraduate-research/", "/postgraduate/courses/", "/study/courses/"]
NAV_TEXT_RE = re.compile(r"postgraduate|course|programme|research degree|research student|a\s?[-–]\s?z|"
                         r"find a (?:course|degree)|masters?|\bstudy\b|\bPGR\b|doctoral", re.I)


def root_domain(host: str) -> str:
    parts = host.split(".")
    return ".".join(parts[-3:]) if host.endswith((".ac.uk", ".org.uk", ".co.uk")) else ".".join(parts[-2:])


def discover_links(f: Fetcher, hosts: list[str], deadline_ts: float, max_pages=24) -> dict:
    """Fallback for sites whose sitemaps miss course pages: open the homepage and
    a few common postgraduate pages, follow likely course-listing links one level,
    and collect links whose URL or link text says MRes / by research."""
    roots = {root_domain(h) for h in hosts}
    queue = [f"https://{h}{p}" for h in hosts[:1] for p in COMMON_PATHS] + [f"https://{h}/" for h in hosts[1:]]
    seen, found, pages = set(), {}, 0
    while queue and pages < max_pages and time.time() < deadline_ts:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        r = f.get(url)
        if r is None or "html" not in r.headers.get("content-type", ""):
            continue
        pages += 1
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = requests.compat.urljoin(r.url, a["href"]).split("#")[0]
            p = urlparse(href)
            if p.scheme not in ("http", "https") or root_domain(p.netloc) not in roots:
                continue
            text = clean(a.get_text(" "))
            if BAD_URL_RE.search(p.path):
                continue
            if MRES_URL_RE.search(p.path) or (ANY_MASTERS_RE.search(text) and len(text) < 160):
                if len(text) > len(found.get(href, "")):
                    found[href] = text
            elif NAV_TEXT_RE.search(text) and len(text) < 60 and href not in seen and len(queue) < 80:
                queue.append(href)
    return found


# ---------------------------------------------------------------- course-page quality filter
# University sitemaps also contain webinars, FAQs, fees/funding pages, student blogs, Welsh-language
# copies and overview pages whose address mentions an MRes. Keep only pages about one programme.
NOT_COURSE_TITLE_RE = re.compile(
    r"webinar|open (?:days?|evenings?|events?|sessions?)|\btaster\b|"
    r"^why\b|\?\s*$|frequently asked|\bFAQs?\b|"
    r"^apply\b|^applying\b|how to apply|"
    r"\bcareers?\b|career destinations|"
    r"student stor|\bblog\b|\bprofiles?\b|\balumni\b|testimonial|podcast|\bvideos?\b|\bin the life\b|"
    r"\bfees (?:for|and funding)\b|^fees\b|\bfunding (?:for|opportunities|options)\b|^(?:external )?funding\b|"
    r"student finance|\bscholarships?\b|"
    r"entry requirements|offer holders?|next steps|\bguidance\b|"
    r"^(?:about|explore|discover|our)\b|study patterns?|^a ?(?:to|-) ?z\b|"
    r"^research degrees\b|^postgraduate research degrees\b", re.I)

NOT_COURSE_URL_RE = re.compile(
    r"/cy/|/(?:fees(?:-and-funding)?|funding|faqs?|careers|apply|how-to-apply|blogs?|stories|student-stories|"
    r"events?|webinars?|open-days?|study-patterns)(?:/|$)", re.I)

GENERIC_WORDS = set("""
mres mphil phd dphil msc ma mlitt msc-r by research researc master masters master's masters' degree degrees
programme programmes program programs postgraduate pg pgr course courses and or the of in for our funded
self-funded studentship studentships intercalated a an to at position positions project projects
types type entry options taught level""".split())


def is_course_page(title: str, url: str = "", university: str = "") -> bool:
    if NOT_COURSE_TITLE_RE.search(title) or (url and NOT_COURSE_URL_RE.search(url)):
        return False
    t = title.lower()
    for name in {university.lower(), re.sub(r"^(?:the )?university of ", "", university.lower())}:
        if len(name) > 3:
            t = t.replace(name, " ")  # drop the university's own name, not words that happen to be in it
    words = [w for w in re.findall(r"[a-z][a-z'\-]*", t)
             if w not in GENERIC_WORDS and w not in {"university", "uni"}]
    return any(len(w) >= 3 for w in words)  # a subject name (even "Art", "Law") must remain


def crawl_university(f: Fetcher, name: str, hosts_str: str, cache: dict, deadline_ts: float):
    hosts = hosts_str.split()
    status = {"ok": False, "sitemaps": 0, "urls": 0, "matched": 0, "links_found": 0}
    sitemaps = []
    for host in hosts:
        base = f"https://{host}"
        sitemaps += f.sitemaps_from_robots(base) or [base + "/sitemap.xml", base + "/sitemap_index.xml"]
    queue = sorted(set(sitemaps), key=lambda u: (not SITEMAP_PRIORITY_RE.search(u), u))
    seen, matched = set(), {}
    while queue and status["sitemaps"] < 60 and time.time() < deadline_ts:
        sm = queue.pop(0)
        if sm in seen or SITEMAP_SKIP_RE.search(urlparse(sm).path):
            continue
        seen.add(sm)
        r = f.get(sm)
        if r is None:
            continue
        status["sitemaps"] += 1
        kids, urls = parse_sitemap(r.content)
        kids = [k for k in kids if k not in seen]
        queue = sorted(set(queue + kids), key=lambda u: (not SITEMAP_PRIORITY_RE.search(u), u))
        status["urls"] += len(urls)
        for loc, _ in urls:
            path = urlparse(loc).path
            if MRES_URL_RE.search(path) and not BAD_URL_RE.search(path):
                matched[loc.split("#")[0]] = True
    from_links = discover_links(f, hosts, deadline_ts, max_pages=8 if len(matched) >= 3 else 24)
    status["links_found"] = len(from_links)
    for u, text in from_links.items():
        if not isinstance(matched.get(u), str):
            matched[u] = text
    status["ok"] = status["sitemaps"] > 0 or bool(from_links)
    status["matched"] = len(matched)
    items = []
    for url in list(matched)[:250]:
        if time.time() > deadline_ts:
            break
        c = cache.get(url)
        if c and c.get("_v") == UNI_VERSION and c.get("_checked", "") >= (NOW - timedelta(days=14)).date().isoformat():
            rec = c
        else:
            r = f.get(url)
            if r is None or "html" not in r.headers.get("content-type", "html"):
                continue
            hint = matched[url] if isinstance(matched[url], str) else ""
            title, full, soup = page_title(r.text, hint)
            for junk in soup(["script", "style", "nav", "footer", "header"]):
                junk.decompose()
            text = clean(soup.get_text(" "))[:60000]
            if not is_course_page(title, url, name) or not (
                    ANY_MASTERS_RE.search(title) or ANY_MASTERS_RE.search(full) or ANY_MASTERS_RE.search(text[:3000])):
                rec = {"skip": True, "_checked": TODAY, "_v": UNI_VERSION}
            else:
                src = title if ANY_MASTERS_RE.search(title) else (full if ANY_MASTERS_RE.search(full) else text[:3000])
                levels = [lv for lv, rx in (("MRes", MRES_RE), ("MPhil", MPHIL_RE)) if rx.search(src)] or ["MRes"]
                if re.search(r"\bPh\.?D\b|\bDPhil\b", title):
                    levels.append("PhD")
                funded = True if re.search(r"studentship|fully[- ]funded|stipend", title, re.I) else None
                rec = {
                    "title": title, "url": url, "university": name,
                    "department": guess_department(full, title, name),
                    "levels": levels,
                    "kind": "studentship" if re.search(r"studentship", title, re.I) else "course",
                    "funded": funded, "stipend": "", "deadline": find_deadline(text), "posted": "",
                    "start": find_start(text), "dependants": find_dependants(text, levels, url, title),
                    "fee_home": find_fees(text, url)[0], "fee_intl": find_fees(text, url)[1], "fee_v": FEE_VERSION,
                    "fees_covered": bool(funded and FEES_COVERED_RE.search(text)),
                    "location": "", "source": "University website", "_checked": TODAY, "_v": UNI_VERSION,
                }
        cache[url] = rec
        if not rec.get("skip"):
            items.append({k: v for k, v in rec.items() if not k.startswith("_")})
    # de-duplicate year variants of the same course
    best = {}
    for it in items:
        key = re.sub(r"\W+", " ", it["title"].lower()).strip()
        if key not in best or len(it["url"]) < len(best[key]["url"]):
            best[key] = it
    status["kept"] = len(best)
    return list(best.values()), status


def crawl_universities(f: Fetcher, report: dict, budget_min: float, only: str | None):
    state = load_json(STATE / "uni_state.json", {})       # host -> {last_crawl, items, status}
    cache = load_json(STATE / "uni_page_cache.json", {})  # url -> record
    unis = [(n, h) for n, h in UNIVERSITIES if not only or only.lower() in (n + h).lower()]
    fresh_cut = (NOW - timedelta(hours=20)).isoformat()
    due = [(n, h) for n, h in unis
           if state.get(h, {}).get("last_crawl", "") < fresh_cut or state.get(h, {}).get("v") != UNI_VERSION or only]
    due.sort(key=lambda nh: state.get(nh[1], {}).get("last_crawl", ""))
    deadline_ts = time.time() + budget_min * 60
    log(f"universities: {len(due)} of {len(unis)} due, budget {budget_min:.0f} min")
    lock = threading.Lock()

    def work(nh):
        name, host = nh
        if time.time() > deadline_ts:
            return
        per_host_deadline = min(deadline_ts, time.time() + 12 * 60)
        try:
            items, status = crawl_university(f, name, host, cache, per_host_deadline)
        except Exception as e:  # keep going no matter what one site does
            items, status = None, {"ok": False, "error": repr(e)[:200]}
        with lock:
            prev = state.get(host, {})
            if status.get("ok"):
                state[host] = {"name": name, "last_crawl": NOW.isoformat(), "items": items, "status": status,
                               "v": UNI_VERSION if time.time() < per_host_deadline else None}
            else:  # keep previous results if the site failed this time
                state[host] = {**prev, "name": name, "last_crawl": NOW.isoformat(), "status": status}
        log(f"  {name}: {status}")

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(work, due))
    save_json(STATE / "uni_state.json", state)
    # keep cache small: only urls still referenced or recently checked
    cut = (NOW - timedelta(days=30)).date().isoformat()
    save_json(STATE / "uni_page_cache.json", {u: c for u, c in cache.items() if c.get("_checked", "") >= cut})
    report["universities"] = {h: s.get("status", {}) | {"name": s.get("name"), "last_crawl": s.get("last_crawl")}
                              for h, s in state.items()}
    out = []
    for h, s in state.items():
        out += s.get("items") or []
    return out


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uni-budget", type=float, default=35, help="minutes for university sites this run")
    ap.add_argument("--skip-jobs", action="store_true")
    ap.add_argument("--skip-unis", action="store_true")
    ap.add_argument("--only", help="crawl only universities whose name/host contains this text")
    args = ap.parse_args()

    f = Fetcher()
    report = {"started": NOW.isoformat()}
    prev = {it["id"]: it for it in load_json(DATA / "positions.json", {}).get("items", [])}

    jobs = [] if args.skip_jobs else crawl_jobs(f, report)
    if args.skip_jobs:
        jobs = [it for it in prev.values() if it.get("source") == "jobs.ac.uk"]
    unis = [] if args.skip_unis else crawl_universities(f, report, args.uni_budget, args.only)
    if args.skip_unis:
        unis = [it for it in prev.values() if it.get("source") != "jobs.ac.uk"]

    items = {}
    unis = [it for it in unis if is_course_page(it["title"], it["url"], it["university"])]
    for it in jobs + unis:
        it = dict(it)
        it["id"] = uid(it["url"])
        # "Aberystwyth University - Accounting MPhil" -> "Accounting MPhil"
        for pre in {it["university"], re.sub(r"^University of ", "", it["university"])}:
            if pre and it["title"].lower().startswith(pre.lower()):
                rest = re.sub(r"^\s*[-–—:|,]\s*", "", it["title"][len(pre):])
                if len(rest) > 5 and rest != it["title"][len(pre):]:
                    it["title"] = rest
        old = prev.get(it["id"], {})
        it["first_seen"] = old.get("first_seen") or TODAY
        it["last_seen"] = TODAY
        items[it["id"]] = it
    out = sorted(items.values(), key=lambda x: (
        not ({"MRes", "MPhil"} & set(x["levels"])), x["deadline"] or "9999", x["university"]))
    counts = {
        "total": len(out),
        "mres": sum("MRes" in x["levels"] for x in out),
        "mphil": sum("MPhil" in x["levels"] for x in out),
        "phd": sum("PhD" in x["levels"] for x in out),
        "funded": sum(x.get("funded") is True for x in out),
        "universities": len({x["university"] for x in out}),
        "new_today": sum(x["first_seen"] == TODAY for x in out),
    }
    save_json(DATA / "positions.json", {"generated_at": NOW.isoformat(), "counts": counts, "items": out})
    report["finished"] = datetime.now(timezone.utc).isoformat()
    report["counts"] = counts
    save_json(DATA / "crawl_report.json", report)
    try:
        old = load_json(DATA / "notices.json", {}).get("items", [])
        to_text = lambda b: BeautifulSoup(b, "lxml").get_text(" ")
        save_json(DATA / "notices.json", {"items": check_notices(f, old, TODAY, to_text)})
    except Exception as e:  # never lose a crawl over the notices
        log("notices failed:", e)
    log("done:", counts)


if __name__ == "__main__":
    main()
