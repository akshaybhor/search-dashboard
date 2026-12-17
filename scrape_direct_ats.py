"""
scrape_direct_ats.py — Automated Direct ATS Scraper.
Periodically probes Greenhouse, Ashby, and Lever public APIs for target employers
cataloged in companies.json. Extracts 100% direct application URLs, parses timestamps,
filters for engineering roles, and merges them directly into all_jobs.json.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Import domain filters and database merge helper from existing codebase
from scrape_jobs import (
    is_mle_role,
    is_excluded_company,
    is_excluded_location,
    is_dealbreaker_role,
    EXCLUDED_CLEARANCE_RE,
    EXCLUDED_SENIORITY_RE,
    WORKDAY_SEARCH_TERMS,
    _merge_into_all_jobs,
)
from company_directory import (
    load_company_directory,
    save_company_directory,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json",
}


def parse_iso_or_epoch_to_dt(val) -> datetime:
    """Safely converts ISO string or unix epoch ms to a UTC datetime object."""
    if not val:
        return None
    try:
        if isinstance(val, (int, float)):
            # Epoch milliseconds
            return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc)
        s = str(val).strip()
        if s.isdigit():
            return datetime.fromtimestamp(int(s) / 1000.0, tz=timezone.utc)
        # ISO string parsing
        # Normalize trailing Z
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except Exception:
        return None


def is_job_fresh(dt: datetime, max_hours: int = 48) -> bool:
    """Returns True if the datetime is within max_hours of now."""
    if not dt:
        return False
    now = datetime.now(timezone.utc)
    age = (now - dt).total_seconds() / 3600.0
    return 0 <= age <= max_hours


def probe_greenhouse_company(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh matching jobs from a company's Greenhouse board."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read().decode("utf-8"))
    except Exception as e:
        print(f"    [Greenhouse error: {slug}] {e}")
        return []

    jobs = []
    for item in data.get("jobs", []):
        title = item.get("title", "").strip()
        if not title or not is_mle_role(title):
            continue
        if EXCLUDED_SENIORITY_RE.search(title):
            continue

        # Check description for clearance and no-sponsorship dealbreakers
        content = item.get("content", "") or ""
        if EXCLUDED_CLEARANCE_RE.search(content) or is_dealbreaker_role(title, content):
            continue

        # Location filtering: reject non-US / foreign locations
        loc_data = item.get("location") or {}
        location = (loc_data.get("name") or "").strip() or "United States"
        if is_excluded_location(location):
            continue
        offices = [o.get("name") for o in item.get("offices", []) if o.get("name")]
        if offices and all(is_excluded_location(o) for o in offices):
            continue

        # Freshness check
        pub_dt = parse_iso_or_epoch_to_dt(item.get("first_published")) or parse_iso_or_epoch_to_dt(item.get("updated_at"))
        if max_lookback_hours > 0 and not is_job_fresh(pub_dt, max_lookback_hours):
            continue

        date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        workplace = (item.get("workplaceType") or "").lower()
        is_remote = bool("remote" in location.lower() or workplace == "remote")
        apply_url = item.get("absolute_url") or f"https://job-boards.greenhouse.io/{slug}/jobs/{item.get('id')}"

        jobs.append({
            "company": company_name,
            "title": title,
            "location": location,
            "url": apply_url,
            "date_posted": date_posted,
            "ats": "Greenhouse",
            "remote": is_remote,
            "direct_url": apply_url,
            "source": "direct_ats",
        })
    return jobs


_ASHBY_GQL_URL = "https://jobs.ashbyhq.com/api/non-user-graphql"
_ASHBY_BOARD_QUERY = (
    "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { "
    "jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { "
    "jobPostings { id title locationName workplaceType } } }"
)
_ASHBY_DETAIL_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { "
    "jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) { "
    "id title publishedDate locationName workplaceType isListed descriptionHtml } }"
)


def _ashby_graphql_post(op_name: str, query: str, variables: dict) -> dict:
    """Executes an Ashby non-user GraphQL query and returns parsed JSON."""
    payload = json.dumps({
        "operationName": op_name,
        "variables": variables,
        "query": query,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{_ASHBY_GQL_URL}?op={op_name}",
        data=payload,
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read().decode("utf-8"))


def _build_ashby_job_record(
    company_name: str,
    slug: str,
    job_id: str,
    title: str,
    location: str,
    workplace_type: str,
    is_remote_flag: bool,
    pub_dt: datetime,
    apply_url: str = "",
) -> dict:
    """Constructs a normalized Ashby job dictionary."""
    date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    workplace = (workplace_type or "").lower()
    is_remote = bool(is_remote_flag or "remote" in location.lower() or workplace == "remote")
    final_url = apply_url or f"https://jobs.ashbyhq.com/{slug}/{job_id}"
    return {
        "company": company_name,
        "title": title,
        "location": location,
        "url": final_url,
        "date_posted": date_posted,
        "ats": "Ashby",
        "remote": is_remote,
        "direct_url": final_url,
        "source": "direct_ats",
    }


def _probe_ashby_graphql(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Fallback scraper using Ashby's public GraphQL board endpoint when REST returns 403/404."""
    try:
        board_data = _ashby_graphql_post(
            "ApiJobBoardWithTeams",
            _ASHBY_BOARD_QUERY,
            {"organizationHostedJobsPageName": slug},
        )
    except Exception as e:
        print(f"    [Ashby GraphQL error: {slug}] {e}")
        return []

    job_board = (board_data.get("data") or {}).get("jobBoard")
    if not job_board:
        return []

    jobs = []
    for posting in job_board.get("jobPostings", []):
        title = (posting.get("title") or "").strip()
        if not title or not is_mle_role(title) or EXCLUDED_SENIORITY_RE.search(title):
            continue
        if is_dealbreaker_role(title, ""):
            continue
        location = (posting.get("locationName") or "").strip() or "United States"
        if is_excluded_location(location):
            continue

        job_id = posting.get("id")
        if not job_id:
            continue

        # Fetch individual posting metadata only for pre-filtered engineering candidates
        try:
            detail_data = _ashby_graphql_post(
                "ApiJobPosting",
                _ASHBY_DETAIL_QUERY,
                {"organizationHostedJobsPageName": slug, "jobPostingId": job_id},
            )
            detail = (detail_data.get("data") or {}).get("jobPosting") or {}
        except Exception:
            continue

        if not detail.get("isListed", True):
            continue
        desc_plain = re.sub(r"<[^>]+>", " ", detail.get("descriptionHtml") or "")
        if EXCLUDED_CLEARANCE_RE.search(desc_plain) or is_dealbreaker_role(title, desc_plain):
            continue

        pub_str = detail.get("publishedDate")
        pub_dt = parse_iso_or_epoch_to_dt(pub_str)
        if max_lookback_hours > 0:
            if not pub_dt:
                continue
            age_hours = (datetime.now(timezone.utc) - pub_dt).total_seconds() / 3600.0
            # Allow -12h slack for date-only YYYY-MM-DD timestamps across timezones
            if age_hours < -12 or age_hours > max_lookback_hours:
                continue

        jobs.append(_build_ashby_job_record(
            company_name=company_name,
            slug=slug,
            job_id=job_id,
            title=title,
            location=location,
            workplace_type=detail.get("workplaceType") or posting.get("workplaceType") or "",
            is_remote_flag=False,
            pub_dt=pub_dt,
        ))
    return jobs


