"""
seed_oracle_hcm_boards.py — Multi-Source Oracle Fusion Cloud HCM Board Seeder & Live Verifier.

Why Oracle Cloud HCM needs a dedicated seeder (unlike Greenhouse/Ashby/Lever/Rippling):
  Oracle Cloud HCM tenants use opaque random pod IDs (`eeho.fa.us2`, `iaziqy.fa.ocs`,
  `fa-extu-saasfaprod1.fa.ocs`, `jpmc.fa.oraclecloud.com`) and custom site codes
  (`CX`, `CX_1`, `CX_45001`, `LateralHiring`, `careers`, `Honeywell`), so slug guessing fails.

Discovery channels combined here:
  1. Public open-source curated job-board lists on GitHub (SimplifyJobs, vanshb03, speedyapply, etc.)
  2. Local workspace JSON archives (all_jobs.json, linkedin_jobs.json, companies.json)
  3. USCIS H-1B Employer CSVs (`Employer Information.csv`, `Employer Information_2025.csv`, >=20 approvals)
     career-domain redirect & embedded-link scan for unmapped employers
  4. Live verification against Oracle's unauthenticated `recruitingCEJobRequisitions` REST API
     (following HTTP redirects, checking active US postings, filtering excluded/non-US/campus-only sites)
"""

from __future__ import annotations

import csv
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from company_directory import load_company_directory, normalize_company_key, record_company, save_company_directory
from scrape_jobs import is_excluded_company

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

ORACLE_URL_RE = re.compile(
    r"(https?://[a-zA-Z0-9._-]*oraclecloud\.com)/hcmUI/CandidateExperience/[^/\"'\s<>]+/sites/([a-zA-Z0-9._-]+)",
    re.IGNORECASE,
)

GITHUB_SEED_SOURCES = [
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2026-Internships/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2025-Internships/dev/README.md",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2026-Internships/dev/README.md",
    "https://raw.githubusercontent.com/vanshb03/New-Grad-2026/dev/README.md",
    "https://raw.githubusercontent.com/vanshb03/Summer2026-Internships/dev/README.md",
    "https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/NEW_GRAD_USA.md",
    "https://raw.githubusercontent.com/speedyapply/2026-AI-College-Jobs/main/NEW_GRAD_USA.md",
]

OPEN_JOBS_SLUGS_URL = "https://raw.githubusercontent.com/elliottdehn/open-jobs/main/slugs.json"

GENERIC_SITE_NAME_RE = re.compile(
    r"^(?:candidate\s+experience(?:\s+site)?|career\s*site(?:\s*[-–].*)?|global\s+careers|"
    r"external\s+career\s+site|careers?|jobs?|new\s+applicants|all\s+community\s+jobs|contingent\s+workers)$",
    re.IGNORECASE,
)

# Skip non-tech public-sector / university / clearance / IT-staffing noise
NOISE_COMPANY_RE = re.compile(
    r"\b(university|college|school district|county of|city of|state of|public schools|"
    r"department of|municipality|sheriff|police|fire department|hospital district|"
    r"county$|district attorney|state bar of|national security|national laboratory|"
    r"navy federal|greenwood village|uthealth|standard ?aero|hexaware|zensar|eclerx|"
    r"arlington county|dallas county|bc pensions|ucsf|tulane|northumbria|maine system|"
    r"peopleready|peoplescout|staff management|centerline drivers|trueblue|staffing agency|"
    r"brookdale senior|truck driving)\b",
    re.IGNORECASE,
)


