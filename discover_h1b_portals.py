#!/usr/bin/env python3
"""
discover_h1b_portals.py — High-Signal US H-1B Sponsor ATS Portal Discovery.

Reads official USCIS H-1B Employer Data Hub CSV export(s), aggregates approvals
per normalized employer brand, strictly filters out consultancies/staffing/WITCH,
universities/hospitals/schools, defense/space/government, and companies already
in companies.json, joins against known Greenhouse/Ashby/Lever/Workday portal
registries for exact Workday tenant|wdX|site resolution, and live-probes each
candidate ATS API to confirm active US engineering postings.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import json
import os
import re
import sys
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
from import_aggregator_companies import (
    build_existing_indexes,
    extract_workday_tenant,
    is_excluded_slug_or_name,
    normalize_root_for_dedup,
)
from scrape_jobs import is_excluded_company, is_excluded_location, is_mle_role

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

AGG_RAW_BASE = "https://raw.githubusercontent.com/Riley-Dorrington/job-board-aggregator/main/data"

# Non-tech / non-corporate NAICS prefixes to exclude upfront
EXCLUDED_NAICS = {"11", "21", "23", "61", "62", "71", "72", "81", "92"}

# Known IT outsourcing / WITCH / staffing / Big-4 consulting / non-software engineering firms
CONSULTANCY_BRANDS = {
    "tata consultancy", "infosys", "cognizant", "hcl america", "hcl global", "wipro",
    "capgemini", "ltimindtree", "mindtree", "tech mahindra", "mphasis", "compunnel",
    "randstad", "virtusa", "hexaware", "ntt data", "ust global", "persistent systems",
    "zensar", "coforge", "citiustech", "htc global", "birlasoft", "perficient", "epam",
    "globallogic", "nagarro", "luxoft", "cyient", "kpit", "deloitte", "ernst young",
    "pwc", "pricewaterhousecoopers", "kpmg", "accenture", "mckinsey", "boston consulting",
    "bain", "grant thornton", "rsm us", "bdo usa", "slalom", "guidehouse", "avanade",
    "alixpartners", "a t kearney", "collabera", "teksystems", "kforce", "robert half",
    "kelly services", "adecco", "modis", "beacon hill", "experis", "atos", "syntel",
    "dxc", "genpact", "exlservice", "majesco", "xoriant", "infogain", "marlabs",
    "prolifics", "ness usa", "brillio", "tavant", "nisum", "tredence", "fractal analytics",
    "tiger analytics", "quantiphi", "incedo", "latentview", "happiest minds", "valuelabs",
    "cybage", "aspire systems", "innova solutions", "prodapt", "speridian", "synechron",
    "zs associates", "concentrix", "prokarma", "infostretch", "apexon", "technosoft",
    "galaxe", "cigniti", "intelliswift", "altimetrik", "consultadd", "mouri tech",
    "yash technologies", "r systems", "3i infotech", "itc infotech", "fpt usa",
    "cgi technologies", "l t technology", "lt technology", "tata elxsi", "tata technologies",
    "valuemomentum", "populus group", "erp analysts", "v soft", "mitchell martin",
    "epitec", "sapient", "publicis sapient", "infinite computer", "avco consulting",
    "pioneer consulting", "intellectt", "miracle software", "photon infotech",
    "system soft", "denken solutions", "collaborate solutions", "vastek", "veridic",
    "swanktek", "tek leaders", "emonics", "cyberthink", "digipulse", "slk america",
    "itech us", "ventois", "grandison", "diaspark", "headstrong", "orion systems",
    "astir", "eniac systems", "idexcel", "technumen", "american cybersystems",
    "intone networks", "coolsoft", "millennium software", "ls solutions", "syrainfotek",
    "visionet", "orpine", "reliable software", "cyma systems", "svk systems",
    "e giants", "cognier", "career soft", "intraedge", "saama", "i5 tech", "mican",
    "fusion plus", "bitwise", "conflux", "v3tech", "lex nimble", "cnsi", "clientserver",
    "itlize", "gp technologies", "mythri", "kastech", "capital info", "metrix it",
    "d2sol", "techsmart", "tabner", "colsh", "caprus", "dataquad", "federal soft",
    "sparksoft", "logic planet", "paramount software", "siri infosolutions", "systechcorp",
    "appridat", "avani technology", "ricefw", "vsion", "california creative", "symphony",
    "inteliroute", "signature consultants", "kanap", "imr soft", "akshaya", "ler techforce",
    "premier it", "camelot integrated", "dataeconomy", "eliassen", "srs consulting",
    "hire it people", "analytics9", "first tek", "smartsoft", "mindquest", "gss infotech",
    "kyyba", "pyramid consulting", "sagitec", "exzac", "jnit", "kollasoft", "saturn tech",
    "smartworks", "quadrant resource", "quest global", "dvg tech", "gspann", "tekinvaderz",
    "sage it", "quest it", "applab", "indotronix", "infoshare", "solize", "cnet global",
    "inspirage", "collasys", "dataedge", "hallmark global", "raas infotek", "rei systems",
    "axiscades", "ilink systems", "advantis global", "amensys", "dotcom team", "ics global",
    "neo prism", "nitya software", "webilent", "saipsit", "tanisha systems", "galaxy i",
    "mygo consulting", "infomatics", "mi softech", "ipolarity", "softrams", "baanyan",
    "comprehensive resources", "inrika", "sapot", "caerusglobal", "hadiamondstar",
    "raven software", "servesys", "ssa tech", "vyzer", "mobile programming", "solution it",
    "cerebral technologies", "pamten", "quinnox", "svats", "aita consulting", "relevantz",
    "zifo", "dgn technologies", "arohak", "etouch", "gavs", "datanormus", "advithri",
    "etek it", "i3infotek", "lorhan", "microinfo", "allied informatics", "covant",
    "macrosoft", "object experts", "openlogix", "sai technologies", "source infotech",
    "technodeed", "teknatio", "usm business", "agreeya", "akvarr", "itspurs", "karwell",
    "mast technology", "sydata", "yashco", "covansys", "orchestra technology", "acetech",
    "lilli technology", "antra", "positive group", "delta system", "infovision", "isolve",
    "kaizen", "gyansys", "proficient business", "wizcom", "adroit associates", "isite",
    "technogen", "diversant", "indus group", "palnar", "piorion", "urpan", "humetis",
    "involgixs", "prelude systems", "srk systems", "taproot solutions", "anveta", "dataquest",
    "istream", "it trailblazers", "nk technolabs", "americloud", "agiletal", "hinduja tech",
    "ecovue", "friendly consultants", "it cats", "infoway", "litmus7", "aventerprise",
    "tektra", "econtenti", "intellyk", "tekassembly", "amiti consulting", "fidelis software",
    "ikon tech", "ip heights", "sira consulting", "spruce technology", "squad software",
    "suprasoft", "vitech systems", "apps solutions", "dako", "i28 technologies", "accelalpha",
    "addept", "digital scripts", "infodrive", "saicon", "techdata service", "vista applied",
    "wafts", "xtglobal", "risamsoft", "advanity", "infowave", "wb solutions", "sigma software",
    "skilltune", "adbakx", "maruthi", "nam technologies", "softcorp", "virat solutions",
    "xchanging", "egrove", "han it", "iflowsoft", "thought byte", "adaequare",
    "empower professionals", "imcs group", "pantar", "savi technologies", "ven soft", "vlink",
    "bhrigus", "cloudwick", "eateam", "ninfo", "saligram", "securekloud", "tekgence",
    "tekgroup", "arcus technologies", "exa data", "vyts", "sgs technologie", "mahaugha",
    "emaestro", "royal cyber", "byte link", "nam info", "apps associates", "ipivot",
    "metasofttech", "network objects", "pro tek", "tekskills", "dechen", "enquero",
    "prophecy consulting", "r3 technology", "caliber it", "cira infotech", "excelon",
    "genuineit", "i2u systems", "info keys", "savvy it", "xavient", "9logic", "brillius",
    "cis technologies", "digital management", "dpr solutions", "egen solutions", "genesis10",
    "nemo it", "netsec professionals", "renee systems", "satin solutions", "silicon staff",
    "unicon sciences", "waynsys", "comtrix", "visual technologies", "zensoft", "cynosure",
    "rapidit", "tek tree", "innominds", "american tech vision", "ikcon", "neumeric",
    "pyramid technology", "3s business", "anira", "intellativ", "minisoft", "vitosha",
    "code tech", "hyr global", "learnbeyond", "actalent", "adalitek", "sagarsoft", "codeforce",
    "allied business", "american unit", "meritious", "apolis", "abal technologies", "allagi",
    "aroghia", "atmecs", "chelsoft", "dynamic technology", "fortisview", "ispace", "maantic",
    "patton labs", "procal", "purple web", "softech", "sysintelli", "alrek", "byteware",
    "centraprise", "computek", "centillionz", "equi tek", "everest consulting", "greycell",
    "horizon softech", "neudesic", "nexzentek", "ramps", "riverpoint", "schrill",
    "select minds", "signature it", "sriven", "stellar it", "tangensis", "tango management",
    "vennison", "executive software", "united software", "methodica", "virtue group",
    "teckpros", "p2p softtek", "tek yantra", "alpha net", "amzur", "csxtech", "data affect",
    "global sumi", "infoville", "delart", "infocepts", "itg technologies", "ngtalenttech",
    "ramsai", "vejars", "brains technology", "e-emphasys", "eminent software", "intellibee",
    "vrn technologies", "cambridge technology", "fusion global", "namo technologies",
    "propelsys", "themathcompany", "compugain", "damian consulting", "dexperts", "lead it",
    "oriontek", "orrba", "softworld", "solutionsoft", "zillion", "10bits", "ait global",
    "anu software", "apex it", "delta computer", "dizer", "e3 global", "ioasiz",
    "it keysource", "om tek", "softcom", "summitworks", "tech tammina", "techdemocracy",
    "tek spikes", "tekorg", "xl softek", "stantec", "aecom", "wsp usa", "jacobs engineering",
    "hdr engineering", "kiewit", "bechtel", "burns & mcdonnell", "black & veatch",
    "thornton tomasetti", "gensler", "skidmore owings", "perkins will", "kohn pedersen",
    "hks inc", "hellmuth obata", "sasaki associates", "atkins north america", "worley",
    "turner townsend", "michael baker", "stv incorporated", "gannett fleming", "battelle",
    "ut battelle", "triad national", "fermi research", "lawrence livermore",
    "lawrence berkeley", "brookhaven national", "uchicago argonne", "ntess", "cohnreznick",
    "moss adams", "willis towers watson", "marsh mclennan", "arthur j gallagher", "merkle",
    "infosys bpm", "conduent", "gainwell", "eficens", "medpro", "thoughtworks", "infosys",
    "phdata", "singular analysts", "quanta technology", "iqvia", "labcorp",
    "thales", "icf", "st jude", "parexel", "worldwide clinical",
    "valtech", "astreya", "globe 2", "circle k", "simon markets",
}

NON_TECH_ENTITY_RE = re.compile(
    r"\b(?:university|college|school\s+district|public\s+sch|hospital|medical\s+center|"
    r"clinic|health\s+system|health\s+care|healthcare|physicians|rehab|rehabilitation|"
    r"national\s+lab|national\s+laboratory|national\s+institutes|department\s+of|dept\s+of|"
    r"research\s+foundation|cancer\s+center|cancer\s+institute|institute\s+of\s+technology|"
    r"alliance\s+for\s+sustainable|avionics|aerospace|defense|llp|pllc|staffing|recruiting|"
    r"recruitment|consultancy|consulting|consultants|infotech|softech|softek|infotek|"
    r"it\s+solutions|software\s+solutions|tech\s+solutions|it\s+services|software\s+services|"
    r"technology\s+services|computer\s+solutions|business\s+solutions|talent\s+solutions|"
    r"workforce|architects|engineering\s+group|construction|bottling|beef\s+company|"
    r"poultry|pharma|pharmaceuticals?|biomedical|therapeutics|biosciences|lifesciences|"
    r"independent\s+school|unified\s+school|school\s+board)\b",
    re.IGNORECASE,
)

# Big Tech / Custom / Known Excluded portals
KNOWN_CUSTOM_PORTALS = {
    "amazon", "google", "microsoft", "apple", "meta", "meta platforms", "facebook",
    "ibm", "oracle", "tesla", "intuit", "netflix", "atlassian", "palo alto networks",
    "fortinet", "docusign", "synopsys", "netapp", "nutanix", "sap", "texas instruments",
    "amd", "advanced micro devices", "akamai", "nvidia", "genesys", "affirm",
}

# Generic single-word prefixes that must NOT match unrelated single-word ATS tenants
GENERIC_FIRST_WORDS = {
    "american", "america", "national", "global", "united", "first", "western", "eastern",
    "southern", "northern", "pacific", "atlantic", "alliance", "general", "digital",
    "capital", "premier", "standard", "central", "horizon", "quantum", "singular",
    "quanta", "summit", "beacon", "vertex", "pinnacle", "insight", "worldwide",
    "liberty", "federal", "mutual", "advanced", "integrated", "enterprise",
    "strategic", "creative", "dynamic", "modern", "future", "smart", "clear", "prime",
    "cloud", "cyber", "micro", "macro", "metro", "inter", "multi", "trans", "social",
    "credit", "health", "energy", "power", "media", "group", "world", "north", "south",
    "black", "green", "white", "silver", "golden", "state", "union", "trust", "royal",
}

DISPLAY_NAME_OVERRIDES = {
    "t mobile": "T-Mobile",
    "blackrock": "BlackRock",
    "lowes": "Lowe's",
    "fis": "FIS",
    "transunion": "TransUnion",
    "guardian life insurance company of america": "Guardian Life",
    "bjs wholesale club": "BJ's Wholesale Club",
    "keybank": "KeyBank",
    "carmax": "CarMax",
    "dicks sporting goods": "Dick's Sporting Goods",
    "pros": "PROS",
    "payjoy": "PayJoy",
    "wellsky": "WellSky",
    "swa": "Southwest Airlines",
    "circle internet": "Circle Internet Financial",
    "beigene": "BeiGene",
    "formfactor": "FormFactor",
    "servicetitan": "ServiceTitan",
}


def extract_clean_brand(raw_employer: str) -> str:
    """Extracts a clean brand name from a USCIS legal name (strips only legal entity boilerplate)."""
    s = (raw_employer or "").strip()
    if not s:
        return ""
    m_dba = re.search(r"\b(?:d/?b/?a|d\s+b\s+a|a/?k/?a)\s+(.+)$", s, re.IGNORECASE)
    if m_dba and len(m_dba.group(1).strip()) >= 3:
        s = m_dba.group(1).strip()

    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\.com\b|\bcom\b(?=\s+(?:inc|llc|corp))", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[.,'\"]", " ", s)
    # Strip ONLY legal/geographic suffixes (preserve brand words like Bank, America, Motors, Networks)
    legal_re = re.compile(
        r"(?:\s*&\s*)?\b(?:incorporated|inc|llc|l\s+l\s+c|corp|corporation|ltd|limited|co|company|"
        r"companies|lp|l\s+p|llp|na|n\s+a|fsb|usa|u\s+s\s+a|us|u\s+s|north\s+america|united\s+states|"
        r"americas|holdings|holding|services|enterprise\s+services|operations|management|"
        r"national\s+association|associates|glbl|ces|rds|group|financial|corporate|products|"
        r"investment|stores|outdoor|solutions)\b\s*$",
        re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", s).strip()
    for _ in range(5):
        nxt = legal_re.sub("", cleaned).strip(" &-")
        if nxt == cleaned or len(nxt) < 2:
            break
        cleaned = nxt
    cleaned = re.sub(r"^the\s+", "", cleaned, flags=re.IGNORECASE).strip(" &-")
    return cleaned.title() if cleaned.isupper() else cleaned


def polish_display_name(name: str) -> str:
    return DISPLAY_NAME_OVERRIDES.get((name or "").strip().lower(), name)


def is_junk_h1b_employer(raw_employer: str, brand: str, naics_set: set[str]) -> bool:
    """Returns True if employer is non-tech, staffing/WITCH, defense/space, or university/hospital."""
    if not raw_employer or not brand or len(brand) < 2:
        return True
    if naics_set and all(n in EXCLUDED_NAICS for n in naics_set):
        return True
    raw_low = raw_employer.lower()
    brand_low = brand.lower()
    if brand_low in KNOWN_CUSTOM_PORTALS:
        return True
    if is_excluded_company(raw_employer) or is_excluded_company(brand):
        return True
    if is_excluded_slug_or_name(brand):
        return True
    if NON_TECH_ENTITY_RE.search(raw_employer):
        return True
    if any(cb in raw_low or cb in brand_low for cb in CONSULTANCY_BRANDS):
        return True
    return False


def load_aggregator_registries() -> dict:
    """Fetches Riley-Dorrington's exact ATS slug/Workday registries into fast lookup dicts."""
    print("[Registry] Loading exact ATS portal registries (Workday/Greenhouse/Ashby/Lever)...")
    regs = {"workday": defaultdict(list), "greenhouse": set(), "ashby": set(), "lever": set()}

    def _get(fname: str):
        req = urllib.request.Request(f"{AGG_RAW_BASE}/{fname}", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))

    for ats, fname in [
        ("workday", "workday_companies.json"),
        ("greenhouse", "greenhouse_companies.json"),
        ("ashby", "ashby_companies.json"),
        ("lever", "lever_companies.json"),
    ]:
        try:
            data = _get(fname)
            if ats == "workday":
                for row in data:
                    parts = row.split("|")
                    if len(parts) == 3:
                        tenant, wd, site = parts[0].lower(), parts[1].lower(), parts[2]
                        if not any(
                            bad in site.lower()
                            for bad in (
                                "intern", "campus", "college", "australia", "poland", "india",
                                "china", "japan", "brazil", "mexico", "france", "germany",
                                "spain", "uk", "canada", "emea", "apac", "non-workday",
                                "private", "nonpublic", "_in", "_ph",
                            )
                        ):
                            regs["workday"][tenant].append((wd, site))
            else:
                regs[ats] = {s.lower() for s in data if isinstance(s, str)}
        except Exception as e:
            print(f"  ⚠️ Could not load {fname}: {e}")

    print(
        f"  Loaded: Workday={len(regs['workday'])} tenants, GH={len(regs['greenhouse'])}, "
        f"Ashby={len(regs['ashby'])}, Lever={len(regs['lever'])}"
    )
    return regs