def probe_ashby_company(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh matching jobs from a company's Ashby board (REST with GraphQL fallback)."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return _probe_ashby_graphql(company_name, slug, max_lookback_hours=max_lookback_hours)
        print(f"    [Ashby error: {slug}] {e}")
        return []
    except Exception as e:
        print(f"    [Ashby error: {slug}] {e}")
        return []

    jobs = []
    for item in data.get("jobs", []):
        if not item.get("isListed", True):
            continue

        title = item.get("title", "").strip()
        if not title or not is_mle_role(title):
            continue
        if EXCLUDED_SENIORITY_RE.search(title):
            continue

        content = item.get("descriptionPlain", "") or ""
        if EXCLUDED_CLEARANCE_RE.search(content) or is_dealbreaker_role(title, content):
            continue

        # Location filtering
        location = (item.get("location") or "").strip() or "United States"
        address_country = (
            (item.get("address") or {})
            .get("postalAddress", {})
            .get("addressCountry", "")
        )
        if is_excluded_location(location) or is_excluded_location(address_country):
            continue

        pub_dt = parse_iso_or_epoch_to_dt(item.get("publishedAt"))
        if max_lookback_hours > 0 and not is_job_fresh(pub_dt, max_lookback_hours):
            continue

        apply_url = item.get("jobUrl") or item.get("applyUrl") or ""
        jobs.append(_build_ashby_job_record(
            company_name=company_name,
            slug=slug,
            job_id=item.get("id", ""),
            title=title,
            location=location,
            workplace_type=item.get("workplaceType") or "",
            is_remote_flag=bool(item.get("isRemote")),
            pub_dt=pub_dt,
            apply_url=apply_url,
        ))
    return jobs


def probe_lever_company(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh matching jobs from a company's Lever board."""
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=18) as res:
            data = json.loads(res.read().decode("utf-8"))
            if not isinstance(data, list):
                return []
    except Exception as e:
        print(f"    [Lever error: {slug}] {e}")
        return []

    jobs = []
    for item in data:
        title = item.get("text", "").strip()
        if not title or not is_mle_role(title):
            continue
        if EXCLUDED_SENIORITY_RE.search(title):
            continue

        content = item.get("descriptionPlain", "") or ""
        if EXCLUDED_CLEARANCE_RE.search(content) or is_dealbreaker_role(title, content):
            continue

        # Location filtering
        categories = item.get("categories") or {}
        location = (categories.get("location") or "").strip() or "United States"
        if is_excluded_location(location):
            continue

        pub_dt = parse_iso_or_epoch_to_dt(item.get("createdAt"))
        if max_lookback_hours > 0 and not is_job_fresh(pub_dt, max_lookback_hours):
            continue

        date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        workplace = (item.get("workplaceType") or "").lower()
        is_remote = bool("remote" in location.lower() or workplace == "remote")
        apply_url = item.get("hostedUrl") or item.get("applyUrl") or f"https://jobs.lever.co/{slug}/{item.get('id')}"

        jobs.append({
            "company": company_name,
            "title": title,
            "location": location,
            "url": apply_url,
            "date_posted": date_posted,
            "ats": "Lever",
            "remote": is_remote,
            "direct_url": apply_url,
            "source": "direct_ats",
        })
    return jobs


def is_workday_fresh(posted_on: str, max_lookback_hours: int = 48) -> bool:
    """Checks whether a Workday 'postedOn' string falls within the lookback window."""
    if not posted_on:
        return True
    s = str(posted_on).lower().strip()
    if "today" in s or "just posted" in s:
        return True
    if "yesterday" in s:
        return max_lookback_hours >= 24
    m = re.search(r"(\d+)\s+day", s)
    if m:
        days = int(m.group(1))
        return (days * 24) <= max_lookback_hours
    if "hour" in s or "minute" in s:
        return True
    if "30+" in s or "month" in s or "week" in s:
        return False
    try:
        dt = parse_iso_or_epoch_to_dt(posted_on)
        if dt:
            return is_job_fresh(dt, max_lookback_hours)
    except Exception:
        pass
    return False


def probe_workday_company(company_name: str, career_url: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh matching engineering roles from a company's Workday CXS API."""
    if not career_url:
        return []

    parsed = urllib.parse.urlparse(career_url)
    netloc = parsed.netloc.lower()
    path = parsed.path.strip("/")

    if "/wday/cxs/" in career_url:
        m = re.search(r"/wday/cxs/([^/]+)/([^/]+)/jobs", career_url)
        if not m:
            return []
        cxs_url = career_url
        base_url = f"https://{netloc}/{m.group(2)}"
    else:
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

    terms = WORKDAY_SEARCH_TERMS
    seen: dict[str, dict] = {}

    for term in terms:
        time.sleep(0.3)
        body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}).encode("utf-8")
        req = urllib.request.Request(
            cxs_url,
            data=body,
            headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                data = json.loads(res.read().decode("utf-8"))
        except Exception:
            continue

        postings = data.get("jobPostings", [])
        for posting in postings:
            ext_path = posting.get("externalPath", "")
            if not ext_path or ext_path in seen:
                continue
            title = posting.get("title", "")
            if not is_mle_role(title) or EXCLUDED_SENIORITY_RE.search(title) or EXCLUDED_CLEARANCE_RE.search(title) or is_dealbreaker_role(title, ""):
                continue

            posted_on = posting.get("postedOn", "")
            if not is_workday_fresh(posted_on, max_lookback_hours):
                continue

            loc = posting.get("locationsText", "") or "United States"
            if re.match(r"^\d+\s+Locations?$", loc, re.I):
                m_path = re.search(r'/job/([^/]+)/', ext_path)
                if m_path:
                    loc = m_path.group(1).replace("---", ", ").replace("-", " ")
            if is_excluded_location(loc) or is_excluded_location(ext_path.replace("---", " ").replace("-", " ")):
                continue

            combined_loc = f"{loc} {ext_path}".lower()
            is_us_or_rem = bool(
                "remote" in combined_loc
                or "united states" in combined_loc
                or "usa" in combined_loc
                or "/job/us-" in ext_path.lower()
                or "/job/us_" in ext_path.lower()
                or re.search(r'\b(us|usa)\b', loc, re.I)
                or re.search(r'\b(al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)\b', loc, re.I)
            )
            if not is_us_or_rem:
                continue

            job_url = f"{base_url}{ext_path}"
            is_remote = bool("remote" in loc.lower() or "remote" in title.lower())

            seen[ext_path] = {
                "company": company_name,
                "title": title,
                "location": loc,
                "url": job_url,
                "date_posted": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "ats": "Workday",
                "remote": is_remote,
                "direct_url": job_url,
                "source": "direct_ats",
            }

    return list(seen.values())


def probe_smartrecruiters_company(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh US matching engineering roles from a company's SmartRecruiters public API."""
    if not slug:
        return []

    jobs = []
    offset = 0
    limit = 100
    max_pages = 5

    for _ in range(max_pages):
        url = (
            f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(slug)}"
            f"/postings?limit={limit}&offset={offset}&country=us"
        )
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=12) as res:
                data = json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"    [SmartRecruiters error: {slug}] {e}")
            break
        except Exception as e:
            print(f"    [SmartRecruiters error: {slug}] {e}")
            break

        postings = data.get("content", [])
        if not postings:
            break

        stop_paging = False
        for item in postings:
            pub_dt = parse_iso_or_epoch_to_dt(item.get("releasedDate"))
            if max_lookback_hours > 0 and pub_dt and not is_job_fresh(pub_dt, max_lookback_hours):
                # SmartRecruiters returns postings newest-first
                stop_paging = True
                continue
            if max_lookback_hours > 0 and not pub_dt:
                continue

            title = (item.get("name") or "").strip()
            if not title or not is_mle_role(title) or EXCLUDED_SENIORITY_RE.search(title):
                continue
            if EXCLUDED_CLEARANCE_RE.search(title) or is_dealbreaker_role(title, ""):
                continue

            loc_obj = item.get("location") or {}
            country = (loc_obj.get("country") or "").lower()
            if country and country != "us":
                continue
            location = (loc_obj.get("fullLocation") or "").strip()
            if not location:
                parts = [loc_obj.get("city", ""), loc_obj.get("region", "")]
                location = ", ".join(p for p in parts if p) or "United States"
            if is_excluded_location(location):
                continue

            job_id = item.get("id")
            if not job_id:
                continue
            comp_ident = (item.get("company") or {}).get("identifier") or slug
            apply_url = f"https://jobs.smartrecruiters.com/{comp_ident}/{job_id}"
            date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else datetime.now(timezone.utc).strftime("%Y-%m-%d")
            is_remote = bool(loc_obj.get("remote") or "remote" in location.lower() or "remote" in title.lower())

            jobs.append({
                "company": company_name,
                "title": title,
                "location": location,
                "url": apply_url,
                "date_posted": date_posted,
                "ats": "SmartRecruiters",
                "remote": is_remote,
                "direct_url": apply_url,
                "source": "direct_ats",
            })

        total_found = int(data.get("totalFound", 0))
        offset += limit
        if stop_paging or offset >= total_found:
            break

    return jobs