def load_uscis_h1b_sponsors(min_approvals: int = 10) -> dict[str, int]:
    """Loads H-1B employer approval counts from local USCIS Employer Information CSVs (UTF-16LE / UTF-8)."""
    sponsors: dict[str, int] = {}
    search_dirs = [SCRIPT_DIR, os.path.join(SCRIPT_DIR, "auto_apply")]
    for d in search_dirs:
        for fname in ["Employer Information.csv", "Employer Information_2025.csv"]:
            fpath = os.path.join(d, fname)
            if not os.path.exists(fpath):
                continue
            try:
                raw_head = open(fpath, "rb").read(4)
                enc = "utf-16" if raw_head.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                with open(fpath, "r", encoding=enc, errors="replace") as f:
                    sample = f.read(4096)
                    f.seek(0)
                    delim = "\t" if sample.count("\t") > sample.count(",") else ","
                    reader = csv.DictReader(f, delimiter=delim)
                    for row in reader:
                        emp = (row.get("Employer (Petitioner) Name") or row.get("Employer") or "").strip()
                        if not emp:
                            continue
                        total = 0
                        for k, v in row.items():
                            if k and "approval" in k.lower() and v:
                                try:
                                    total += int(str(v).replace(",", "").strip())
                                except ValueError:
                                    pass
                        if total >= min_approvals:
                            key = normalize_company_key(emp)
                            if key:
                                sponsors[key] = max(sponsors.get(key, 0), total)
            except Exception as e:
                print(f"  [USCIS CSV warn] {fpath}: {e}")
    return sponsors


def harvest_github_and_local_candidates() -> dict[tuple[str, str], set[str]]:
    """Extracts unique (host, site) -> {company_name_hints} from GitHub seed lists and local JSON files."""
    pairs: dict[tuple[str, str], set[str]] = {}

    def _add(url_str: str, comp_hint: str = ""):
        for m in ORACLE_URL_RE.finditer(url_str or ""):
            host = m.group(1).lower().rstrip("/")
            site = m.group(2).rstrip(".,;)")
            if not site or site.lower() in ("jobs", "apply", "requisitions"):
                continue
            key = (host, site)
            pairs.setdefault(key, set())
            if comp_hint and comp_hint.strip():
                pairs[key].add(comp_hint.strip())

    # 1. Local workspace JSON archives
    for fn in ["all_jobs.json", "linkedin_jobs.json", "companies.json"]:
        p = pathlib.Path(SCRIPT_DIR) / fn
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="ignore")
            _add(txt)

    # 2. GitHub curated datasets
    for src in GITHUB_SEED_SOURCES:
        label = "/".join(src.split("/")[-3:])
        try:
            req = urllib.request.Request(src, headers={"User-Agent": HEADERS["User-Agent"]})
            with urllib.request.urlopen(req, timeout=15) as r:
                txt = r.read().decode("utf-8", errors="ignore")
            before = len(pairs)
            if src.endswith(".json"):
                try:
                    arr = json.loads(txt)
                    if isinstance(arr, list):
                        for item in arr:
                            if not isinstance(item, dict):
                                continue
                            u = str(item.get("url") or "")
                            if "oraclecloud.com" in u.lower():
                                _add(u, str(item.get("company_name") or item.get("company") or ""))
                except Exception:
                    pass
            # Also parse Markdown table rows `| Company | Role | Location | [Apply](url) |`
            for line in txt.splitlines():
                if "oraclecloud.com" not in line.lower():
                    continue
                comp_hint = ""
                if line.startswith("|"):
                    cols = [c.strip() for c in line.split("|")]
                    if len(cols) > 2:
                        raw_c = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cols[1])
                        raw_c = re.sub(r"[*_`↳]+", "", raw_c).strip()
                        if raw_c and len(raw_c) < 60:
                            comp_hint = raw_c
                _add(line, comp_hint)
            print(f"  [GitHub Seed] {label}: +{len(pairs) - before} new (host, site) pairs (total {len(pairs)})")
        except Exception as e:
            print(f"  [GitHub Seed skip] {label}: {e}")

    return pairs


def _clean_site_company_name(raw_name: str) -> str:
    """Normalizes verbose Oracle recruitingCESites SiteName strings into clean company names."""
    name = re.sub(r"\s+", " ", (raw_name or "")).strip()
    if not name or GENERIC_SITE_NAME_RE.match(name):
        return ""
    name = re.sub(r"^(?:corporate\s+careers\s*\|\s*|careers\s+at\s+|job\s+listings\s+at\s+|the\s+)", "", name, flags=re.I)
    name = re.sub(
        r"(?:\s*[-–|]\s*(?:careers?|job\s+listings|global|new\s+applicants)|"
        r"\s+(?:external\s+career\s+site|candidate\s+experience\s+(?:external\s+)?site|global\s+career\s+site|"
        r"career\s+sites?|job\s+openings|holdings,\s*llc\s*-\s*careers|candidate\s+site)|"
        r"\s*\((?:us|usa|u\.s\.|uk|india|europe|malaysia|vietnam|global)\))$",
        "",
        name,
        flags=re.I,
    )
    name = re.sub(r"\s+", " ", name).strip(" -–|,")
    if not name or GENERIC_SITE_NAME_RE.match(name):
        return ""
    return name