def load_h1b_csvs(csv_paths: list[str], min_approvals: int = 15) -> list[dict]:
    """Reads and aggregates USCIS H-1B CSV exports into filtered candidate brands."""
    agg: dict[str, dict] = defaultdict(
        lambda: {"brand": "", "raw_names": set(), "approvals": 0, "naics": set()}
    )

    for path in csv_paths:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                emp = (row.get("Employer") or "").strip()
                if not emp:
                    continue
                try:
                    init_a = int((row.get("Initial Approval") or "0").replace(",", "").strip() or 0)
                    cont_a = int((row.get("Continuing Approval") or "0").replace(",", "").strip() or 0)
                except ValueError:
                    continue
                approvals = init_a + cont_a
                if approvals <= 0:
                    continue
                brand = extract_clean_brand(emp)
                key = normalize_company_key(brand)
                if not key:
                    continue
                entry = agg[key]
                if not entry["brand"] or len(brand) < len(entry["brand"]):
                    entry["brand"] = brand
                entry["raw_names"].add(emp)
                entry["approvals"] += approvals
                naics = (row.get("NAICS") or "").strip()[:2]
                if naics:
                    entry["naics"].add(naics)

    filtered = []
    for key, info in agg.items():
        if info["approvals"] < min_approvals:
            continue
        if any(is_junk_h1b_employer(rn, info["brand"], info["naics"]) for rn in info["raw_names"]):
            continue
        filtered.append({
            "key": key,
            "brand": info["brand"],
            "approvals": info["approvals"],
            "naics": sorted(info["naics"]),
            "raw_sample": sorted(info["raw_names"])[0],
        })

    filtered.sort(key=lambda x: x["approvals"], reverse=True)
    return filtered