def probe_rippling_company(company_name: str, slug: str, max_lookback_hours: int = 48) -> list[dict]:
    """Scrapes fresh US matching engineering roles from a company's Rippling ATS public JSON API."""
    if not slug:
        return []

    list_url = f"https://api.rippling.com/platform/api/ats/v1/board/{urllib.parse.quote(slug)}/jobs"
    req = urllib.request.Request(list_url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=12) as res:
            postings = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"    [Rippling error: {slug}] {e}")
        return []
    except Exception as e:
        print(f"    [Rippling error: {slug}] {e}")
        return []

    if not isinstance(postings, list) or not postings:
        return []

    jobs = []
    seen_urls = set()
    for item in postings:
        if not isinstance(item, dict):
            continue
        title = (item.get("name") or "").strip()
        if not title or not is_mle_role(title) or EXCLUDED_SENIORITY_RE.search(title):
            continue
        if EXCLUDED_CLEARANCE_RE.search(title) or is_dealbreaker_role(title, ""):
            continue

        wl = item.get("workLocation") or {}
        location = (wl.get("label") if isinstance(wl, dict) else str(wl or "")).strip() or "United States"
        if is_excluded_location(location):
            continue

        job_uuid = (item.get("uuid") or "").strip()
        apply_url = (item.get("url") or "").strip()
        if not apply_url and job_uuid:
            apply_url = f"https://ats.rippling.com/{slug}/jobs/{job_uuid}"
        if not apply_url or apply_url in seen_urls:
            continue

        # Fetch detail JSON only for matching US-tech roles to enforce exact createdOn freshness, workLocations & description filters
        pub_dt = None
        if job_uuid:
            detail_url = f"{list_url}/{urllib.parse.quote(job_uuid)}"
            try:
                d_req = urllib.request.Request(detail_url, headers=HEADERS)
                with urllib.request.urlopen(d_req, timeout=10) as d_res:
                    detail = json.loads(d_res.read().decode("utf-8"))
                if isinstance(detail, dict):
                    if detail.get("activeJobApplication") is False or detail.get("unlistedFromSearch") is True:
                        continue
                    work_locs = [
                        (x.get("label") if isinstance(x, dict) else str(x)).strip()
                        for x in (detail.get("workLocations") or [])
                        if x
                    ]
                    if work_locs and all(is_excluded_location(loc) for loc in work_locs):
                        continue
                    pub_dt = parse_iso_or_epoch_to_dt(detail.get("createdOn"))
                    raw_desc = detail.get("description") or ""
                    if isinstance(raw_desc, dict):
                        raw_desc = " ".join(str(v) for v in raw_desc.values() if isinstance(v, str))
                    plain_desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(raw_desc))).strip()
                    if plain_desc and (EXCLUDED_CLEARANCE_RE.search(plain_desc) or is_dealbreaker_role(title, plain_desc)):
                        continue
            except Exception:
                pass

        if max_lookback_hours > 0 and (not pub_dt or not is_job_fresh(pub_dt, max_lookback_hours)):
            continue

        seen_urls.add(apply_url)
        date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        is_remote = bool("remote" in location.lower() or "remote" in title.lower())

        jobs.append({
            "company": company_name,
            "title": title,
            "location": location,
            "url": apply_url,
            "date_posted": date_posted,
            "ats": "Rippling",
            "remote": is_remote,
            "direct_url": apply_url,
            "source": "direct_ats",
        })

    return jobs


