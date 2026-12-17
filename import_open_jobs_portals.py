#!/usr/bin/env python3
"""
import_open_jobs_portals.py — Full-Sweep Verified US Tech Portal Harvester from elliottdehn/open-jobs.

Downloads the CC0 slugs.json registry from github.com/elliottdehn/open-jobs,
computes net-new portals across SmartRecruiters, Ashby, Lever, Greenhouse, and Workday
not yet tracked in companies.json, strictly excludes non-tech/staffing/consultancy/
defense/space/university/hospital/government entities, and live-probes each ATS API
to confirm >= 1 active US Software/Cloud/DevOps/ML role before optionally merging
into companies.json.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from company_directory import (
    load_company_directory,
    normalize_company_key,
    prune_excluded_companies,
    record_company,
    save_company_directory,
)
from discover_h1b_portals import CONSULTANCY_BRANDS, NON_TECH_ENTITY_RE
from import_aggregator_companies import (
    US_FULL_STATE_RE,
    US_MAJOR_CITY_RE,
    US_STATE_STRICT_RE,
    build_existing_indexes,
    extract_workday_tenant,
    is_excluded_slug_or_name,
    normalize_root_for_dedup,
)
from scrape_jobs import EXCLUDED_SENIORITY_RE, is_excluded_company, is_excluded_location, is_mle_role

OPEN_JOBS_SLUGS_URL = "https://raw.githubusercontent.com/elliottdehn/open-jobs/main/slugs.json"
RD_WORKDAY_URL = "https://raw.githubusercontent.com/Riley-Dorrington/job-board-aggregator/main/data/workday_companies.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

US_EXPLICIT_RE = re.compile(
    r"\b(?:united\s+states|u\.s\.a\.?|usa|us[\s-]+remote|remote[\s,\-–—(]+(?:us|usa|u\.s\.|united\s+states)|"
    r"remote\s+in\s+(?:the\s+)?us|anywhere\s+in\s+(?:the\s+)?us|north\s+america\s*-\s*us)\b",
    re.IGNORECASE,
)

# Extra global-crawl non-tech / local-gov / healthcare / hospitality / staffing / university / defense filters
EXTRA_NON_TECH_RE = re.compile(
    r"\b(?:hospital|health\s*system|medical\s*center|health\s*center|regional\s*medical|"
    r"clinic|clinics|children'?s\s+hospital|memorial\s+health|mercy\s+health|baptist\s+health|"
    r"methodist\s+health|adventist|catholic\s+health|university|college|seminary|academy|"
    r"school\s+district|public\s+schools?|charter\s+school|k-?12|isd\b|county\s+of|city\s+of|"
    r"town\s+of|village\s+of|state\s+of|commonwealth\s+of|municipality|transit\s+authority|"
    r"housing\s+authority|water\s+authority|port\s+authority|police|sheriff|corrections|"
    r"fire\s+department|church|ministries|diocese|archdiocese|ymca|ywca|goodwill|"
    r"salvation\s+army|red\s+cross|habitat\s+for\s+humanity|united\s+way|boys\s+&\s+girls|"
    r"casino|resort|resorts|hotel|hotels|hospitality|restaurant|restaurants|dining|catering|"
    r"dental|dentistry|orthodontics|veterinary|animal\s+hospital|pet\s+care|funeral|"
    r"dealership|auto\s+group|automotive\s+group|motors\s+group|credit\s+union|fcu\b|"
    r"staffing|recruiting|recruitment|headhunting|executive\s+search|talent\s+acquisition|"
    r"talent\s+partners|talent\s+solutions|workforce\s+solutions|temp\s+agency|placement|"
    r"consulting|consultancy|consultants|advisory\s+group|law\s+firm|attorneys|legal\s+group|"
    r"accounting\s+firm|cpa\b|audit\s+firm|realty|real\s+estate\s+group|property\s+management|"
    r"homebuilders|construction|roofing|plumbing|hvac|landscaping|janitorial|cleaning\s+services|"
    r"security\s+guards|pest\s+control|waste\s+management|trucking|moving\s+company|"
    r"defense|aerospace|avionics|munitions|ordnance|ballistics|shipbuilding|armament|"
    r"space\s+systems|orbital|rocketry|missile|tactical|military|dod\b|govcon)\b",
    re.IGNORECASE,
)

# Pre-probe slug/tenant skip tokens for obvious universities, hospitals, local gov, staffing, defense
SLUG_SKIP_SUBSTRINGS = (
    "university", "college", "hospital", "healthcare", "medicalcenter", "healthsystem",
    "clinic", "school", "district", "county", "cityof", "stateof", "staffing", "recruiting",
    "recruitment", "consult", "infotech", "softech", "softek", "infotek", "creditunion",
    "church", "ymca", "goodwill", "casino", "resort", "hotel", "dental", "veterinary",
    "roofing", "plumbing", "construction", "aerospace", "defense", "avionics", "ordnance",
    "munitions", "govcon", "talentgroup", "talentsolutions", "workforce", "hiringagency",
)

# Well-known university / gov / hospital Workday tenants (short codes that don't spell 'university')
SKIP_WD_TENANTS = {
    "harvard", "stanford", "cornell", "mit", "nyu", "columbia", "ucla", "umich", "upenn",
    "yale", "princeton", "duke", "emory", "vanderbilt", "northwestern", "uchicago",
    "georgetown", "usc", "psu", "osu", "tamu", "utaustin", "purdue", "indiana", "fsu",
    "ufl", "asu", "wustl", "jhu", "cmu", "rice", "brown", "dartmouth", "tufts", "tulane",
    "brandeis", "lehigh", "drexel", "temple", "villanova", "baylor", "smu", "tcu",
    "clemson", "auburn", "lsu", "utk", "uky", "wvu", "ucf", "usf", "fiu", "gsu", "gmu",
    "vcu", "jmu", "odu", "ecu", "ncsu", "unc", "uva", "vt", "umd", "umbc", "rutgers",
    "njit", "umass", "uconn", "uvm", "unh", "uri", "maine", "msu", "uiowa", "ku", "kstate",
    "mizzou", "unl", "ou", "okstate", "ttuhsc", "uth", "utmb", "utsw", "utsouthwestern",
    "mdanderson", "mayoclinic", "clevelandclinic", "mountsinai", "cedars", "kaiser",
    "sutterhealth", "intermountain", "ascension", "providence", "commonspirit", "hca",
    "tenet", "uhs", "northwell", "nyulangone", "massgeneralbrigham", "upmc", "geisinger",
    "ochsner", "baylorscottwhite", "memorialhermann", "texaschildrens", "chop", "bch",
    "stjude", "danafarber", "mskcc", "fredhutch", "scripps", "sharp", "hoag", "wellstar",
    "piedmont", "atriumhealth", "novant", "sentara", "inova", "medstar", "lifebridge",
    "christiana", "rwjbh", "hackensackmeridian", "atlantichealth", "virtua", "jefferson",
    "pennmedicine", "pennstatehealth", "ahn", "uhhospitals", "metrohealth", "osuhealth",
    "corewellhealth", "henryford", "trinityhealth", "advocatehealth", "northwesternmedicine",
    "rush", "uchicagomedicine", "froedtert", "uwhealth", "fairview", "allina", "healthpartners",
    "sanfordhealth", "avera", "bjc", "mercy", "ssmhealth", "integris", "bannerhealth",
    "honorhealth", "dignityhealth", "renown", "multicare", "swedish", "ohsu", "legacyhealth",
    "peacehealth", "stlukes", "boise", "caltech", "ucsf", "ucsd", "ucdavis", "uci", "ucsb",
    "ucsc", "ucr", "ucmerced", "berkeley", "csu", "calstate", "sfsu", "sjsu", "sdsu",
    "csulb", "csuf", "csun", "cpp", "calpoly", "byu", "utah", "usu", "unlv", "unr",
    "unm", "ua", "nau", "cu", "colostate", "du", "uwyo", "montana", "uidaho", "wsu",
    "uw", "uoregon", "oregonstate", "pdx", "wwu", "ewu", "cwu", "gonzaga", "seattleu",
    "usfca", "scu", "lmu", "pepperdine", "chapman", "oxy", "pomona", "cmc", "hmc",
    "miami", "nova", "stetson", "rollins", "emoryhealthcare", "musc", "vumc", "ukhc",
    "uab", "uams", "ummc", "lcmc", "childrens", "shriners", "va", "usps", "amtrak",
    "icf", "thales", "bae", "baesystems", "raytheon", "rtx", "lockheed", "lmt", "ngc",
    "northrop", "gd", "gdit", "gdms", "boeing", "l3harris", "leidos", "saic", "caci",
    "boozallen", "bah", "mantech", "peraton", "amentum", "vectrus", "v2x", "parsons",
    "kbr", "jacobs", "aecom", "stantec", "wsp", "hdr", "bechtel", "fluor", "kiewit",
    "turner", "skanska", "dpr", "henselphelps", "mortenson", "gilbane", "clark",
    "spacex", "blueorigin", "rocketlab", "relativity", "firefly", "anduril", "palantir",
    "shieldai", "epirus", "saronic", "hadrian", "mach", "castelion", "chaoticmoon",
    "deloitte", "pwc", "ey", "kpmg", "accenture", "mckinsey", "bcg", "bain", "slalom",
    "capgemini", "cognizant", "infosys", "wipro", "tcs", "hcl", "hcltech", "techmahindra",
    "ltimindtree", "mphasis", "virtusa", "hexaware", "nttdata", "epam", "globallogic",
    "perficient", "genpact", "dxc", "atos", "conduent", "randstad", "adecco", "manpower",
    "roberthalf", "kelly", "kforce", "teksystems", "allegis", "insightglobal", "aerotek",
    "actalent", "astoncarter", "apexsystems", "collabera", "hclamerica", "perspecta",
    "mitre", "rand", "sri", "battelle", "llnl", "lanl", "sandia", "ornl", "anl", "bnl",
    "pnnl", "inl", "nrel", "fnal", "slac", "jpl", "apl", "lincolnlab", "swri", "rti",
    "westat", "abt", "mathematica", "air", "norc", "urban", "brookings", "pew",
    "walmart", "qualcomm", "comcast", "dell", "lendingclub", "discover",
}

_WD_BAD_SITE_TOKENS = (
    "intern", "campus", "college", "student", "grad", "australia", "poland", "india",
    "china", "japan", "brazil", "mexico", "france", "germany", "spain", "uk", "canada",
    "emea", "apac", "latam", "europe", "asia", "singapore", "ireland", "netherlands",
    "sweden", "norway", "denmark", "finland", "italy", "portugal", "belgium", "austria",
    "switzerland", "czech", "romania", "hungary", "israel", "dubai", "uae", "africa",
    "non-workday", "private", "nonpublic", "internal", "_in", "_ph", "_mx", "_br", "_cn",
    "_jp", "_uk", "_de", "_fr", "_es", "_it", "_nl", "_pl", "_ca", "_au", "store",
    "retail", "hourly", "warehouse", "driver", "clinic", "nurse", "physician", "faculty",
    "staff", "alumni", "temp", "contractor", "referrals", "broadbean", "agency", "contingent",
    "confidential", "executive_recruiting", "displaced", "citgov",
)

_WD_SHARD_LOCKS: dict[str, threading.Lock] = defaultdict(threading.Lock)
_WD_SHARD_LAST: dict[str, float] = defaultdict(float)


def is_strict_us_location(loc: str) -> bool:
    """Requires positive US evidence AND passes is_excluded_location."""
    if not loc or not isinstance(loc, str):
        return False
    if is_excluded_location(loc):
        return False
    return bool(
        US_EXPLICIT_RE.search(loc)
        or US_STATE_STRICT_RE.search(loc)
        or US_FULL_STATE_RE.search(loc)
        or US_MAJOR_CITY_RE.search(loc)
    )


def is_excluded_entity(name: str, slug: str = "") -> bool:
    """Strict filter against IT staffing/WITCH, consultancies, defense/space, hospitals, schools, gov."""
    combined = f"{name} {slug}".strip()
    if not combined:
        return True
    low_name = (name or "").lower()
    low_slug = re.sub(r"[^a-z0-9]", "", (slug or "").lower())
    if low_slug in SKIP_WD_TENANTS:
        return True
    if any(tok in low_slug for tok in SLUG_SKIP_SUBSTRINGS):
        return True
    if is_excluded_company(name) or is_excluded_slug_or_name(name):
        return True
    if slug and (is_excluded_company(slug) or is_excluded_slug_or_name(slug)):
        return True
    if NON_TECH_ENTITY_RE.search(name) or EXTRA_NON_TECH_RE.search(name):
        return True
    if any(cb in low_name for cb in CONSULTANCY_BRANDS):
        return True
    return False


def slug_to_display_name(slug: str) -> str:
    clean = re.sub(r"[-_]+", " ", (slug or "").strip()).strip()
    if not clean:
        return slug
    # Split camelCase if present
    clean = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", clean)
    return clean.title() if clean.islower() or clean.isupper() else clean


def is_active_us_tech_title(title: str) -> bool:
    if not title:
        return False
    if EXCLUDED_SENIORITY_RE.search(title):
        return False
    return is_mle_role(title)


def load_open_jobs_slugs() -> dict:
    local_slugs = os.path.join(SCRIPT_DIR, "auto_apply", "scratch", "open-jobs", "slugs.json")
    if os.path.exists(local_slugs):
        print(f"[open-jobs] Loading local {local_slugs}...", flush=True)
        with open(local_slugs, "r", encoding="utf-8") as f:
            return json.load(f)
    print("[open-jobs] Downloading slugs.json from GitHub...", flush=True)
    req = urllib.request.Request(OPEN_JOBS_SLUGS_URL, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def load_rd_workday_map() -> dict[str, list[tuple[str, str]]]:
    print("[Riley-Dorrington] Downloading exact Workday site_id registry...", flush=True)
    req = urllib.request.Request(RD_WORKDAY_URL, headers=HEADERS)
    wd_map: dict[str, list[tuple[str, str]]] = defaultdict(list)
    with urllib.request.urlopen(req, timeout=25) as r:
        for row in json.loads(r.read().decode("utf-8")):
            p = row.split("|")
            if len(p) == 3:
                tenant, wd, site = p[0].lower(), p[1].lower(), p[2]
                if not any(b in site.lower() for b in _WD_BAD_SITE_TOKENS):
                    wd_map[tenant].append((wd, site))
    print(f"  Loaded {len(wd_map)} clean Workday tenants with exact site_ids.", flush=True)
    return wd_map


def probe_smartrecruiters(slug: str) -> dict | None:
    if is_excluded_entity(slug, slug):
        return None
    url = f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(slug)}/postings?limit=50&country=us"
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=7) as r:
            d = json.loads(r.read().decode("utf-8"))
        content = d.get("content") or []
        if not content:
            return None
        name = ((content[0].get("company") or {}).get("name") or "").strip() or slug_to_display_name(slug)
        if is_excluded_entity(name, slug):
            return None
        us_tech = 0
        for p in content:
            loc_obj = p.get("location") or {}
            country = (loc_obj.get("country") or "").strip().lower()
            city = (loc_obj.get("city") or "").strip()
            region = (loc_obj.get("region") or "").strip()
            loc_str = f"{city}, {region}, {country.upper()}".strip(", ")
            if country != "us":
                continue
            if is_excluded_location(loc_str):
                continue
            if is_active_us_tech_title(p.get("name", "")):
                us_tech += 1
        if us_tech <= 0:
            return None
        return {
            "display_name": name,
            "slug": slug,
            "ats": "SmartRecruiters",
            "career_url": f"https://jobs.smartrecruiters.com/{slug}",
            "live_jobs": int(d.get("totalFound", len(content))),
            "us_tech_jobs": us_tech,
        }
    except Exception:
        return None


def probe_ashby(slug: str) -> dict | None:
    if is_excluded_entity(slug, slug):
        return None
    jobs = []
    org_name = ""
    try:
        req = urllib.request.Request(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=7) as r:
            d = json.loads(r.read().decode("utf-8"))
        jobs = d.get("jobs") or []
    except Exception:
        # GraphQL fallback for Ashby boards where REST returns 403/404
        try:
            gql = json.dumps({
                "operationName": "ApiJobBoardWithTeams",
                "variables": {"organizationHostedJobsPageName": slug},
                "query": (
                    "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { "
                    "jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { "
                    "jobPostings { title locationName secondaryLocations { locationName } } } }"
                ),
            }).encode()
            req = urllib.request.Request(
                "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams",
                data=gql,
                headers={**HEADERS, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=7) as r:
                jb = (json.loads(r.read().decode("utf-8")).get("data") or {}).get("jobBoard") or {}
            for p in jb.get("jobPostings") or []:
                locs = [p.get("locationName") or ""] + [
                    (sl.get("locationName") or "") for sl in (p.get("secondaryLocations") or [])
                ]
                jobs.append({"title": p.get("title", ""), "location": " | ".join(x for x in locs if x)})
        except Exception:
            return None

    if not jobs:
        return None
    name = org_name or slug_to_display_name(slug)
    if is_excluded_entity(name, slug):
        return None

    us_tech = 0
    for j in jobs:
        if not is_active_us_tech_title(j.get("title", "")):
            continue
        loc = j.get("location", "") or ""
        sec = j.get("secondaryLocations") or []
        all_locs = [loc] + [(s.get("location", "") if isinstance(s, dict) else str(s)) for s in sec]
        if any(is_strict_us_location(l) for l in all_locs):
            us_tech += 1
    if us_tech <= 0:
        return None
    return {
        "display_name": name,
        "slug": slug,
        "ats": "Ashby",
        "career_url": f"https://jobs.ashbyhq.com/{slug}",
        "live_jobs": len(jobs),
        "us_tech_jobs": us_tech,
    }


def probe_lever(slug: str) -> dict | None:
    if is_excluded_entity(slug, slug):
        return None
    try:
        req = urllib.request.Request(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=7) as r:
            jobs = json.loads(r.read().decode("utf-8"))
        if not isinstance(jobs, list) or not jobs:
            return None
        name = slug_to_display_name(slug)
        if is_excluded_entity(name, slug):
            return None
        us_tech = 0
        for j in jobs:
            if not is_active_us_tech_title(j.get("text", "")):
                continue
            cats = j.get("categories") or {}
            loc = cats.get("location", "") or ""
            country = (j.get("country") or "").strip().upper()
            all_locs = cats.get("allLocations") or [loc]
            if country == "US" and not is_excluded_location(loc):
                us_tech += 1
            elif any(is_strict_us_location(l) for l in all_locs):
                us_tech += 1
        if us_tech <= 0:
            return None
        return {
            "display_name": name,
            "slug": slug,
            "ats": "Lever",
            "career_url": f"https://jobs.lever.co/{slug}",
            "live_jobs": len(jobs),
            "us_tech_jobs": us_tech,
        }
    except Exception:
        return None


_GH_LOCK = threading.Lock()
_GH_LAST = 0.0


def probe_greenhouse(slug: str) -> dict | None:
    global _GH_LAST
    if is_excluded_entity(slug, slug):
        return None
    jobs = None
    for attempt in range(3):
        with _GH_LOCK:
            now = time.monotonic()
            wait = 0.055 - (now - _GH_LAST)
            if wait > 0:
                time.sleep(wait)
            _GH_LAST = time.monotonic()
        try:
            req = urllib.request.Request(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs", headers=HEADERS)
            with urllib.request.urlopen(req, timeout=7) as r:
                jobs = (json.loads(r.read().decode("utf-8"))).get("jobs") or []
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(3.0 * (attempt + 1))
                continue
            return None
        except Exception:
            return None
    if not jobs:
        return None
    us_tech = 0
    for j in jobs:
        if not is_active_us_tech_title(j.get("title", "")):
            continue
        loc = (j.get("location") or {}).get("name", "") or ""
        if is_strict_us_location(loc):
            us_tech += 1
    if us_tech <= 0:
        return None
    # Only fetch board metadata if >= 1 active US tech job passed!
    name = slug_to_display_name(slug)
    try:
        mr = urllib.request.urlopen(
            urllib.request.Request(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}", headers=HEADERS),
            timeout=6,
        )
        gh_name = (json.loads(mr.read().decode("utf-8")).get("name") or "").strip()
        if gh_name:
            name = gh_name
    except Exception:
        pass
    if is_excluded_entity(name, slug):
        return None
    return {
        "display_name": name,
        "slug": slug,
        "ats": "Greenhouse",
        "career_url": f"https://job-boards.greenhouse.io/{slug}",
        "live_jobs": len(jobs),
        "us_tech_jobs": us_tech,
    }


def _wd_discover_sites_robots(host: str) -> list[str]:
    """Discovers Workday career site_ids via /robots.txt (open-jobs technique)."""
    try:
        req = urllib.request.Request(f"https://{host}/robots.txt", headers={"User-Agent": "open-jobs/0.1"})
        with urllib.request.urlopen(req, timeout=5) as r:
            text = r.read().decode("utf-8", errors="replace")
        sites = []
        not_sites = {"refreshfacet", "events", "wday", "robots.txt"}
        for line in text.splitlines():
            m = re.match(r"^\s*(Allow|Sitemap)\s*:\s*(\S+)", line, re.IGNORECASE)
            if not m:
                continue
            kind, val = m.group(1).lower(), m.group(2)
            site = ""
            if kind == "sitemap":
                sm = re.search(r"/([^/]+)/siteMap\.xml", val, re.IGNORECASE)
                if sm:
                    site = sm.group(1)
            else:
                am = re.match(r"^/([^/]+)/?$", val)
                if am:
                    site = am.group(1)
            if site and site.lower() not in not_sites and not any(b in site.lower() for b in _WD_BAD_SITE_TOKENS):
                if site not in sites:
                    sites.append(site)
        return sites
    except Exception:
        return []


def _wd_shard_pace(wd: str, delay: float = 0.28):
    with _WD_SHARD_LOCKS[wd]:
        now = time.monotonic()
        wait = delay - (now - _WD_SHARD_LAST[wd])
        if wait > 0:
            time.sleep(wait)
        _WD_SHARD_LAST[wd] = time.monotonic()


def _wd_check_detail_us(tenant: str, wd: str, site: str, external_path: str) -> bool:
    if not external_path:
        return False
    _wd_shard_pace(wd, 0.25)
    det_url = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{external_path}"
    hdrs = {
        **HEADERS,
        "Origin": f"https://{tenant}.{wd}.myworkdayjobs.com",
        "Referer": f"https://{tenant}.{wd}.myworkdayjobs.com/{site}",
    }
    try:
        with urllib.request.urlopen(urllib.request.Request(det_url, headers=hdrs), timeout=6) as r:
            d = json.loads(r.read().decode("utf-8"))
        info = d.get("jobPostingInfo") or {}
        locs = [str(info.get("location") or "")] + [str(x) for x in (info.get("additionalLocations") or [])]
        return any(is_strict_us_location(l) for l in locs if l)
    except Exception:
        return False


def probe_workday(host: str, rd_wd_map: dict[str, list[tuple[str, str]]]) -> dict | None:
    clean_host = host.lower().strip()
    if clean_host.startswith("2f"):
        clean_host = clean_host[2:]
    parts = clean_host.split(".")
    if len(parts) < 3:
        return None
    tenant, wd = parts[0], parts[1]
    if is_excluded_entity(tenant, tenant):
        return None

    # Resolve site_ids: Riley-Dorrington exact registry first, else robots.txt, else common US defaults
    rd_sites = [site for r_wd, site in rd_wd_map.get(tenant, []) if r_wd == wd and not any(b in site.lower() for b in _WD_BAD_SITE_TOKENS)]
    if not rd_sites and tenant in rd_wd_map:
        rd_sites = [site for _, site in rd_wd_map[tenant] if not any(b in site.lower() for b in _WD_BAD_SITE_TOKENS)]
    if not rd_sites:
        _wd_shard_pace(wd, 0.25)
        rd_sites = _wd_discover_sites_robots(clean_host)
    if not rd_sites and wd in ("wd1", "wd5", "wd12"):
        rd_sites = [tenant, "External", "Careers"]
    if not rd_sites:
        return None

    # Prioritize best corporate external site (max 2 per tenant)
    rd_sites_sorted = sorted(
        list(dict.fromkeys(rd_sites)),
        key=lambda s: (
            0 if any(k in s.lower() for k in ("external", "career", "search", "jobs", tenant)) else 1,
            len(s),
        ),
    )[:2]

    for site in rd_sites_sorted:
        cxs = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
        hdrs = {
            **HEADERS,
            "Content-Type": "application/json",
            "Origin": f"https://{tenant}.{wd}.myworkdayjobs.com",
            "Referer": f"https://{tenant}.{wd}.myworkdayjobs.com/{site}",
        }
        best_total = 0
        us_tech = 0
        site_dead = False
        for term in ("engineer", "developer"):
            body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}).encode()
            d = None
            for attempt in range(2):
                _wd_shard_pace(wd, 0.28)
                try:
                    req = urllib.request.Request(cxs, data=body, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=6) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt == 0:
                        time.sleep(2.5)
                        continue
                    site_dead = True
                    break
                except Exception:
                    site_dead = True
                    break
            if site_dead or not d:
                break
            postings = d.get("jobPostings") or []
            total = int(d.get("total", len(postings)))
            best_total = max(best_total, total)
            detail_checks = 0
            for p in postings:
                title = p.get("title", "") or ""
                loc = p.get("locationsText", "") or ""
                if not is_active_us_tech_title(title):
                    continue
                if is_strict_us_location(loc):
                    us_tech += 1
                elif "locations" in loc.lower() and detail_checks < 2:
                    detail_checks += 1
                    if _wd_check_detail_us(tenant, wd, site, p.get("externalPath") or ""):
                        us_tech += 1
            if us_tech > 0:
                break
        if us_tech > 0:
            name = slug_to_display_name(tenant)
            return {
                "display_name": name,
                "slug": tenant,
                "ats": "Workday",
                "career_url": f"https://{tenant}.{wd}.myworkdayjobs.com/{site}",
                "live_jobs": best_total,
                "us_tech_jobs": us_tech,
            }
    return None


def run_sweep(ats_list: list[str], out_dir: str, apply: bool = False) -> dict[str, list[dict]]:
    os.makedirs(out_dir, exist_ok=True)
    dir_data = load_company_directory()
    existing = dir_data.get("companies", {})
    existing_urls, existing_ats_slugs, existing_wd_tenants = build_existing_indexes(existing)

    oj = load_open_jobs_slugs()["ats"]
    rd_wd_map = load_rd_workday_map() if "workday" in ats_list else {}

    all_results: dict[str, list[dict]] = {}

    def _run_pool(ats_key: str, label: str, items: list[str], fn, workers: int):
        print(f"\n=== [{label}] Probing {len(items)} net-new candidates (workers={workers}) ===", flush=True)
        found = []
        done = 0
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fn, it): it for it in items}
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    found.append(res)
                done += 1
                if done % 200 == 0 or done == len(items):
                    dt = time.monotonic() - t0
                    print(f"  [{label}] {done}/{len(items)} probed | {len(found)} verified US tech | {dt:.0f}s", flush=True)
        found.sort(key=lambda x: (x["us_tech_jobs"], x["live_jobs"]), reverse=True)
        ckpt = os.path.join(out_dir, f"oj_{ats_key}.json")
        with open(ckpt, "w", encoding="utf-8") as f:
            json.dump(found, f, indent=2)
        print(f"  [{label}] Saved {len(found)} verified portals -> {ckpt}", flush=True)
        all_results[ats_key] = found

    if "smartrecruiters" in ats_list:
        sr_existing = {s for a, s in existing_ats_slugs if a == "SmartRecruiters"}
        sr_seen = set()
        sr_cands = []
        for s in oj.get("smartrecruiters", []):
            sl = s.lower()
            if sl not in sr_existing and sl not in sr_seen and not is_excluded_entity(s, s):
                sr_seen.add(sl)
                sr_cands.append(s)
        _run_pool("smartrecruiters", "SmartRecruiters", sr_cands, probe_smartrecruiters, workers=16)

    if "ashby" in ats_list:
        ash_existing = {s for a, s in existing_ats_slugs if a == "Ashby"}
        ash_seen = set()
        ash_cands = []
        for s in oj.get("ashby", []):
            sl = s.lower()
            if sl not in ash_existing and sl not in ash_seen and not is_excluded_entity(s, s):
                ash_seen.add(sl)
                ash_cands.append(s)
        _run_pool("ashby", "Ashby", ash_cands, probe_ashby, workers=16)

    if "lever" in ats_list:
        lev_existing = {s for a, s in existing_ats_slugs if a == "Lever"}
        lev_seen = set()
        lev_cands = []
        for s in oj.get("lever", []):
            sl = s.lower()
            if sl not in lev_existing and sl not in lev_seen and not is_excluded_entity(s, s):
                lev_seen.add(sl)
                lev_cands.append(s)
        _run_pool("lever", "Lever", lev_cands, probe_lever, workers=16)

    if "greenhouse" in ats_list:
        gh_existing = {s for a, s in existing_ats_slugs if a == "Greenhouse"}
        gh_seen = set()
        gh_cands = []
        for s in oj.get("greenhouse", []):
            sl = s.lower()
            if sl not in gh_existing and sl not in gh_seen and not is_excluded_entity(s, s):
                gh_seen.add(sl)
                gh_cands.append(s)
        _run_pool("greenhouse", "Greenhouse", gh_cands, probe_greenhouse, workers=8)

    if "workday" in ats_list:
        wd_seen = set(existing_wd_tenants)
        wd_cands = []
        for host in oj.get("workday", []):
            ch = host.lower().strip()
            if ch.startswith("2f"):
                ch = ch[2:]
            if "." not in ch:
                continue
            tenant = ch.split(".")[0]
            if tenant in wd_seen or is_excluded_entity(tenant, tenant):
                continue
            wd_seen.add(tenant)
            wd_cands.append(ch)
        _run_pool("workday", "Workday", wd_cands, lambda h: probe_workday(h, rd_wd_map), workers=12)

    total_found = sum(len(v) for v in all_results.values())
    print("\n" + "=" * 70)
    print(f"[open-jobs Sweep Complete] Total verified live US tech portals: {total_found}")
    for k, v in all_results.items():
        top5 = [f"{x['display_name']} ({x['us_tech_jobs']})" for x in v[:5]]
        print(f"  {k:16s}: {len(v):4d} | top: {', '.join(top5)}")
    print("=" * 70)

    if not apply:
        print("\n[Dry Run] Checkpoints saved. Review and pass --apply to merge into companies.json.")
        return all_results

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seen_urls = set(existing_urls)
    seen_wd = set(existing_wd_tenants)
    added = 0
    for ats_key, items in all_results.items():
        for item in items:
            norm_url = normalize_root_for_dedup(item["career_url"])
            wd_t = extract_workday_tenant(norm_url) if item["ats"] == "Workday" else ""
            ckey = normalize_company_key(item["display_name"])
            if ckey in dir_data["companies"] or norm_url in seen_urls or (wd_t and wd_t in seen_wd):
                continue
            if record_company(
                item["display_name"],
                item["career_url"],
                date_seen=today,
                ats_hint=item["ats"],
                directory_data=dir_data,
            ):
                if ckey in dir_data["companies"]:
                    dir_data["companies"][ckey]["total_jobs_seen"] = max(1, item["live_jobs"])
                seen_urls.add(norm_url)
                if wd_t:
                    seen_wd.add(wd_t)
                added += 1
    prune_excluded_companies(dir_data)
    save_company_directory(dir_data)
    print(f"\n[OK] Merged {added} verified US tech portals. New companies.json total: {len(dir_data['companies'])}")
    return all_results


def main():
    parser = argparse.ArgumentParser(description="Harvest verified US tech portals from elliottdehn/open-jobs")
    parser.add_argument(
        "--ats",
        nargs="+",
        default=["smartrecruiters", "ashby", "lever", "greenhouse", "workday"],
        choices=["smartrecruiters", "ashby", "lever", "greenhouse", "workday"],
        help="ATS platforms to sweep",
    )
    parser.add_argument(
        "--out-dir",
        default="open_jobs_checkpoints",
        help="Directory for per-ATS JSON checkpoints",
    )
    parser.add_argument("--apply", action="store_true", help="Merge verified results into companies.json")
    args = parser.parse_args()
    run_sweep(args.ats, out_dir=args.out_dir, apply=args.apply)


if __name__ == "__main__":
    main()