def _names_compatible(target_brand: str, observed_name: str) -> bool:
    if not observed_name:
        return True
    t_tokens = [w for w in re.findall(r"[a-z0-9]+", target_brand.lower()) if len(w) >= 2]
    o_tokens = [w for w in re.findall(r"[a-z0-9]+", observed_name.lower()) if len(w) >= 2]
    if not t_tokens or not o_tokens:
        return False
    # If first word is generic, require at least 2 matching tokens or full compact match
    if t_tokens[0] in GENERIC_FIRST_WORDS:
        return len(set(t_tokens) & set(o_tokens)) >= min(2, len(t_tokens))
    return t_tokens[0] == o_tokens[0] or "".join(t_tokens[:2]) in "".join(o_tokens)


def _slug_candidates(brand: str, allow_first_word: bool = False) -> list[str]:
    clean = re.sub(r"[^a-z0-9\s]", "", brand.lower()).strip()
    words = clean.split()
    if not words:
        return []
    cands = []
    options = [
        "".join(words),
        "-".join(words),
        "".join(words[:2]) if len(words) >= 2 else "",
    ]
    if allow_first_word and len(words) >= 2 and len(words[0]) >= 5 and words[0] not in GENERIC_FIRST_WORDS:
        options.append(words[0])
    # Special well-known short brands (e.g. "T Mobile" -> "tmobile", "At&T" -> "att", "Nxp" -> "nxp")
    for c in options:
        if c and len(c) >= 3 and c not in cands:
            cands.append(c)
    return cands