def harvest_open_jobs_oracle_hosts(already_known_pairs: dict[tuple[str, str], set[str]]) -> dict[tuple[str, str], set[str]]:
    """
    Harvests `oraclecloud` hosts from elliottdehn/open-jobs slugs.json and resolves
    active site codes + company names via `/hcmRestApi/resources/latest/recruitingCESites`.
    """
    found: dict[tuple[str, str], set[str]] = {}
    try:
        req = urllib.request.Request(OPEN_JOBS_SLUGS_URL, headers={"User-Agent": HEADERS["User-Agent"]})
        with urllib.request.urlopen(req, timeout=20) as r:
            slugs_data = json.loads(r.read().decode("utf-8", errors="ignore"))
        raw_hosts = (slugs_data.get("ats") or {}).get("oraclecloud") or []
    except Exception as e:
        print(f"  [open-jobs Oracle skip] {e}")
        return found

    known_hosts = {urllib.parse.urlparse(h).netloc.lower() for h, _ in already_known_pairs.keys()}
    net_new_hosts: list[str] = []
    for h in raw_hosts:
        clean_h = str(h).strip().lower()
        if clean_h.startswith("2f"):
            clean_h = clean_h[2:]
        if "oraclecloud.com" in clean_h and clean_h not in known_hosts:
            net_new_hosts.append(clean_h)

    def _resolve_host(host: str):
        ep = f"https://{host}/hcmRestApi/resources/latest/recruitingCESites?onlyData=true&limit=25"
        try:
            with urllib.request.urlopen(urllib.request.Request(ep, headers=HEADERS), timeout=10) as r:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
        except Exception:
            return []
        items = d.get("items") or []
        active = [it for it in items if it.get("StatusCode") == "ORA_ACTIVE" and it.get("SiteNumber")]
        en = [it for it in active if (it.get("DefaultLang") or it.get("Language") or "").upper() in ("US", "EN")]
        pool = (en or active)[:6]
        out = []
        for it in pool:
            snum = str(it.get("SiteNumber") or "").strip()
            sname = _clean_site_company_name(str(it.get("SiteName") or ""))
            if not snum or not sname:
                continue
            out.append((f"https://{host}", snum, sname))
        return out

    print(f"  [open-jobs Oracle] Found {len(raw_hosts)} total hosts ({len(net_new_hosts)} net-new); resolving active sites...")
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = [ex.submit(_resolve_host, h) for h in net_new_hosts]
        for f in as_completed(futs):
            for base_host, site, comp_name in f.result():
                found.setdefault((base_host, site), set()).add(comp_name)
    print(f"  [open-jobs Oracle] Resolved {len(found)} net-new active (host, site) pairs!")
    return found


