#!/usr/bin/env python3
"""
import_aggregator_companies.py — Phase 1 Active US Tech Company Harvester.

Streams pre-scraped job chunks from Riley-Dorrington's public CDN
(riley-dorrington.github.io/job-board-data), filters strictly for active
US-based Software/Cloud/DevOps/ML roles across Greenhouse, Ashby, Lever,
and Workday, and promotes only verified net-new tech employers into
companies.json.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

# Ensure UTF-8 console output on Windows
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from company_directory import (
    extract_career_root_url,
    load_company_directory,
    normalize_company_key,
    prune_excluded_companies,
    record_company,
    save_company_directory,
)
from scrape_jobs import (
    EXCLUDED_COMPANIES,
    EXCLUDED_SENIORITY_RE,
    is_excluded_company,
    is_excluded_location,
    is_mle_role,
)

DEFAULT_BASE_URL = "https://riley-dorrington.github.io/job-board-data/data/chunks"
TARGET_ATS = ("Greenhouse", "Ashby", "Lever", "Workday")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

_US_ABBR = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    "MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC"
)
# Case-sensitive check for comma-separated 2-letter codes or leading ST- prefixes to avoid lowercase word collisions
US_STATE_STRICT_RE = re.compile(
    rf"(?:,\s*({_US_ABBR})\b|^\s*US[\s-]+({_US_ABBR})\b|^\s*({_US_ABBR})-[A-Z])"
)
US_FULL_STATE_RE = re.compile(
    r"\b(?:Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|"
    r"Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|"
    r"Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|"
    r"Nebraska|Nevada|New\s+Hampshire|New\s+Jersey|New\s+Mexico|New\s+York|"
    r"North\s+Carolina|North\s+Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode\s+Island|"
    r"South\s+Carolina|South\s+Dakota|Tennessee|Texas|Utah|Vermont|Virginia|"
    r"Washington|West\s+Virginia|Wisconsin|Wyoming|District\s+of\s+Columbia)\b",
    re.IGNORECASE,
)
US_MAJOR_CITY_RE = re.compile(
    r"\b(?:San\s+Francisco|New\s+York|NYC|Manhattan|Brooklyn|Seattle|Bellevue|Redmond|"
    r"Austin|Boston|Chicago|Atlanta|Denver|Boulder|Minneapolis|Los\s+Angeles|"
    r"San\s+Jose|San\s+Diego|Palo\s+Alto|Mountain\s+View|Sunnyvale|Menlo\s+Park|"
    r"Santa\s+Clara|Cupertino|Foster\s+City|Redwood\s+City|San\s+Mateo|Irvine|"
    r"Houston|Dallas|Plano|Fort\s+Worth|Phoenix|Scottsdale|Tempe|Miami|Tampa|Orlando|"
    r"Charlotte|Raleigh|Durham|Pittsburgh|Philadelphia|Salt\s+Lake\s+City|Draper|Lehi|"
    r"Detroit|Ann\s+Arbor|Nashville|Columbus|Indianapolis|Kansas\s+City|St\.?\s+Louis|"
    r"Milwaukee|Madison|Washington\s*,?\s*D\.?C\.?|McLean|Reston|Herndon|Tysons|"
    r"Arlington|Bethesda|Rockville)\b",
    re.IGNORECASE,
)
_URL_US_STATE_RE = re.compile(
    r"-(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    r"MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)(?:/|-|$)",
    re.IGNORECASE,
)
NON_US_URL_RE = re.compile(
    r"\b(canada|toronto|vancouver|montreal|ottawa|london|uk|romania|bucharest|"
    r"india|noida|bangalore|bengaluru|hyderabad|pune|mumbai|delhi|gurgaon|gurugram|blr|"
    r"singapore|poland|warsaw|krakow|gdansk|serbia|belgrade|germany|berlin|munich|frankfurt|"
    r"australia|sydney|melbourne|dublin|ireland|amsterdam|netherlands|paris|france|tokyo|"
    r"japan|mexico|guadalajara|monterrey|zurich|switzerland|madrid|barcelona|campinas|cebu|"
    r"spain|sweden|stockholm|taipei|taiwan|seoul|lisbon|prague|tel-aviv|dubai|abu-dhabi|uae|tbilisi)\b",
    re.IGNORECASE,
)

_SPACELESS_EXCLUDED = {
    re.sub(r"[^a-z0-9]", "", c.lower())
    for c in EXCLUDED_COMPANIES
    if re.sub(r"[^a-z0-9]", "", c.lower())
}


def is_excluded_slug_or_name(name: str) -> bool:
    """Checks both normal and spaceless forms against EXCLUDED_COMPANIES."""
    if not name:
        return True
    if is_excluded_company(name):
        return True
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    return compact in _SPACELESS_EXCLUDED or any(
        ex in compact for ex in _SPACELESS_EXCLUDED if len(ex) >= 8
    )


def _text_matches_us(text: str) -> bool:
    """Checks positive US location tokens on a human-readable string."""
    lower = text.lower().strip()
    if any(tok in lower for tok in ("united states", "u.s.", "us remote")):
        return True
    if re.search(r"\b(?:us|usa)\b", lower):
        return True
    if US_STATE_STRICT_RE.search(text) or US_FULL_STATE_RE.search(text) or US_MAJOR_CITY_RE.search(text):
        return True
    return False


def looks_us_location(location: str, url: str) -> bool:
    """Returns True when a posting is clearly US or US-Remote."""
    if not location:
        return False
    url_norm = (url or "").replace("---", " ").replace("-", " ").replace("_", " ")
    if is_excluded_location(location) or NON_US_URL_RE.search(url or "") or is_excluded_location(url_norm):
        return False

    loc_lower = location.lower().strip()
    if _text_matches_us(location):
        return True
    if loc_lower in ("remote", "remote - anywhere", "anywhere"):
        return True

    # Workday multi-location summary ("2 Locations", "48 Locations") or "Not specified": inspect URL path
    if re.match(r"^\d+\s+locations?$", loc_lower) or loc_lower == "not specified":
        m = re.search(r"/job/([^/]+)", url or "", re.IGNORECASE)
        if m:
            slug_seg = m.group(1)
            slug_text = slug_seg.replace("---", ", ").replace("-", " ").replace("_", " ")
            if _text_matches_us(slug_text) or _URL_US_STATE_RE.search(slug_seg):
                return True
    return False


def canonicalize_root_url(url: str, ats: str, slug_hint: str) -> str:
    """
    Produces a scrape_direct_ats-compatible ATS root URL.
    Falls back to the canonical ATS domain when a company uses an embedded custom domain.
    """
    root_url, _ = extract_career_root_url(url, fallback_ats=ats)
    slug = (slug_hint or "").strip()

    if ats == "Greenhouse":
        if "greenhouse.io" in root_url.lower():
            extracted_slug = root_url.rstrip("/").split("/")[-1]
            return f"https://job-boards.greenhouse.io/{extracted_slug}"
        if slug:
            return f"https://job-boards.greenhouse.io/{slug}"
    elif ats == "Ashby":
        if "ashbyhq.com" in root_url.lower():
            return root_url.rstrip("/")
        if slug:
            return f"https://jobs.ashbyhq.com/{slug}"
    elif ats == "Lever":
        if "lever.co" in root_url.lower():
            return root_url.rstrip("/")
        if slug:
            return f"https://jobs.lever.co/{slug}"
    elif ats == "Workday":
        if "myworkdayjobs.com" in root_url.lower():
            return root_url.rstrip("/")
    return root_url.rstrip("/")


def normalize_root_for_dedup(root_url: str) -> str:
    """Normalizes career root URLs across greenhouse subdomains for deduplication."""
    u = (root_url or "").strip().rstrip("/").lower()
    return u.replace("https://boards.greenhouse.io/", "https://job-boards.greenhouse.io/")


def extract_workday_tenant(url: str) -> str:
    """Extracts Workday tenant subdomain from a myworkdayjobs.com URL."""
    m = re.match(r"https?://([^.]+)\.wd\d+\.myworkdayjobs\.com", url or "", re.IGNORECASE)
    return m.group(1).lower() if m else ""


def prettify_slug(slug: str) -> str:
    """Formats a raw ATS slug into a clean human-readable company name."""
    s = (slug or "").strip()
    if not s:
        return ""
    words = re.split(r"[-_]+", s)
    formatted = []
    for w in words:
        if not w:
            continue
        if w.lower() in ("ai", "ml", "io", "hq", "us", "usa", "hr", "it"):
            formatted.append(w.upper())
        else:
            formatted.append(w.capitalize())
    return " ".join(formatted)


def fetch_greenhouse_display_name(slug: str) -> tuple[str, str | None, bool]:
    """
    Fetches official board display name from Greenhouse metadata API.
    Returns (slug, display_name_or_None, is_alive).
    """
    url = f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
            name = (data.get("name") or "").strip()
            return slug, name or None, True
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return slug, None, False
        return slug, None, True
    except Exception:
        return slug, None, True


def fetch_aggregator_chunks(base_url: str = DEFAULT_BASE_URL, workers: int = 12) -> list[dict]:
    """Downloads and decompresses all live job chunks from the aggregator CDN."""
    manifest_url = f"{base_url.rstrip('/')}/jobs_manifest.json"
    req = urllib.request.Request(manifest_url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as res:
        manifest = json.loads(res.read().decode("utf-8"))

    chunk_names = manifest.get("chunks", [])
    print(
        f"[Aggregator] Manifest updated {manifest.get('last_updated', 'unknown')} "
        f"({len(chunk_names)} chunks, {manifest.get('totalJobs', '?')} jobs)"
    )

    def _download(chunk_name: str) -> list[dict]:
        chunk_url = f"{base_url.rstrip('/')}/{chunk_name}"
        c_req = urllib.request.Request(chunk_url, headers=HEADERS)
        with urllib.request.urlopen(c_req, timeout=25) as r:
            return json.loads(gzip.decompress(r.read()))

    all_jobs: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for chunk_jobs in ex.map(_download, chunk_names):
            all_jobs.extend(chunk_jobs)
    return all_jobs


def build_existing_indexes(existing_companies: dict) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    """Builds fast deduplication sets from companies.json."""
    existing_urls: set[str] = set()
    existing_ats_slugs: set[tuple[str, str]] = set()
    existing_wd_tenants: set[str] = set()

    for c in existing_companies.values():
        ats = (c.get("ats") or "").strip()
        career_url = (c.get("career_url") or "").strip()
        norm_url = normalize_root_for_dedup(career_url)
        if norm_url:
            existing_urls.add(norm_url)
        if ats in ("Greenhouse", "Ashby", "Lever") and norm_url:
            slug = norm_url.rstrip("/").split("/")[-1]
            if slug:
                existing_ats_slugs.add((ats, slug))
        elif ats == "Workday" and norm_url:
            tenant = extract_workday_tenant(norm_url)
            if tenant:
                existing_wd_tenants.add(tenant)

    return existing_urls, existing_ats_slugs, existing_wd_tenants


def filter_candidate_companies(
    all_jobs: list[dict],
    existing_companies: dict,
    days: int = 14,
    min_jobs: int = 1,
) -> dict[str, dict]:
    """
    Filters aggregator jobs down to net-new, active, US-based tech employers.
    Returns mapping of normalized root_url -> candidate metadata dict.
    """
    existing_urls, existing_ats_slugs, existing_wd_tenants = build_existing_indexes(existing_companies)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    grouped: dict[str, dict] = defaultdict(
        lambda: {"ats": "", "root_url": "", "slug": "", "name": "", "jobs": [], "latest_date": ""}
    )

    for j in all_jobs:
        ats = (j.get("ats") or "").strip()
        if ats not in TARGET_ATS or j.get("is_recruiter"):
            continue

        title = (j.get("title") or "").strip()
        if not title or not is_mle_role(title) or EXCLUDED_SENIORITY_RE.search(title):
            continue

        url = (j.get("url") or "").strip()
        loc = (j.get("location") or "").strip()
        if not url or not looks_us_location(loc, url):
            continue

        comp = (j.get("company") or "").strip()
        if not comp or len(comp) < 2 or comp.isdigit() or is_excluded_slug_or_name(comp):
            continue

        scraped_at = (j.get("scraped_at") or "").strip()
        if scraped_at:
            try:
                dt = datetime.fromisoformat(scraped_at.replace("Z", "+00:00"))
                if dt < cutoff:
                    continue
            except Exception:
                pass

        root_url = canonicalize_root_url(url, ats, comp)
        if not root_url:
            continue

        norm_url = normalize_root_for_dedup(root_url)
        slug = norm_url.rstrip("/").split("/")[-1] if ats != "Workday" else comp.lower()
        wd_tenant = extract_workday_tenant(norm_url) if ats == "Workday" else ""
        ckey = normalize_company_key(comp)

        if (
            norm_url in existing_urls
            or (ats in ("Greenhouse", "Ashby", "Lever") and (ats, slug) in existing_ats_slugs)
            or (ats == "Workday" and wd_tenant and wd_tenant in existing_wd_tenants)
            or ckey in existing_companies
        ):
            continue

        entry = grouped[norm_url]
        entry["ats"] = ats
        entry["root_url"] = root_url
        entry["slug"] = slug
        entry["name"] = comp
        entry["jobs"].append(title)
        date_str = scraped_at[:10] if len(scraped_at) >= 10 else ""
        if date_str > entry["latest_date"]:
            entry["latest_date"] = date_str

    return {
        norm_url: info
        for norm_url, info in grouped.items()
        if len(info["jobs"]) >= min_jobs
    }


def enrich_and_validate_candidates(
    candidates: dict[str, dict],
    existing_companies: dict,
    resolve_gh_names: bool = True,
) -> list[dict]:
    """
    Resolves clean display names (and verifies live status for Greenhouse boards),
    then runs a final exclusion & deduplication pass.
    """
    gh_slugs = sorted({info["slug"] for info in candidates.values() if info["ats"] == "Greenhouse"})
    gh_meta: dict[str, tuple[str | None, bool]] = {}

    if resolve_gh_names and gh_slugs:
        print(f"[Enrich] Resolving official board names & liveness for {len(gh_slugs)} Greenhouse boards...")
        with ThreadPoolExecutor(max_workers=15) as ex:
            futures = {ex.submit(fetch_greenhouse_display_name, s): s for s in gh_slugs}
            for fut in as_completed(futures):
                slug, display_name, alive = fut.result()
                gh_meta[slug] = (display_name, alive)

    verified: list[dict] = []
    seen_keys: set[str] = set(existing_companies.keys())
    seen_wd_tenants: set[str] = {
        extract_workday_tenant(c.get("career_url", ""))
        for c in existing_companies.values()
        if (c.get("ats") or "") == "Workday"
    }

    # Prefer boards with the most matching US tech roles when resolving key collisions
    ordered = sorted(candidates.values(), key=lambda x: len(x["jobs"]), reverse=True)
    for info in ordered:
        ats = info["ats"]
        slug = info["slug"]
        display_name = prettify_slug(info["name"])

        if ats == "Greenhouse" and slug in gh_meta:
            gh_name, alive = gh_meta[slug]
            if not alive:
                continue
            if gh_name:
                display_name = gh_name

        if not display_name or is_excluded_slug_or_name(display_name):
            continue

        ckey = normalize_company_key(display_name)
        if not ckey or ckey in seen_keys:
            continue

        if ats == "Workday":
            tenant = extract_workday_tenant(info["root_url"])
            if tenant and tenant in seen_wd_tenants:
                continue
            if tenant:
                seen_wd_tenants.add(tenant)

        seen_keys.add(ckey)
        verified.append({
            "name": display_name,
            "key": ckey,
            "ats": ats,
            "root_url": info["root_url"],
            "job_count": len(info["jobs"]),
            "latest_date": info["latest_date"],
            "sample_titles": info["jobs"][:3],
        })

    return verified


def import_companies(
    days: int = 14,
    min_jobs: int = 1,
    dry_run: bool = False,
    resolve_gh_names: bool = True,
    base_url: str = DEFAULT_BASE_URL,
) -> list[dict]:
    """Runs the end-to-end Phase 1 harvest and updates companies.json unless dry_run=True."""
    dir_data = load_company_directory()
    existing_companies = dir_data.get("companies", {})
    print(f"[Directory] Loaded {len(existing_companies)} existing companies.")

    all_jobs = fetch_aggregator_chunks(base_url=base_url)
    print(f"[Aggregator] Downloaded {len(all_jobs):,} total jobs. Filtering for active US tech...")

    candidates = filter_candidate_companies(
        all_jobs, existing_companies, days=days, min_jobs=min_jobs
    )
    verified = enrich_and_validate_candidates(
        candidates, existing_companies, resolve_gh_names=resolve_gh_names
    )

    by_ats: dict[str, int] = defaultdict(int)
    for v in verified:
        by_ats[v["ats"]] += 1

    print(f"\n[Phase 1 Summary] Verified net-new US tech companies: {len(verified)}")
    for ats in TARGET_ATS:
        print(f"  - {ats:10s}: +{by_ats[ats]}")

    if verified:
        print("\nTop 15 discovered companies:")
        for v in verified[:15]:
            print(f"  + {v['name']} ({v['ats']}, {v['job_count']} US tech roles) -> {v['root_url']}")

    if dry_run:
        print("\n[Dry Run] No changes written to companies.json.")
        return verified

    added = 0
    for v in verified:
        if record_company(
            v["name"],
            v["root_url"],
            date_seen=v["latest_date"] or None,
            ats_hint=v["ats"],
            directory_data=dir_data,
        ):
            added += 1

    prune_excluded_companies(dir_data)
    save_company_directory(dir_data)
    print(f"\n[OK] Added {added} companies. Total in companies.json: {len(dir_data['companies'])}")
    return verified


def main():
    parser = argparse.ArgumentParser(description="Harvest active US tech companies from job-board-aggregator CDN")
    parser.add_argument("--days", type=int, default=14, help="Only include boards scraped within N days (default: 14)")
    parser.add_argument("--min-jobs", type=int, default=1, help="Min matching US tech jobs per company (default: 1)")
    parser.add_argument("--dry-run", action="store_true", help="Preview additions without modifying companies.json")
    parser.add_argument("--no-gh-names", action="store_true", help="Skip Greenhouse metadata API display-name lookup")
    args = parser.parse_args()

    import_companies(
        days=args.days,
        min_jobs=args.min_jobs,
        dry_run=args.dry_run,
        resolve_gh_names=not args.no_gh_names,
    )


if __name__ == "__main__":
    main()