def probe_fast_ats(item: dict, regs: dict) -> dict | None:
    """Probes Greenhouse, Ashby (REST + GraphQL), Lever, and SmartRecruiters (no Workday)."""
    brand = item["brand"]
    slugs = _slug_candidates(brand, allow_first_word=False)
    if not slugs:
        return None

    # 1. Greenhouse (registry hit)
    for s in [x for x in slugs if x in regs["greenhouse"]]:
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs", headers=HEADERS),
                timeout=8,
            )
            jobs = json.loads(r.read().decode("utf-8")).get("jobs", [])
            if not jobs:
                continue
            meta_r = urllib.request.urlopen(
                urllib.request.Request(f"https://boards-api.greenhouse.io/v1/boards/{s}", headers=HEADERS),
                timeout=8,
            )
            gh_name = (json.loads(meta_r.read().decode("utf-8")).get("name") or "").strip()
            if not _names_compatible(brand, gh_name) or is_excluded_company(gh_name):
                continue
            us_tech = sum(
                1 for j in jobs
                if is_mle_role(j.get("title", "")) and not is_excluded_location((j.get("location") or {}).get("name", ""))
            )
            if us_tech > 0:
                return {
                    **item,
                    "display_name": gh_name or brand,
                    "ats": "Greenhouse",
                    "career_url": f"https://job-boards.greenhouse.io/{s}",
                    "live_jobs": len(jobs),
                    "tech_jobs": us_tech,
                }
        except Exception:
            pass

    # 2. Ashby (registry hit — REST with GraphQL fallback)
    for s in [x for x in slugs if x in regs["ashby"]]:
        jobs = []
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(f"https://api.ashbyhq.com/posting-api/job-board/{s}", headers=HEADERS),
                timeout=8,
            )
            jobs = json.loads(r.read().decode("utf-8")).get("jobs", [])
        except Exception:
            try:
                gql = json.dumps({
                    "operationName": "ApiJobBoardWithTeams",
                    "variables": {"organizationHostedJobsPageName": s},
                    "query": "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { jobPostings { title locationName } } }",
                }).encode()
                gr = urllib.request.urlopen(
                    urllib.request.Request(
                        "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams",
                        data=gql,
                        headers={**HEADERS, "Content-Type": "application/json"},
                    ),
                    timeout=8,
                )
                jb = (json.loads(gr.read().decode("utf-8")).get("data") or {}).get("jobBoard") or {}
                jobs = [{"title": p.get("title", ""), "location": p.get("locationName", "")} for p in (jb.get("jobPostings") or [])]
            except Exception:
                jobs = []
        if jobs:
            us_tech = sum(
                1 for j in jobs
                if is_mle_role(j.get("title", "")) and not is_excluded_location(j.get("location", ""))
            )
            if us_tech > 0:
                return {
                    **item,
                    "display_name": brand,
                    "ats": "Ashby",
                    "career_url": f"https://jobs.ashbyhq.com/{s}",
                    "live_jobs": len(jobs),
                    "tech_jobs": us_tech,
                }

    # 3. Lever (registry hit)
    for s in [x for x in slugs if x in regs["lever"]]:
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(f"https://api.lever.co/v0/postings/{s}?mode=json", headers=HEADERS),
                timeout=8,
            )
            jobs = json.loads(r.read().decode("utf-8"))
            if not isinstance(jobs, list) or not jobs:
                continue
            us_tech = sum(
                1 for j in jobs
                if is_mle_role(j.get("text", "")) and not is_excluded_location((j.get("categories") or {}).get("location", ""))
            )
            if us_tech > 0:
                return {
                    **item,
                    "display_name": brand,
                    "ats": "Lever",
                    "career_url": f"https://jobs.lever.co/{s}",
                    "live_jobs": len(jobs),
                    "tech_jobs": us_tech,
                }
        except Exception:
            pass

    # 4. SmartRecruiters (direct API check for high-volume H-1B sponsors >= 40 approvals)
    if item["approvals"] >= 40:
        sr_slugs = list(dict.fromkeys([
            "".join(w.capitalize() for w in re.findall(r"[a-z0-9]+", brand.lower())),
            slugs[0],
        ]))
        for s in sr_slugs:
            if len(s) < 3:
                continue
            try:
                r = urllib.request.urlopen(
                    urllib.request.Request(
                        f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(s)}/postings?limit=25",
                        headers=HEADERS,
                    ),
                    timeout=7,
                )
                d = json.loads(r.read().decode("utf-8"))
                content = d.get("content", [])
                if not content:
                    continue
                sr_name = (content[0].get("company") or {}).get("name") or ""
                if not _names_compatible(brand, sr_name) or is_excluded_company(sr_name):
                    continue
                us_tech = sum(
                    1 for p in content
                    if is_mle_role(p.get("name", ""))
                    and not is_excluded_location(f"{(p.get('location') or {}).get('city', '')}, {(p.get('location') or {}).get('country', '')}")
                )
                if us_tech > 0:
                    return {
                        **item,
                        "display_name": sr_name or brand,
                        "ats": "SmartRecruiters",
                        "career_url": f"https://jobs.smartrecruiters.com/{s}",
                        "live_jobs": int(d.get("totalFound", len(content))),
                        "tech_jobs": us_tech,
                    }
            except Exception:
                pass

    return None