def probe_oracle_hcm_company(company_name: str, career_url: str, max_lookback_hours: int = 48) -> list[dict]:
    """
    Scrapes fresh US matching engineering roles from an Oracle Fusion Cloud HCM portal
    via Oracle's unauthenticated Candidate Experience REST API (`recruitingCEJobRequisitions`).
    Requires `expand=requisitionList.secondaryLocations` for Oracle to populate `requisitionList`.
    """
    parsed = urllib.parse.urlparse((career_url or "").strip())
    if "oraclecloud.com" not in parsed.netloc.lower():
        return []
    m_site = re.search(r"/hcmUI/CandidateExperience/[^/]+/sites/([^/?#]+)", parsed.path, re.IGNORECASE)
    if not m_site:
        return []
    host = f"{parsed.scheme or 'https'}://{parsed.netloc}"
    site = m_site.group(1)

    list_url = (
        f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={urllib.parse.quote(site)},limit=50,sortBy=POSTING_DATES_DESC"
    )
    req = urllib.request.Request(list_url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=14) as res:
            data = json.loads(res.read().decode("utf-8", errors="replace"))
    except Exception:
        return []

    items = data.get("items") or []
    reqs = items[0].get("requisitionList") or [] if items else []
    if not reqs:
        return []

    jobs = []
    seen_urls = set()
    now_utc = datetime.now(timezone.utc)

    for r in reqs:
        title = (r.get("Title") or "").strip()
        rid = str(r.get("Id") or "").strip()
        if not title or not rid:
            continue

        # US-only filter (Oracle provides ISO country code in PrimaryLocationCountry)
        country = (r.get("PrimaryLocationCountry") or "").strip().upper()
        location = (r.get("PrimaryLocation") or "").strip()
        if country and country != "US":
            continue
        if not country and location and is_excluded_location(location):
            continue
        if location and is_excluded_location(location):
            continue

        if not is_mle_role(title):
            continue
        if EXCLUDED_SENIORITY_RE.search(title) or EXCLUDED_CLEARANCE_RE.search(title):
            continue

        posted_raw = (r.get("PostedDate") or "").strip()
        pub_dt = None
        if posted_raw:
            try:
                if len(posted_raw) == 10:
                    pub_dt = datetime.strptime(posted_raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                else:
                    pub_dt = parse_iso_or_epoch_to_dt(posted_raw)
            except Exception:
                pub_dt = None

        if max_lookback_hours > 0 and pub_dt:
            # PostedDate is date-granular (YYYY-MM-DD), so allow +24h cushion for timezone boundary
            age_h = (now_utc - pub_dt).total_seconds() / 3600.0
            if age_h > (max_lookback_hours + 24):
                continue

        apply_url = f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}"
        if apply_url in seen_urls:
            continue

        # Lightweight detail check for clearance / non-sponsorship dealbreakers
        try:
            det_url = (
                f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                f"?expand=all&onlyData=true&finder=ById;Id=%22{urllib.parse.quote(rid)}%22,siteNumber={urllib.parse.quote(site)}"
            )
            with urllib.request.urlopen(urllib.request.Request(det_url, headers=HEADERS), timeout=8) as dres:
                det_data = json.loads(dres.read().decode("utf-8", errors="replace"))
            ditems = det_data.get("items") or []
            if ditems:
                d0 = ditems[0]
                raw_desc = " ".join(
                    str(d0.get(k) or "")
                    for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
                )
                plain_desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_desc)).strip()
                if plain_desc and (EXCLUDED_CLEARANCE_RE.search(plain_desc) or is_dealbreaker_role(title, plain_desc)):
                    continue
        except Exception:
            pass

        seen_urls.add(apply_url)
        date_posted = pub_dt.strftime("%Y-%m-%d") if pub_dt else now_utc.strftime("%Y-%m-%d")
        workplace = (r.get("WorkplaceType") or "").lower()
        is_remote = bool("remote" in location.lower() or "remote" in title.lower() or "remote" in workplace)

        jobs.append({
            "company": company_name,
            "title": title,
            "location": location or "United States",
            "url": apply_url,
            "date_posted": date_posted,
            "ats": "OracleHCM",
            "remote": is_remote,
            "direct_url": apply_url,
            "source": "direct_ats",
        })

    return jobs