def discover_uscis_redirect_boards(
    uscis_sponsors: dict[str, int],
    existing_companies: dict,
    max_probe: int = 250,
    max_workers: int = 30,
) -> dict[tuple[str, str], set[str]]:
    """
    Probes `careers.<slug>.com` / `jobs.<slug>.com` on unmapped USCIS H-1B sponsors
    to discover Oracle Cloud HCM redirects, meta-refresh targets, or embedded links.
    Pass `max_probe=0` to scan all eligible sponsors.
    """
    mapped_ats = {"Greenhouse", "Ashby", "Lever", "Workday", "SmartRecruiters", "Rippling", "OracleHCM"}
    candidates: list[tuple[str, str, int]] = []
    for k, approvals in sorted(uscis_sponsors.items(), key=lambda x: x[1], reverse=True):
        if max_probe > 0 and len(candidates) >= max_probe:
            break
        existing = existing_companies.get(k)
        if existing and existing.get("ats") in mapped_ats:
            continue
        if is_excluded_company(k) or NOISE_COMPANY_RE.search(k.replace("-", " ")):
            continue
        slug = re.sub(r"[^a-z0-9]", "", k)
        if len(slug) < 3 or len(slug) > 24:
            continue
        candidates.append((k.replace("-", " ").title(), slug, approvals))

    found: dict[tuple[str, str], set[str]] = {}
    if not candidates:
        return found

    def _probe_one(item: tuple[str, str, int]):
        name, slug, _ = item
        for test_url in [f"https://careers.{slug}.com", f"https://jobs.{slug}.com"]:
            try:
                req = urllib.request.Request(test_url, headers={"User-Agent": HEADERS["User-Agent"]})
                with urllib.request.urlopen(req, timeout=4.5) as resp:
                    final_url = resp.geturl() or ""
                    body = resp.read(65536).decode("utf-8", errors="ignore")
                blob = (final_url + "\n" + body).replace("\\/", "/")
                if "oraclecloud.com" not in blob.lower():
                    meta_m = re.search(
                        r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url=([^"\'>\s]+)',
                        blob,
                        re.IGNORECASE,
                    )
                    if meta_m and "oraclecloud.com" in meta_m.group(1).lower():
                        blob += "\n" + meta_m.group(1)
                if "oraclecloud.com" in blob.lower():
                    hits = ORACLE_URL_RE.findall(blob)
                    if hits:
                        return [(h.lower().rstrip("/"), s.rstrip(".,;)"), name) for h, s in hits]
            except Exception as e:
                err_url = getattr(e, "geturl", lambda: "")() or ""
                if "oraclecloud.com" in err_url.lower():
                    hits = ORACLE_URL_RE.findall(err_url)
                    if hits:
                        return [(h.lower().rstrip("/"), s.rstrip(".,;)"), name) for h, s in hits]
                continue
        return []

    print(f"  [USCIS Redirect Scan] Probing {len(candidates)} unmapped H-1B employers ({max_workers} threads)...")
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_probe_one, c) for c in candidates]
        for f in as_completed(futs):
            for host, site, name in f.result():
                found.setdefault((host, site), set()).add(name)
    print(f"  [USCIS Redirect Scan] Discovered {len(found)} additional Oracle HCM boards!")
    return found