import threading
_WD_SHARD_LOCKS: dict[str, threading.Lock] = defaultdict(threading.Lock)
_WD_SHARD_LAST: dict[str, float] = defaultdict(float)


def probe_workday_polite(item: dict, regs: dict) -> dict | None:
    """Politely probes Workday CXS with per-shard pacing + 429 retry to avoid WAF throttling."""
    import time

    brand = item["brand"]
    slugs = _slug_candidates(brand, allow_first_word=True)
    for s in slugs:
        wd_sites = regs["workday"].get(s, [])
        if not wd_sites:
            continue
        wd_sites_sorted = sorted(
            wd_sites,
            key=lambda x: (
                0 if any(k in x[1].lower() for k in ("external", "career", "search", "jobs", s)) else 1,
                0 if x[0] in ("wd1", "wd5", "wd12", "wd108", "wd501", "wd503") else 1,
                len(x[1]),
            ),
        )[:2]
        for wd, site in wd_sites_sorted:
            cxs = f"https://{s}.{wd}.myworkdayjobs.com/wday/cxs/{s}/{site}/jobs"
            body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "engineer"}).encode()
            for attempt in range(2):
                with _WD_SHARD_LOCKS[wd]:
                    now = time.monotonic()
                    wait = 0.35 - (now - _WD_SHARD_LAST[wd])
                    if wait > 0:
                        time.sleep(wait)
                    _WD_SHARD_LAST[wd] = time.monotonic()
                try:
                    req = urllib.request.Request(cxs, data=body, headers={**HEADERS, "Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=6) as r:
                        d = json.loads(r.read().decode("utf-8"))
                        postings = d.get("jobPostings", [])
                        total = int(d.get("total", len(postings)))
                        if total <= 0:
                            break
                        us_tech = sum(
                            1 for p in postings
                            if is_mle_role(p.get("title", "")) and not is_excluded_location(p.get("locationsText", ""))
                        )
                        if us_tech > 0:
                            return {
                                **item,
                                "display_name": brand,
                                "ats": "Workday",
                                "career_url": f"https://{s}.{wd}.myworkdayjobs.com/{site}",
                                "live_jobs": total,
                                "tech_jobs": us_tech,
                            }
                        break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt == 0:
                        time.sleep(2.5)
                        continue
                    break
                except Exception:
                    break
    return None


def run_discovery(
    csv_paths: list[str],
    min_approvals: int = 15,
    limit: int = 1000,
    apply: bool = False,
    out_json: str = "",
) -> list[dict]:
    dir_data = load_company_directory()
    existing = dir_data.get("companies", {})
    existing_urls, existing_ats_slugs, existing_wd_tenants = build_existing_indexes(existing)

    existing_brand_keys = set(existing.keys())
    for k, v in existing.items():
        nk = normalize_company_key(v.get("name", ""))
        if nk:
            existing_brand_keys.add(nk)
        compact = re.sub(r"[^a-z0-9]", "", (v.get("name") or "").lower())
        if compact:
            existing_brand_keys.add(compact)

    regs = load_aggregator_registries()
    raw_candidates = load_h1b_csvs(csv_paths, min_approvals=min_approvals)

    fast_batch = []
    wd_batch = []
    skipped_existing = 0
    for c in raw_candidates:
        strict_slugs = _slug_candidates(c["brand"], allow_first_word=False)
        wd_slugs = _slug_candidates(c["brand"], allow_first_word=True)
        compact = re.sub(r"[^a-z0-9]", "", c["brand"].lower())
        if (
            c["key"] in existing_brand_keys
            or compact in existing_brand_keys
            or any(s in existing_wd_tenants for s in wd_slugs)
            or any(any((ats, s) in existing_ats_slugs for ats in ("Greenhouse", "Ashby", "Lever", "SmartRecruiters")) for s in strict_slugs)
        ):
            skipped_existing += 1
            continue
        has_fast = (
            any(s in regs["greenhouse"] or s in regs["ashby"] or s in regs["lever"] for s in strict_slugs)
            or c["approvals"] >= 50
        )
        has_wd = any(s in regs["workday"] for s in wd_slugs)
        if has_fast:
            fast_batch.append(c)
        if has_wd:
            wd_batch.append(c)

    if limit > 0:
        fast_batch = fast_batch[:limit]
        wd_batch = wd_batch[:limit]

    print(f"[H-1B Discovery] Clean H-1B employers (>={min_approvals} approvals): {len(raw_candidates)}", flush=True)
    print(f"[H-1B Discovery] Skipped already in companies.json: {skipped_existing}", flush=True)
    print(f"[H-1B Discovery] Probing fast ATS (GH/Ashby/Lever/SR): {len(fast_batch)} | Workday (polite): {len(wd_batch)}...", flush=True)

    found = []
    seen_urls = set(existing_urls)
    seen_wd = set(existing_wd_tenants)
    found_keys = set()

    def _add(res: dict | None):
        if not res or res["key"] in found_keys:
            return
        res["display_name"] = polish_display_name(res.get("display_name") or res["brand"])
        norm_url = normalize_root_for_dedup(res["career_url"])
        wd_t = extract_workday_tenant(norm_url) if res["ats"] == "Workday" else ""
        # Skip if exact URL, tenant, or polished display key already exists
        if (
            norm_url in seen_urls
            or (wd_t and wd_t in seen_wd)
            or normalize_company_key(res["display_name"]) in existing_brand_keys
        ):
            return
        seen_urls.add(norm_url)
        if wd_t:
            seen_wd.add(wd_t)
        found_keys.add(res["key"])
        found.append(res)

    # Phase A: Fast parallel probe for Greenhouse, Ashby, Lever, SmartRecruiters
    with ThreadPoolExecutor(max_workers=12) as ex:
        futures = {ex.submit(probe_fast_ats, item, regs): item for item in fast_batch}
        for fut in as_completed(futures):
            _add(fut.result())
    print(f"  Phase A complete: {len(found)} live portals found so far (GH/Ashby/Lever/SR).", flush=True)

    # Phase B: Polite per-shard rate-limited probe for Workday (skips any already matched in Phase A)
    wd_remaining = [c for c in wd_batch if c["key"] not in found_keys]
    done_wd = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = {ex.submit(probe_workday_polite, item, regs): item for item in wd_remaining}
        for fut in as_completed(futures):
            _add(fut.result())
            done_wd += 1
            if done_wd % 50 == 0 or done_wd == len(wd_remaining):
                print(f"  Phase B Workday progress: {done_wd}/{len(wd_remaining)} probed ({len(found)} total live)...", flush=True)

    found.sort(key=lambda x: (x["approvals"], x["tech_jobs"]), reverse=True)
    print(f"\n[H-1B Discovery Summary] Found {len(found)} verified live H-1B tech portals:")
    print("  By ATS:", dict(Counter(f["ats"] for f in found)))
    for f in found:
        print(
            f"  + {f['display_name']:28s} | H1B={f['approvals']:4d} | {f['ats']:15s} | "
            f"jobs={f['live_jobs']:4d} (US tech={f['tech_jobs']:2d}) -> {f['career_url']}"
        )

    if out_json:
        with open(out_json, "w", encoding="utf-8") as jf:
            json.dump(found, jf, indent=2)
        print(f"\n[Saved] Wrote {len(found)} verified discoveries to {out_json}")

    if not apply:
        print("\n[Dry Run] No changes written to companies.json. Pass --apply to merge.")
        return found

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    added = 0
    for f in found:
        if record_company(
            f["display_name"],
            f["career_url"],
            date_seen=today,
            ats_hint=f["ats"],
            directory_data=dir_data,
        ):
            ckey = normalize_company_key(f["display_name"])
            if ckey in dir_data["companies"]:
                dir_data["companies"][ckey]["total_jobs_seen"] = max(1, f["live_jobs"])
            added += 1
    prune_excluded_companies(dir_data)
    save_company_directory(dir_data)
    print(f"\n[OK] Added {added} verified H-1B tech portals. New companies.json total: {len(dir_data['companies'])}")
    return found


def main():
    parser = argparse.ArgumentParser(description="Discover live ATS portals for verified US H-1B sponsors")
    parser.add_argument("--csv", nargs="+", required=True, help="Path(s) to USCIS h1b_datahubexport-*.csv")
    parser.add_argument("--min-approvals", type=int, default=15, help="Min total H-1B approvals across CSVs (default: 15)")
    parser.add_argument("--limit", type=int, default=1000, help="Max registry-matched employers to live-probe (default: 1000)")
    parser.add_argument("--out", default="", help="Optional JSON path to save discovered results")
    parser.add_argument("--apply", action="store_true", help="Write verified discoveries into companies.json")
    args = parser.parse_args()

    run_discovery(args.csv, min_approvals=args.min_approvals, limit=args.limit, apply=args.apply, out_json=args.out)


if __name__ == "__main__":
    main()