def _probe_company_task(item: dict, lookback_hours: int) -> tuple[str, str, list[dict]]:
    """Helper to probe an individual company across its detected ATS platform."""
    c_name = item["name"]
    ats = item["ats"]
    slug = item["slug"]
    career_url = item.get("career_url", "")
    found = []
    try:
        if ats == "Greenhouse":
            found = probe_greenhouse_company(c_name, slug, max_lookback_hours=lookback_hours)
        elif ats == "Ashby":
            found = probe_ashby_company(c_name, slug, max_lookback_hours=lookback_hours)
        elif ats == "Lever":
            found = probe_lever_company(c_name, slug, max_lookback_hours=lookback_hours)
        elif ats == "Workday":
            found = probe_workday_company(c_name, career_url, max_lookback_hours=lookback_hours)
        elif ats == "SmartRecruiters":
            found = probe_smartrecruiters_company(c_name, slug, max_lookback_hours=lookback_hours)
        elif ats == "Rippling":
            found = probe_rippling_company(c_name, slug, max_lookback_hours=lookback_hours)
        elif ats == "OracleHCM":
            found = probe_oracle_hcm_company(c_name, career_url, max_lookback_hours=lookback_hours)
    except Exception as e:
        pass
    return c_name, ats, found


def run_direct_ats_scraper(lookback_hours: int = 48, max_companies: int = 0) -> list[dict]:
    """
    Scans cataloged companies from companies.json, fetches fresh roles via direct APIs,
    and merges them into all_jobs.json. Supports Greenhouse, Ashby, Lever, Workday, SmartRecruiters, Rippling, and OracleHCM.
    Uses ThreadPoolExecutor across 15 parallel workers for high throughput.
    If max_companies <= 0, scans all eligible companies in the directory.
    """
    from company_directory import prune_excluded_companies
    prune_excluded_companies()
    comp_data = load_company_directory()
    companies = comp_data.get("companies", {})
    if not companies:
        print("[Direct ATS] No companies found in companies.json.")
        return []

    # Select candidate companies that use Greenhouse, Ashby, Lever, Workday, SmartRecruiters, Rippling, or OracleHCM
    target_list = []
    for key, c in companies.items():
        c_name = c.get("name", key)
        if is_excluded_company(c_name) or is_excluded_company(key) or is_excluded_company(key.replace("-", " ")):
            continue
        ats = (c.get("ats") or "").strip()
        career_url = (c.get("career_url") or "").strip()
        if not career_url:
            continue
        if ats in ("Greenhouse", "Ashby", "Lever", "Workday", "SmartRecruiters", "Rippling", "OracleHCM"):
            if ats in ("Workday", "OracleHCM"):
                slug = ""
            elif ats == "Rippling":
                m_rip = re.search(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", career_url, re.IGNORECASE)
                slug = m_rip.group(1) if m_rip else ""
            else:
                slug = career_url.rstrip("/").split("/")[-1]
            target_list.append({
                "name": c_name,
                "ats": ats,
                "slug": slug,
                "career_url": career_url,
                "last_seen": c.get("last_seen", ""),
                "key": key,
            })

    # Prioritize by recency; scan all if max_companies <= 0
    target_list.sort(key=lambda x: x.get("last_seen", ""), reverse=True)
    batch = target_list[:max_companies] if max_companies > 0 else target_list

    workers = min(15, len(batch)) if batch else 1
    print(f">>> [Direct ATS Scraper] Scanning {len(batch)} of {len(target_list)} companies in parallel (lookback: {lookback_hours}h, workers: {workers})...", flush=True)
    surfaced_jobs = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_probe_company_task, item, lookback_hours): item for item in batch}
        for future in as_completed(futures):
            c_name, ats, found = future.result()
            if found:
                print(f"  [+] {c_name} ({ats}): +{len(found)} fresh role(s)", flush=True)
                surfaced_jobs.extend(found)

    print(f"\n[Direct ATS Scraper] Total fresh roles surfaced: {len(surfaced_jobs)}")

    if surfaced_jobs:
        added = _merge_into_all_jobs(surfaced_jobs)
        print(f"[Direct ATS Scraper] Master DB: {added} new unique roles merged.")

    return surfaced_jobs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Direct ATS Scraper for Greenhouse, Ashby, Lever, and Workday")
    parser.add_argument("--lookback", type=int, default=48, help="Lookback window in hours (default: 48)")
    parser.add_argument("--limit", type=int, default=0, help="Max companies to scan per run (0 = scan all, default: 0)")
    args = parser.parse_args()

    run_direct_ats_scraper(lookback_hours=args.lookback, max_companies=args.limit)