def verify_oracle_board(host: str, site: str, hints: set[str]) -> dict | None:
    """
    Live-verifies a candidate `(host, site)` against Oracle Cloud HCM's public REST API.
    Follows HTTP redirects (handling vanity hosts like `jpmc.fa.oraclecloud.com`),
    extracts real company name, total active jobs, and US active jobs.
    """
    api_url = (
        f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={urllib.parse.quote(site)},limit=50,sortBy=POSTING_DATES_DESC"
    )
    try:
        req = urllib.request.Request(api_url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_api = resp.geturl() or api_url
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        # If redirected to another oraclecloud host, capture the real host!
        fp = urllib.parse.urlparse(final_api)
        real_host = f"{fp.scheme}://{fp.netloc}" if "oraclecloud.com" in fp.netloc.lower() else host

        items = data.get("items") or []
        if not items:
            return None
        total_jobs = int(items[0].get("TotalJobsCount") or 0)
        reqs = items[0].get("requisitionList") or []
        if total_jobs == 0 and not reqs:
            return None

        us_reqs = [
            r for r in reqs
            if (r.get("PrimaryLocationCountry") or "").upper() == "US"
            or "united states" in (r.get("PrimaryLocation") or "").lower()
        ]
        # Skip purely non-US boards (0 US postings in newest 50)
        if reqs and not us_reqs:
            return None

        # Resolve cleanest company name: prefer hint -> Organization field -> non-CX site name
        clean_hints = sorted((h for h in hints if h and len(h) > 1), key=lambda x: len(x))
        comp_name = clean_hints[0] if clean_hints else ""
        if not comp_name and reqs:
            # Try requisition detail API for Organization name if no hint was supplied
            rid = str(reqs[0].get("Id") or "")
            if rid:
                try:
                    durl = (
                        f"{real_host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                        f"?expand=all&onlyData=true&finder=ById;Id=%22{urllib.parse.quote(rid)}%22,siteNumber={urllib.parse.quote(site)}"
                    )
                    with urllib.request.urlopen(urllib.request.Request(durl, headers=HEADERS), timeout=8) as dr:
                        ddata = json.loads(dr.read().decode("utf-8", errors="replace"))
                    ditems = ddata.get("items") or []
                    if ditems:
                        comp_name = (ditems[0].get("Organization") or ditems[0].get("BusinessUnit") or "").strip()
                except Exception:
                    pass
        if not comp_name and not site.upper().startswith("CX"):
            comp_name = re.sub(r"(Careers|Jobs|Inc|External)$", "", site, flags=re.I).strip("-_ ")
        if not comp_name:
            return None

        if is_excluded_company(comp_name) or NOISE_COMPANY_RE.search(comp_name):
            return None

        canonical_url = f"{real_host}/hcmUI/CandidateExperience/en/sites/{site}/jobs"
        return {
            "name": comp_name,
            "key": normalize_company_key(comp_name),
            "host": real_host,
            "site": site,
            "career_url": canonical_url,
            "total_jobs": total_jobs,
            "us_in_latest_50": len(us_reqs),
        }
    except Exception:
        return None


def run_seeder(
    dry_run: bool = False,
    skip_existing: bool = False,
    max_probe: int = 250,
    min_approvals: int = 10,
    workers: int = 30,
) -> list[dict]:
    print("=== Oracle Cloud HCM Multi-Source Seeder ===")
    comp_dir = load_company_directory()
    existing_companies = comp_dir.get("companies", {})
    before_oracle = sum(1 for c in existing_companies.values() if c.get("ats") == "OracleHCM")

    uscis_sponsors = load_uscis_h1b_sponsors(min_approvals=min_approvals)
    print(f"  [USCIS H-1B DB] Loaded {len(uscis_sponsors)} sponsors (>={min_approvals} approvals)")

    pairs = harvest_github_and_local_candidates()
    base_hosts = {h for h, _ in pairs.keys()}
    oj_pairs = harvest_open_jobs_oracle_hosts(pairs)
    oj_only_hosts = {h for h, _ in oj_pairs.keys()} - base_hosts
    for k, v in oj_pairs.items():
        pairs.setdefault(k, set()).update(v)
    redir_pairs = discover_uscis_redirect_boards(
        uscis_sponsors,
        existing_companies,
        max_probe=max_probe,
        max_workers=workers,
    )
    for k, v in redir_pairs.items():
        pairs.setdefault(k, set()).update(v)

    if skip_existing:
        known_pair_keys = set()
        for c in existing_companies.values():
            if not isinstance(c, dict) or c.get("ats") != "OracleHCM":
                continue
            for m in ORACLE_URL_RE.finditer(c.get("career_url", "")):
                known_pair_keys.add((urllib.parse.urlparse(m.group(1)).netloc.lower(), m.group(2).lower()))
        before_cnt = len(pairs)
        pairs = {
            (h, s): hints
            for (h, s), hints in pairs.items()
            if (urllib.parse.urlparse(h).netloc.lower(), s.lower()) not in known_pair_keys
        }
        print(f"  [Skip Existing] Filtered {before_cnt - len(pairs)} already-seeded boards -> {len(pairs)} net-new candidates")

    print(f"\n>>> Live-verifying {len(pairs)} unique Oracle Cloud HCM (host, site) candidates (20 threads)...")
    verified: list[dict] = []
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = {ex.submit(verify_oracle_board, h, s, hints): (h, s) for (h, s), hints in pairs.items()}
        for f in as_completed(futs):
            res = f.result()
            if res:
                res["h1b_approvals"] = uscis_sponsors.get(res["key"], 0)
                verified.append(res)

    # For bare hosts discovered only via open-jobs, keep 1 flagship US site per host (highest US/total jobs)
    best_oj_by_host: dict[str, dict] = {}
    filtered_verified: list[dict] = []
    for v in verified:
        if v["host"] in oj_only_hosts:
            prev_h = best_oj_by_host.get(v["host"])
            if not prev_h or (v["us_in_latest_50"], v["total_jobs"]) > (prev_h["us_in_latest_50"], prev_h["total_jobs"]):
                best_oj_by_host[v["host"]] = v
        else:
            filtered_verified.append(v)
    filtered_verified.extend(best_oj_by_host.values())

    # Deduplicate by normalized company key AND canonical career_url
    best_by_key: dict[str, dict] = {}
    for v in filtered_verified:
        k = v["key"]
        if not k:
            continue
        prev = best_by_key.get(k)
        if not prev or (v["us_in_latest_50"], v["total_jobs"]) > (prev["us_in_latest_50"], prev["total_jobs"]):
            best_by_key[k] = v

    existing_urls = {
        c.get("career_url", "").rstrip("/").lower(): c_key
        for c_key, c in existing_companies.items()
        if isinstance(c, dict) and c.get("ats") == "OracleHCM" and c.get("career_url")
    }
    best_by_url: dict[str, dict] = {}
    for v in best_by_key.values():
        cu = v["career_url"].rstrip("/").lower()
        if cu in existing_urls and existing_urls[cu] != v["key"]:
            continue
        prev_u = best_by_url.get(cu)
        if not prev_u or (v["h1b_approvals"], -len(v["name"])) > (prev_u["h1b_approvals"], -len(prev_u["name"])):
            best_by_url[cu] = v

    final_boards = sorted(best_by_url.values(), key=lambda x: (x["h1b_approvals"] > 0, x["total_jobs"]), reverse=True)
    h1b_matched = sum(1 for x in final_boards if x["h1b_approvals"] > 0)
    print(f"\n>>> Verified {len(final_boards)} active US Oracle Cloud HCM boards ({h1b_matched} confirmed USCIS H-1B sponsors!)")

    added_new = 0
    for b in final_boards:
        tag = f"H1B:{b['h1b_approvals']}" if b["h1b_approvals"] else "US-Active"
        is_new = b["key"] not in existing_companies or existing_companies[b["key"]].get("ats") != "OracleHCM"
        mark = "+" if is_new else "="
        print(f"  [{mark}] {b['name']:30s} | {tag:10s} | jobs={b['total_jobs']:5d} (US/50={b['us_in_latest_50']:2d}) | {b['career_url']}")
        if not dry_run:
            # Never overwrite an already-working fast direct ATS (Greenhouse/Ashby/Lever/Rippling) with OracleHCM
            cur = existing_companies.get(b["key"])
            if cur and cur.get("ats") in ("Greenhouse", "Ashby", "Lever", "Rippling"):
                continue
            record_company(b["name"], b["career_url"], ats_hint="OracleHCM", directory_data=comp_dir, force_override=True)
            if is_new:
                added_new += 1

    if not dry_run:
        save_company_directory(comp_dir)
        after_oracle = sum(1 for c in comp_dir["companies"].values() if c.get("ats") == "OracleHCM")
        print(f"\n=== Saved companies.json: OracleHCM boards {before_oracle} -> {after_oracle} (+{added_new} new/upgraded, total companies={len(comp_dir['companies'])}) ===")

    return final_boards


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Seed and verify Oracle Cloud HCM boards into companies.json")
    ap.add_argument("--dry-run", action="store_true", help="Discover and verify without writing companies.json")
    ap.add_argument("--skip-existing", action="store_true", help="Skip re-verifying boards already mapped to OracleHCM")
    ap.add_argument("--max-probe", type=int, default=250, help="Max unmapped USCIS employers to probe (0 = full list)")
    ap.add_argument("--min-approvals", type=int, default=10, help="Minimum USCIS H-1B approvals to probe")
    ap.add_argument("--workers", type=int, default=30, help="Parallel threads for USCIS domain probes")
    args = ap.parse_args()
    run_seeder(
        dry_run=args.dry_run,
        skip_existing=args.skip_existing,
        max_probe=args.max_probe,
        min_approvals=args.min_approvals,
        workers=args.workers,
    )
