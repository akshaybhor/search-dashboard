"""
resolve_ats.py — Automated Direct ATS Link Resolver.
Given a job posting (e.g. from LinkedIn or Indeed), checks if the employer uses
Workday, Greenhouse, Ashby, or Lever. Resolves the direct ATS application link
for that specific role, attaches it to all_jobs.json, and registers the company's
root career portal into companies.json.
"""

import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse
from company_directory import (
    load_company_directory,
    record_company,
    save_company_directory,
    normalize_company_key,
)
try:
    from scrape_jobs import is_excluded_company
except ImportError:
    def is_excluded_company(name: str) -> bool:
        return False

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
ALIASES_FILE = os.path.join(SCRIPT_DIR, "company_aliases.json")


def load_company_aliases() -> dict:
    if os.path.exists(ALIASES_FILE):
        try:
            with open(ALIASES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


STAFFING_PATTERNS = re.compile(
    r'\b(staffing|recruiting|recruitment|talent partners|talent solutions|resourcing|'
    r'placement|headhunters|search group|consulting group|workforce solutions|'
    r'infotech|consultants|contracting|staffing solutions)\b',
    re.IGNORECASE
)


def is_staffing_agency(company_name: str, snippet: str = "") -> bool:
    """Detects whether a company is a staffing agency or third-party recruiter."""
    if not company_name:
        return False
    if is_excluded_company(company_name):
        return True
    c_clean = company_name.strip()
    if STAFFING_PATTERNS.search(c_clean):
        tech_exceptions = ["capital one", "cloud", "biotech", "palantir", "google", "microsoft", "meta", "apple"]
        if not any(t in c_clean.lower() for t in tech_exceptions):
            return True
    if snippet and any(p in snippet.lower() for p in ["our client is", "on behalf of our client", "c2c or w2", "contract to hire"]):
        return True
    return False


def record_company_alias(comp_name: str, winning_slug: str):
    """Automatically persists a newly discovered ATS slug alias to company_aliases.json."""
    if not comp_name or not winning_slug:
        return
    norm_key = normalize_company_key(comp_name)
    clean_name = comp_name.lower().strip()
    clean_name = re.sub(r"[\.,'\"\(\)]", "", clean_name)
    aliases = load_company_aliases()
    updated = False
    for k in [norm_key, clean_name]:
        if k and aliases.get(k) != winning_slug:
            aliases[k] = winning_slug
            updated = True
    if updated:
        try:
            with open(ALIASES_FILE, "w", encoding="utf-8") as f:
                json.dump(aliases, f, indent=2)
            print(f"  [+] [Learned Alias] Mapped '{comp_name}' -> '{winning_slug}' in company_aliases.json")
        except Exception:
            pass


def slugify_company(company_name: str) -> list[str]:
    """Generates candidate slugs for a company name."""
    if not company_name:
        return []
    clean = re.sub(r"\s*\([^)]*\)", "", company_name).lower().strip()
    clean = re.sub(r"[\.,'\"\(\)]", "", clean)
    clean = re.sub(r"\b(inc|llc|corp|corporation|ltd|co|technologies|holdings|plc|joint venture|usds|group|company)\b", "", clean).strip()

    slugs = []

    # 0. Check explicit aliases dictionary
    aliases = load_company_aliases()
    norm_key = normalize_company_key(company_name)
    if norm_key in aliases and aliases[norm_key] not in slugs:
        slugs.append(aliases[norm_key])
    if clean in aliases and aliases[clean] not in slugs:
        slugs.append(aliases[clean])

    # 1. pure alphanumeric without spaces
    s1 = re.sub(r"\s+", "", clean)
    if s1 and s1 not in slugs:
        slugs.append(s1)
    # 2. hyphenated
    s2 = re.sub(r"\s+", "-", clean)
    if s2 and s2 not in slugs:
        slugs.append(s2)
    # 3. underscored
    s3 = re.sub(r"\s+", "_", clean)
    if s3 and s3 not in slugs:
        slugs.append(s3)
    # 4. primary brand token (e.g. 'Oscar Health' -> 'oscar', 'Liftoff Mobile' -> 'liftoff')
    GENERIC_PREFIXES = {
        "general", "first", "american", "national", "united", "digital",
        "global", "western", "central", "pacific", "international",
        "standard", "total", "prime", "apex", "summit", "strategic",
        "advanced", "applied", "next", "new", "top", "pro",
    }
    parts = clean.split()
    if len(parts) > 1 and len(parts[0]) >= 3 and parts[0] not in GENERIC_PREFIXES and parts[0] not in slugs:
        slugs.append(parts[0])

    # 5. High-yield business suffixes
    suffixes = ["solutions", "systems", "tech", "careers", "-inc", "ai"]
    for suf in suffixes:
        c1 = f"{s1}{suf}"
        if c1 not in slugs:
            slugs.append(c1)
        if len(parts) > 1 and len(parts[0]) >= 3 and parts[0] not in GENERIC_PREFIXES:
            cp = f"{parts[0]}{suf}"
            if cp not in slugs:
                slugs.append(cp)

    return slugs



def title_similarity(t1: str, t2: str) -> float:
    """Computes simple word-overlap Jaccard score between two titles."""
    w1 = set(re.findall(r"\w+", (t1 or "").lower()))
    w2 = set(re.findall(r"\w+", (t2 or "").lower()))
    if not w1 or not w2:
        return 0.0
    return len(w1 & w2) / len(w1 | w2)


def check_workday_board(career_url: str, job_title: str) -> tuple[str, str]:
    """
    Queries a company's Workday CXS API for a specific job title.
    Returns (direct_job_url, matched_title).
    """
    if not career_url or not job_title:
        return "", ""

    parsed = urllib.parse.urlparse(career_url)
    netloc = parsed.netloc.lower()
    path = parsed.path.strip("/")
    clean_p = re.sub(r"^[a-zA-Z]{2}(?:-[a-zA-Z]{2})?/", "", path)
    m_rec = re.match(r"^recruiting/([^/]+)/([^/]+)", clean_p, re.IGNORECASE)
    if "myworkdaysite.com" in netloc and m_rec:
        tenant, site = m_rec.group(1), m_rec.group(2)
        cxs_url = f"https://{netloc}/wday/cxs/{tenant}/{site}/jobs"
        base_url = f"https://{netloc}/recruiting/{tenant}/{site}"
    else:
        parts = clean_p.split("/")
        site = parts[0] if parts and parts[0] else "careers"
        tenant = netloc.split(".")[0]
        cxs_url = f"https://{netloc}/wday/cxs/{tenant}/{site}/jobs"
        base_url = f"https://{netloc}/{site}"

    # Clean punctuation and generic seniority prefixes to formulate effective search text
    clean_term = re.sub(r"[\(\)\[\],\-–—/]", " ", job_title)
    words = [w for w in clean_term.split() if w.lower() not in ("senior", "sr", "lead", "principal", "staff", "ii", "iii", "iv")]
    search_str = " ".join(words[:5]) if words else job_title

    body = json.dumps({"appliedFacets": {}, "limit": 10, "offset": 0, "searchText": search_str}).encode("utf-8")
    req = urllib.request.Request(
        cxs_url,
        data=body,
        headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
    except Exception:
        return "", ""

    postings = data.get("jobPostings", [])
    best_match = None
    best_score = 0.0

    for p in postings:
        p_title = p.get("title", "")
        score = title_similarity(job_title, p_title)
        if score > best_score:
            best_score = score
            best_match = p

    if best_match and (best_score >= 0.30 or (len(postings) == 1 and best_score >= 0.25)):
        ext_path = best_match.get("externalPath", "")
        return f"{base_url}{ext_path}", best_match.get("title", "")

    return "", ""


_WD_ROBOTS_SKIP = {
    "wday", "robots.txt", "sitemap", "sitemap.xml", "assets", "static",
    "cdn", "api", "login", "logout", "error", "health", "refreshfacet",
    "talentcommunity",
}


def discover_workday_sites_from_robots(netloc: str, timeout: float = 2.5) -> tuple[bool, list[str]]:
    """
    Fetches https://{netloc}/robots.txt in a single lightweight GET to confirm
    whether a Workday tenant lives on this shard and extract its exact site_id(s)
    (e.g., GEICO_External, NVIDIAExternalCareerSite, Global_Careers).
    Returns (shard_alive, discovered_sites).
    """
    if not netloc:
        return False, []
    url = f"https://{netloc}/robots.txt"
    req = urllib.request.Request(url, headers={**HEADERS, "Accept": "text/plain,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            if res.getcode() != 200:
                return False, []
            text = res.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        # 404/422/400 means tenant is not on this Workday shard
        if e.code in (400, 404, 410, 422):
            return False, []
        return True, []
    except Exception:
        return False, []

    if not text or "<html" in text[:300].lower():
        return False, []

    sites = []
    # Match Sitemap: https://tenant.wdX.myworkdayjobs.com/(en-US/)?SiteName/...
    for m in re.finditer(r"Sitemap:\s*https?://[^/\s]+/(?:[a-z]{2}-[A-Z]{2}/)?([^/\s?#]+)", text, re.IGNORECASE):
        cand = m.group(1).strip().strip("/")
        if cand and cand.lower() not in _WD_ROBOTS_SKIP and not re.match(r"^[a-z]{2}-[A-Z]{2}$", cand) and cand not in sites:
            sites.append(cand)
    # Match Allow: /(en-US/)?SiteName
    for m in re.finditer(r"Allow:\s*/(?:[a-z]{2}-[A-Z]{2}/)?([^/\s$*?]+)", text, re.IGNORECASE):
        cand = m.group(1).strip().strip("/")
        if cand and cand.lower() not in _WD_ROBOTS_SKIP and not re.match(r"^[a-z]{2}-[A-Z]{2}$", cand) and cand not in sites:
            sites.append(cand)

    return True, sites


def probe_workday_board(slug: str, job_title: str) -> tuple[str, str, str, str]:
    """
    Ban-safe, self-contained Workday CXS tenant prober.
    Uses /robots.txt to confirm the shard and discover custom site_ids in 1 GET,
    falling back to common site names with HTTP 422 pruning.
    Returns (direct_job_url, matched_title, root_portal_url, winning_slug).
    """
    if not slug:
        return "", "", "", ""

    clean_term = re.sub(r"[\(\)\[\],\-–—/]", " ", job_title)
    words = [w for w in clean_term.split() if w.lower() not in ("senior", "sr", "lead", "principal", "staff", "ii", "iii", "iv", "junior", "jr")]
    search_str = " ".join(words[:4]) if words else job_title

    headers = {
        **HEADERS,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body = json.dumps({"appliedFacets": {}, "limit": 10, "offset": 0, "searchText": search_str}).encode("utf-8")

    candidate_clusters = ["wd1", "wd5", "wd3", "wd12", "wd108"]
    default_site_names = [
        "External",
        "Careers",
        "careers",
        slug,
        "External_Careers",
        f"{slug}_Careers",
        f"{slug}careers",
        "Search",
        "Ext",
        "External_Career_Site",
        f"{slug}ExternalCareerSite",
    ]

    for cluster in candidate_clusters:
        netloc = f"{slug}.{cluster}.myworkdayjobs.com"
        shard_alive, robots_sites = discover_workday_sites_from_robots(netloc)
        if not shard_alive:
            continue

        # Prioritize exact site_ids discovered from /robots.txt before fallback guesses
        site_names = list(robots_sites)
        for s in default_site_names:
            if s not in site_names:
                site_names.append(s)

        cluster_confirmed = bool(robots_sites)
        for site in site_names:
            cxs_url = f"https://{netloc}/wday/cxs/{slug}/{site}/jobs"
            base_url = f"https://{netloc}/{site}"

            req = urllib.request.Request(cxs_url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=3.5) as res:
                    if res.getcode() == 200:
                        data = json.loads(res.read().decode("utf-8"))
                        postings = data.get("jobPostings", [])
                        total = data.get("total", 0)

                        root_url = base_url
                        best_match = None
                        best_score = 0.0
                        for p in postings:
                            p_title = p.get("title", "")
                            score = title_similarity(job_title, p_title)
                            if score > best_score:
                                best_score = score
                                best_match = p

                        if best_match and (best_score >= 0.30 or (len(postings) == 1 and best_score >= 0.25)):
                            ext_path = best_match.get("externalPath", "")
                            return f"{base_url}{ext_path}", best_match.get("title", ""), root_url, slug

                        if total > 0 or postings:
                            return "", "Workday", root_url, slug
            except urllib.error.HTTPError as e:
                if e.code == 422:
                    # Tenant not on this cluster: skip immediately to next cluster
                    break
                elif e.code == 404:
                    # Tenant is confirmed on this cluster, but site name differs
                    cluster_confirmed = True
                    time.sleep(0.15)
                    continue
                elif e.code == 429:
                    # Rate limit guardrail: break out immediately
                    return "", "", "", ""
            except Exception:
                pass

            time.sleep(0.15)

        if cluster_confirmed:
            break

    return "", "", "", ""


def check_greenhouse_board(slug: str) -> list[dict]:
    """Queries Greenhouse public API for a company slug."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=1.5) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data.get("jobs", [])
    except Exception:
        return []


def check_ashby_board(slug: str) -> list[dict]:
    """Queries Ashby public posting API for a company slug."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=1.5) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data.get("jobs", [])
    except Exception:
        return []


def check_lever_board(slug: str) -> list[dict]:
    """Queries Lever public API for a company slug."""
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=1.5) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        return []


def check_rippling_board(slug: str) -> list[dict]:
    """Queries Rippling public job board for a company slug."""
    url = f"https://ats.rippling.com/{slug}/jobs"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=2.0) as res:
            text = res.read().decode("utf-8", errors="ignore")
            props = re.findall(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text)
            if not props:
                return []
            data = json.loads(props[0])
            queries = data.get("props", {}).get("pageProps", {}).get("dehydratedState", {}).get("queries", [])
            for q in queries:
                q_key = q.get("queryKey", [])
                if isinstance(q_key, list) and len(q_key) >= 2 and q_key[0] == "board":
                    items = q.get("state", {}).get("data", {}).get("items", [])
                    if items:
                        formatted = []
                        for it in items:
                            uuid = it.get("uuid") or it.get("id")
                            if uuid:
                                formatted.append({
                                    "title": it.get("name") or it.get("title", ""),
                                    "jobUrl": f"https://ats.rippling.com/{slug}/jobs/{uuid}",
                                })
                        return formatted
    except Exception:
        pass
    return []


def check_smartrecruiters_board(slug: str) -> list[dict]:
    """Queries SmartRecruiters public posting API for a company slug."""
    if not slug:
        return []
    url = f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(slug)}/postings?limit=100"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=3.0) as res:
            data = json.loads(res.read().decode("utf-8"))
            items = data.get("content", [])
            if not isinstance(items, list):
                return []
            formatted = []
            for it in items:
                jid = it.get("id")
                title = (it.get("name") or "").strip()
                if jid and title:
                    formatted.append({
                        "title": title,
                        "jobUrl": f"https://jobs.smartrecruiters.com/{slug}/{jid}",
                    })
            return formatted
    except Exception:
        return []


def check_oracle_hcm_board(career_url: str, job_title: str = "") -> list[dict]:
    """
    Queries an Oracle Cloud HCM portal's public REST API (`recruitingCEJobRequisitions`)
    for active jobs matching `job_title` (or latest 25 if no keyword).
    """
    parsed = urllib.parse.urlparse((career_url or "").strip())
    if "oraclecloud.com" not in parsed.netloc.lower():
        return []
    m_site = re.search(r"/hcmUI/CandidateExperience/[^/]+/sites/([^/?#]+)", parsed.path, re.IGNORECASE)
    if not m_site:
        return []
    host = f"{parsed.scheme or 'https'}://{parsed.netloc}"
    site = m_site.group(1)

    kw_part = ""
    clean_kw = re.sub(r"[^a-zA-Z0-9\s]+", " ", (job_title or "")).strip()
    if clean_kw:
        # Use up to 4 significant words for focused Oracle REST search
        words = [w for w in clean_kw.split() if len(w) > 1][:4]
        if words:
            kw_part = f",keyword=%22{urllib.parse.quote(' '.join(words))}%22"

    url = (
        f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={urllib.parse.quote(site)}{kw_part},limit=25,sortBy=POSTING_DATES_DESC"
    )
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as res:
            data = json.loads(res.read().decode("utf-8", errors="replace"))
        items = data.get("items") or []
        reqs = items[0].get("requisitionList") or [] if items else []
        formatted = []
        for r in reqs:
            rid = str(r.get("Id") or "").strip()
            title = (r.get("Title") or "").strip()
            if rid and title:
                formatted.append({
                    "title": title,
                    "jobUrl": f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                })
        return formatted
    except Exception:
        return []


def parse_ats_url(raw_url: str) -> tuple[str, str, str, str]:
    """
    Parses a resolved external apply URL into (direct_url, ats_platform, root_career_url, winning_slug).
    Supports Greenhouse, Ashby, Lever, Workday, SmartRecruiters, Rippling, and OracleHCM.
    """
    if not raw_url:
        return "", "", "", ""
    u = raw_url.strip()
    parsed = urllib.parse.urlparse(u)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""
    parts = [p for p in path.strip("/").split("/") if p]

    # 1. Greenhouse
    if "greenhouse.io" in host:
        if parts and parts[0].lower() not in ("embed", "jobs"):
            slug = parts[0]
            root = f"https://job-boards.greenhouse.io/{slug}"
            return u, "Greenhouse", root, slug
        qs = urllib.parse.parse_qs(parsed.query)
        if "for" in qs and qs["for"]:
            slug = qs["for"][0]
            root = f"https://job-boards.greenhouse.io/{slug}"
            return u, "Greenhouse", root, slug

    # 2. Ashby
    if "jobs.ashbyhq.com" in host and parts:
        slug = parts[0]
        root = f"https://jobs.ashbyhq.com/{slug}"
        return u, "Ashby", root, slug

    # 3. Lever
    if "jobs.lever.co" in host and parts:
        slug = parts[0]
        root = f"https://jobs.lever.co/{slug}"
        return u, "Lever", root, slug

    # 4. Workday (myworkdayjobs.com, myworkdaysite.com/recruiting/<tenant>/<site>, .myworkday.com)
    if "myworkdayjobs.com" in host or "myworkdaysite.com" in host or ".myworkday.com" in host:
        clean_parts = [p for p in parts if not re.match(r"^[a-z]{2}-[A-Z]{2}$", p)]
        if "myworkdaysite.com" in host and len(clean_parts) >= 3 and clean_parts[0].lower() == "recruiting":
            tenant, site = clean_parts[1], clean_parts[2]
            root = f"https://{host}/recruiting/{tenant}/{site}"
            return u, "Workday", root, tenant.lower()
        tenant = host.split(".")[0]
        site = clean_parts[0] if clean_parts and clean_parts[0].lower() not in ("job", "details") else "External"
        root = f"https://{host}/{site}"
        return u, "Workday", root, tenant

    # 5. SmartRecruiters
    if "smartrecruiters.com" in host and parts:
        slug = parts[0]
        if slug.lower() not in ("postings", "jobs", "careers"):
            root = f"https://careers.smartrecruiters.com/{slug}"
            return u, "SmartRecruiters", root, slug

    # 6. Rippling
    if "ats.rippling.com" in host and parts:
        slug = parts[0]
        root = f"https://ats.rippling.com/{slug}/jobs"
        return u, "Rippling", root, slug

    # 7. Oracle Cloud HCM (*.fa.*.oraclecloud.com/hcmUI/CandidateExperience/...)
    if "oraclecloud.com" in host and "/hcmui/candidateexperience/" in u.lower():
        m_site = re.search(r"/hcmUI/CandidateExperience/[^/]+/sites/([^/?#]+)", parsed.path, re.IGNORECASE)
        site = m_site.group(1) if m_site else "CX"
        root = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/jobs"
        return u, "OracleHCM", root, ""

    return "", "", "", ""


ORACLE_HCM_URL_RE = re.compile(
    r"https?://[a-zA-Z0-9._-]*oraclecloud\.com/hcmUI/CandidateExperience/[^/\"'\s<>\\]+/sites/[a-zA-Z0-9._-]+(?:/job/\d+|/jobs)?",
    re.IGNORECASE,
)


def probe_branded_url_for_ats(raw_url: str, timeout: float = 3.5) -> tuple[str, str, str, str]:
    """
    Resolves a branded/corporate career URL (`careers.company.com`, etc.) to a canonical
    supported ATS tuple `(direct_url, ats_platform, root_career_url, winning_slug)`.
    Uses HTTP GET (following redirects) and scans HTML for `<meta refresh>` redirects or
    embedded Oracle Cloud HCM CandidateExperience links.
    """
    if not raw_url or not raw_url.startswith("http"):
        return "", "", "", ""

    parsed_res = parse_ats_url(raw_url)
    if parsed_res[0]:
        return parsed_res

    req = urllib.request.Request(
        raw_url,
        headers={
            "User-Agent": HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_u = resp.geturl() or raw_url
            parsed_final = parse_ats_url(final_u)
            if parsed_final[0]:
                return parsed_final
            raw_html = resp.read(65536).decode("utf-8", errors="ignore")
    except Exception as e:
        final_err_u = getattr(e, "geturl", lambda: "")() or ""
        if final_err_u:
            return parse_ats_url(final_err_u)
        return "", "", "", ""

    html_norm = raw_html.replace("\\/", "/")
    meta_m = re.search(
        r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url=([^"\'>\s]+)',
        html_norm,
        re.IGNORECASE,
    )
    if meta_m:
        meta_u = urllib.parse.urljoin(final_u, meta_m.group(1).strip())
        parsed_meta = parse_ats_url(meta_u)
        if parsed_meta[0]:
            return parsed_meta

    for oh_m in ORACLE_HCM_URL_RE.finditer(html_norm):
        parsed_oh = parse_ats_url(oh_m.group(0))
        if parsed_oh[0]:
            return parsed_oh

    return "", "", "", ""


def discover_oracle_board_from_domains(
    company_name: str, slugs: list[str] | None = None, timeout: float = 3.0
) -> tuple[str, str, int]:
    """
    Probes `https://careers.<slug>.com` and `https://jobs.<slug>.com` for corporate
    redirects or embedded links to Oracle Cloud HCM (or another supported ATS).
    Verifies discovered OracleHCM portals via `check_oracle_hcm_board`.
    Returns `(ats_platform, root_career_url, active_jobs_count)`.
    """
    bases: list[str] = []
    candidates = [normalize_company_key(company_name)] + list(slugs or [])
    for raw in candidates:
        s = re.sub(r"[^a-z0-9]", "", (raw or "").lower())
        if 3 <= len(s) <= 24 and s not in bases:
            bases.append(s)
        if len(bases) >= 2:
            break

    for s in bases:
        for test_url in (f"https://careers.{s}.com", f"https://jobs.{s}.com"):
            _, ats_plat, root_u, _ = probe_branded_url_for_ats(test_url, timeout=timeout)
            if not (ats_plat and root_u):
                continue
            if ats_plat == "OracleHCM":
                oh_jobs = check_oracle_hcm_board(root_u)
                if oh_jobs:
                    return "OracleHCM", root_u, len(oh_jobs)
            else:
                return ats_plat, root_u, 1

    return "", "", 0


def unwrap_linkedin_apply_url(linkedin_url: str, timeout: float = 4.0) -> tuple[str, str, str, str]:
    """
    Fetches LinkedIn's public guest job posting endpoint for a LinkedIn job URL,
    extracts the embedded external applyUrl (code#applyUrl), unwraps LinkedIn's
    redirect wrapper, and returns (direct_url, ats_platform, root_career_url, winning_slug).
    Returns ("", "", "", "") for Easy Apply jobs or non-supported external URLs.
    """
    if not linkedin_url or "linkedin.com" not in linkedin_url.lower():
        return "", "", "", ""

    m = re.search(r"(?:/view/(?:[^/?#]*-)?|currentJobId=)(\d{8,})", linkedin_url)
    if not m:
        return "", "", "", ""
    job_id = m.group(1)

    guest_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    req = urllib.request.Request(
        guest_url,
        headers={
            "User-Agent": HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            html = res.read().decode("utf-8", errors="ignore")
    except Exception:
        return "", "", "", ""

    # LinkedIn embeds the real external URL inside <code id="applyUrl" style="display: none"><!--"https://..."--></code>
    apply_match = re.search(r'id=["\']applyUrl["\'][^>]*><!--\s*"([^"]+)"\s*-->', html)
    if not apply_match:
        return "", "", "", ""

    raw_apply = apply_match.group(1).strip()
    # Unwrap https://www.linkedin.com/redir/redirect?url=<encoded>&...
    parsed_redir = urllib.parse.urlparse(raw_apply)
    if "linkedin.com" in (parsed_redir.netloc or "").lower():
        qs = urllib.parse.parse_qs(parsed_redir.query)
        if "url" in qs and qs["url"]:
            raw_apply = urllib.parse.unquote(qs["url"][0])
        elif "/externalapply/" in parsed_redir.path.lower():
            # Follow redirect once without downloading full body
            try:
                r2 = urllib.request.Request(raw_apply, headers={"User-Agent": HEADERS["User-Agent"]}, method="HEAD")
                with urllib.request.urlopen(r2, timeout=timeout) as res2:
                    raw_apply = res2.geturl()
            except Exception:
                return "", "", "", ""

    # Strip tracking query params for cleaner canonical URL (keep gh_jid/ashby_jid if present)
    parsed_res = parse_ats_url(raw_apply)
    if parsed_res[0]:
        return parsed_res

    # Follow corporate redirects & embedded OracleHCM links for branded career URLs
    if raw_apply.startswith("http") and "linkedin.com" not in raw_apply.lower():
        return probe_branded_url_for_ats(raw_apply, timeout=min(timeout, 3.5))
    return "", "", "", ""


def resolve_direct_ats(company_name: str, job_title: str, comp_dir: dict = None, job_url: str = "") -> tuple[str, str, str]:
    """
    Attempts to discover direct ATS application link for a company and title.
    Checks:
      0. Direct LinkedIn applyUrl unwrapping (with 1-hop vanity redirect follow)
      1. Known company portal in companies.json (Workday, Greenhouse, Ashby, Lever, SmartRecruiters, Rippling, OracleHCM)
      2. Candidate slug probes across Greenhouse, Ashby, Lever, SmartRecruiters, Rippling
      3. Dynamic Workday tenant auto-prober (/robots.txt + CXS)
    Returns (direct_url, ats_platform, root_career_url).
    """
    if not company_name or is_excluded_company(company_name):
        return "", "", ""
    if is_staffing_agency(company_name):
        return "", "Staffing_Agency", ""

    if comp_dir is None:
        comp_dir = load_company_directory()
    existing_companies = comp_dir.get("companies", {})
    comp_key = normalize_company_key(company_name)

    fallback_board = None  # (ats_name, root_url, winning_slug)

    # 1. First priority: if the employer is already in companies.json, query its known ATS
    if comp_key in existing_companies:
        rec = existing_companies[comp_key]
        ats = rec.get("ats", "")
        career_url = rec.get("career_url", "")

        if ats == "Workday" and career_url:
            direct_url, _ = check_workday_board(career_url, job_title)
            if direct_url:
                return direct_url, "Workday", career_url
            fallback_board = ("Workday", career_url, comp_key)

        elif ats == "Greenhouse" and career_url:
            slug = career_url.rstrip("/").split("/")[-1]
            gh_jobs = check_greenhouse_board(slug)
            if gh_jobs:
                best = max(gh_jobs, key=lambda j: title_similarity(job_title, j.get("title", "")), default=None)
                if best and title_similarity(job_title, best.get("title", "")) >= 0.35:
                    return best.get("absolute_url", ""), "Greenhouse", career_url
            fallback_board = ("Greenhouse", career_url, comp_key)

        elif ats == "Ashby" and career_url:
            slug = career_url.rstrip("/").split("/")[-1]
            ashby_jobs = check_ashby_board(slug)
            if ashby_jobs:
                best = max(ashby_jobs, key=lambda j: title_similarity(job_title, j.get("title", "")), default=None)
                if best and title_similarity(job_title, best.get("title", "")) >= 0.35:
                    return best.get("jobUrl", ""), "Ashby", career_url
            fallback_board = ("Ashby", career_url, comp_key)

        elif ats == "Lever" and career_url:
            slug = career_url.rstrip("/").split("/")[-1]
            lever_jobs = check_lever_board(slug)
            if lever_jobs:
                best = max(lever_jobs, key=lambda j: title_similarity(job_title, j.get("text", "")), default=None)
                if best and title_similarity(job_title, best.get("text", "")) >= 0.35:
                    return best.get("hostedUrl", ""), "Lever", career_url
            fallback_board = ("Lever", career_url, comp_key)

        elif ats == "SmartRecruiters" and career_url:
            slug = career_url.rstrip("/").split("/")[-1]
            sr_jobs = check_smartrecruiters_board(slug)
            if sr_jobs:
                best = max(sr_jobs, key=lambda j: title_similarity(job_title, j.get("title", "")), default=None)
                if best and title_similarity(job_title, best.get("title", "")) >= 0.35:
                    return best.get("jobUrl", ""), "SmartRecruiters", career_url
            fallback_board = ("SmartRecruiters", career_url, comp_key)

        elif ats == "Rippling" and career_url:
            parts = [p for p in career_url.strip("/").split("/") if p and p != "jobs"]
            slug = parts[-1] if parts else ""
            rip_jobs = check_rippling_board(slug)
            if rip_jobs:
                best = max(rip_jobs, key=lambda j: title_similarity(job_title, j.get("title", "")), default=None)
                if best and title_similarity(job_title, best.get("title", "")) >= 0.35:
                    return best.get("jobUrl", ""), "Rippling", career_url
            fallback_board = ("Rippling", career_url, comp_key)

        elif ats == "OracleHCM" and career_url:
            oh_jobs = check_oracle_hcm_board(career_url, job_title)
            if oh_jobs:
                best = max(oh_jobs, key=lambda j: title_similarity(job_title, j.get("title", "")), default=None)
                if best and title_similarity(job_title, best.get("title", "")) >= 0.35:
                    return best.get("jobUrl", ""), "OracleHCM", career_url
            fallback_board = ("OracleHCM", career_url, comp_key)

    def _maybe_record(root_u: str, ats_name: str, winning_slug: str = ""):
        if root_u and ats_name:
            record_company(company_name, root_u, ats_hint=ats_name, directory_data=comp_dir, force_override=True)
            save_company_directory(comp_dir)
            existing_companies[comp_key] = {"name": company_name, "career_url": root_u, "ats": ats_name}
        if winning_slug:
            record_company_alias(company_name, winning_slug)

    # 1.5. Direct LinkedIn applyUrl unwrapping (zero slug guessing when job_url is LinkedIn)
    if job_url and "linkedin.com" in job_url.lower():
        li_direct, li_ats, li_root, li_slug = unwrap_linkedin_apply_url(job_url)
        if li_direct and li_ats:
            _maybe_record(li_root, li_ats, li_slug)
            return li_direct, li_ats, li_root

    # 2. Second priority: candidate slug probe across Greenhouse, Ashby, Lever, SmartRecruiters, Rippling
    slugs = slugify_company(company_name)
    if not slugs:
        if fallback_board:
            return "", fallback_board[0], fallback_board[1]
        return "", "", ""

    for slug in slugs:
        # Try Greenhouse
        gh_jobs = check_greenhouse_board(slug)
        if gh_jobs:
            root = f"https://job-boards.greenhouse.io/{slug}"
            best_match = None
            best_score = 0.0
            for j in gh_jobs:
                score = title_similarity(job_title, j.get("title", ""))
                if score > best_score:
                    best_score = score
                    best_match = j
            if best_match and best_score >= 0.35:
                _maybe_record(root, "Greenhouse", slug)
                return (
                    best_match.get("absolute_url", ""),
                    "Greenhouse",
                    root,
                )
            if not fallback_board:
                fallback_board = ("Greenhouse", root, slug)

        # Try Ashby
        ashby_jobs = check_ashby_board(slug)
        if ashby_jobs:
            root = f"https://jobs.ashbyhq.com/{slug}"
            best_match = None
            best_score = 0.0
            for j in ashby_jobs:
                score = title_similarity(job_title, j.get("title", ""))
                if score > best_score:
                    best_score = score
                    best_match = j
            if best_match and best_score >= 0.35:
                _maybe_record(root, "Ashby", slug)
                return (
                    best_match.get("jobUrl", ""),
                    "Ashby",
                    root,
                )
            if not fallback_board:
                fallback_board = ("Ashby", root, slug)

        # Try Lever
        lever_jobs = check_lever_board(slug)
        if lever_jobs:
            root = f"https://jobs.lever.co/{slug}"
            best_match = None
            best_score = 0.0
            for j in lever_jobs:
                score = title_similarity(job_title, j.get("text", ""))
                if score > best_score:
                    best_score = score
                    best_match = j
            if best_match and best_score >= 0.35:
                _maybe_record(root, "Lever", slug)
                return (
                    best_match.get("hostedUrl", ""),
                    "Lever",
                    root,
                )
            if not fallback_board:
                fallback_board = ("Lever", root, slug)

        # Try SmartRecruiters
        sr_jobs = check_smartrecruiters_board(slug)
        if sr_jobs:
            root = f"https://careers.smartrecruiters.com/{slug}"
            best_match = None
            best_score = 0.0
            for j in sr_jobs:
                score = title_similarity(job_title, j.get("title", ""))
                if score > best_score:
                    best_score = score
                    best_match = j
            if best_match and best_score >= 0.35:
                _maybe_record(root, "SmartRecruiters", slug)
                return (
                    best_match.get("jobUrl", ""),
                    "SmartRecruiters",
                    root,
                )
            if not fallback_board:
                fallback_board = ("SmartRecruiters", root, slug)

        # Try Rippling
        rip_jobs = check_rippling_board(slug)
        if rip_jobs:
            root = f"https://ats.rippling.com/{slug}/jobs"
            best_match = None
            best_score = 0.0
            for j in rip_jobs:
                score = title_similarity(job_title, j.get("title", ""))
                if score > best_score:
                    best_score = score
                    best_match = j
            if best_match and best_score >= 0.35:
                _maybe_record(root, "Rippling", slug)
                return (
                    best_match.get("jobUrl", ""),
                    "Rippling",
                    root,
                )
            if not fallback_board:
                fallback_board = ("Rippling", root, slug)

    # 3. Third priority: Dynamic Workday Tenant Auto-Prober for top candidate slugs
    for slug in slugs[:2]:
        wd_direct, wd_title, wd_root, winning_slug = probe_workday_board(slug, job_title)
        if wd_root:
            if wd_direct:
                _maybe_record(wd_root, "Workday", winning_slug)
                return wd_direct, "Workday", wd_root
            if not fallback_board:
                fallback_board = ("Workday", wd_root, winning_slug)

    # If no direct match was found, record and return fallback board if one was discovered
    if fallback_board:
        ats_name, root_u, winning_slug = fallback_board
        _maybe_record(root_u, ats_name, winning_slug)
        return "", ats_name, root_u

    return "", "", ""


def enrich_jobs(all_jobs_path: str = None, max_known: int = 150, max_unknown: int = 25) -> int:
    """
    Enriches all_jobs.json with direct ATS application URLs (Workday, Greenhouse, Ashby, Lever, SmartRecruiters, Rippling).
    Prioritizes recent jobs from known ATS employers (NVIDIA, Salesforce, Adobe, Capital One, etc.)
    for instant linking, and remembers probed portals so old unmatched jobs never block new scrapes.
    """
    if not all_jobs_path:
        all_jobs_path = os.path.join(SCRIPT_DIR, "all_jobs.json")
    if not os.path.exists(all_jobs_path):
        print(f"File not found: {all_jobs_path}", flush=True)
        return 0

    with open(all_jobs_path, "r", encoding="utf-8") as f:
        all_data = json.load(f)

    jobs = all_data.get("jobs", [])
    comp_dir = load_company_directory()
    from company_directory import prune_excluded_companies
    prune_excluded_companies(comp_dir)
    existing_companies = comp_dir.get("companies", {})

    print(f"[ATS Resolver] Scanning jobs for direct ATS linking (Workday, Greenhouse, Ashby, Lever, SmartRecruiters)...", flush=True)

    # Separate candidates: known companies (fast direct match) vs unknown companies (slug probes)
    known_candidates = []
    unknown_candidates = []
    seen_probes = set()
    jobs_enriched = 0

    for j in jobs:
        c_name = j.get("company", "").strip()
        title = j.get("title", "").strip()
        url = j.get("url", "").strip()
        existing_direct = j.get("direct_url", "").strip()

        if not c_name or c_name.lower() == "unknown" or is_excluded_company(c_name):
            continue

        # Fast-path: if primary url is already a direct ATS URL, populate direct_url & ats without API calls
        if not existing_direct and url:
            u_low = url.lower()
            detected = ""
            if ("myworkdayjobs.com" in u_low or "myworkdaysite.com" in u_low or ".myworkday.com" in u_low) and "/job/" in u_low:
                detected = "Workday"
            elif "greenhouse.io" in u_low or "gh_jid=" in u_low:
                detected = "Greenhouse"
            elif "ashbyhq.com" in u_low or "ashby_jid=" in u_low:
                detected = "Ashby"
            elif "lever.co" in u_low:
                detected = "Lever"
            elif "smartrecruiters.com" in u_low:
                detected = "SmartRecruiters"
            elif "ats.rippling.com" in u_low:
                detected = "Rippling"
            elif "oraclecloud.com" in u_low and "/hcmui/candidateexperience/" in u_low:
                detected = "OracleHCM"
            if detected:
                j["direct_url"] = url
                j["ats"] = detected
                jobs_enriched += 1
                continue

        if existing_direct:
            continue

        comp_key = normalize_company_key(c_name)
        if comp_key in existing_companies:
            comp_entry = existing_companies[comp_key]
            ats_plat = comp_entry.get("ats", "")
            portal_url = comp_entry.get("career_url", "")
            if ats_plat in ("Workday", "Greenhouse", "Lever", "Ashby", "SmartRecruiters", "Rippling", "OracleHCM") and portal_url:
                # Skip if already probed against this exact portal URL
                if j.get("ats_probed_portal") == portal_url:
                    continue
                probe_key = (comp_key, title.lower())
                if probe_key in seen_probes:
                    continue
                seen_probes.add(probe_key)
                known_candidates.append(j)
        else:
            if j.get("ats_probed_unknown"):
                continue
            probe_key = (comp_key, title.lower())
            if probe_key in seen_probes:
                continue
            seen_probes.add(probe_key)
            unknown_candidates.append(j)

    # Sort candidates so newest jobs (is_recent=True, then scraped_at/date_posted descending) are always probed first
    def _recency_key(job_item):
        return (
            1 if job_item.get("is_recent") else 0,
            str(job_item.get("scraped_at") or job_item.get("date_posted") or ""),
        )

    known_candidates.sort(key=_recency_key, reverse=True)
    unknown_candidates.sort(key=_recency_key, reverse=True)

    print(f"[ATS Resolver] Found {len(known_candidates)} unprobed roles from known ATS employers, {len(unknown_candidates)} from uncataloged companies.", flush=True)

    companies_resolved = 0
    probed = 0

    # Phase 1: Fast direct linking for known employers
    for j in known_candidates[:max_known]:
        c_name = j.get("company", "").strip()
        title = j.get("title", "").strip()
        existing_direct = j.get("direct_url", "")
        comp_key = normalize_company_key(c_name)
        portal_url = existing_companies.get(comp_key, {}).get("career_url", "")

        direct_url, ats_plat, root_url = resolve_direct_ats(c_name, title, comp_dir=comp_dir, job_url=j.get("url", ""))
        j["ats_probed_portal"] = portal_url
        probed += 1

        if direct_url and direct_url != existing_direct:
            j["direct_url"] = direct_url
            j["ats"] = ats_plat
            jobs_enriched += 1
            print(f"  🔗 [Linked {ats_plat}] {c_name} — {title[:40]} -> {direct_url[:75]}...", flush=True)
        time.sleep(0.1)

    # Immediate flush of Phase 1 matches & probed markers so no progress is ever delayed
    if jobs_enriched > 0 or probed > 0:
        with open(all_jobs_path, "w", encoding="utf-8") as f:
            json.dump(all_data, f, separators=(",", ":"))
        print(f"[OK] Phase 1 saved: {jobs_enriched} direct ATS links ({probed} probed) in all_jobs.json", flush=True)

    # Phase 2: Discovery for uncataloged companies (quick probe of top candidates)
    if unknown_candidates and max_unknown > 0:
        for j in unknown_candidates[:max_unknown]:
            c_name = j.get("company", "").strip()
            title = j.get("title", "").strip()
            comp_key = normalize_company_key(c_name)

            direct_url, ats_plat, root_url = resolve_direct_ats(c_name, title, comp_dir=comp_dir, job_url=j.get("url", ""))
            j["ats_probed_unknown"] = True
            probed += 1

            if direct_url:
                j["direct_url"] = direct_url
                j["ats"] = ats_plat
                jobs_enriched += 1
                print(f"  🔗 [Discovered & Linked {ats_plat}] {c_name} -> {direct_url[:75]}...", flush=True)

            if root_url and ats_plat and comp_key not in existing_companies:
                record_company(
                    c_name,
                    root_url,
                    date_seen=j.get("date_posted"),
                    ats_hint=ats_plat,
                    directory_data=comp_dir,
                )
                companies_resolved += 1
                print(f"  🏢 [Discovered Portal] {c_name} -> {ats_plat} ({root_url})", flush=True)
            time.sleep(0.15)

    if jobs_enriched > 0 or probed > 0:
        with open(all_jobs_path, "w", encoding="utf-8") as f:
            json.dump(all_data, f, separators=(",", ":"))

    if companies_resolved > 0:
        save_company_directory(comp_dir)
        print(f"[OK] Saved {companies_resolved} newly discovered company portal(s) to companies.json", flush=True)

    print(f"[ATS Resolver] Done. Probed {probed} role(s), linked {jobs_enriched} direct URL(s).", flush=True)
    return jobs_enriched


def test_resolver():
    """Runs a quick live verification test on Workday, Greenhouse, and Ashby."""
    test_cases = [
        ("NVIDIA", "Machine Learning Engineer, GeForce G-Assist"),
        ("Salesforce", "GovCloud Software Engineer"),
        ("Adobe", "Software Development Engineer"),
        ("CrowdStrike", "Sr. Software Engineer - Mac Sensor (Hybrid)"),
    ]
    print("Testing direct ATS resolver across verified Workday portals:")
    for company, title in test_cases:
        direct_url, ats, root = resolve_direct_ats(company, title)
        print(f"  {company:<12} | {title:<40} -> {ats:<10} | {direct_url}")


if __name__ == "__main__":
    if "--enrich" in sys.argv:
        enrich_jobs()
    else:
        test_resolver()
