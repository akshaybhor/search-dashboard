#!/usr/bin/env python3
"""
generate_daily_queue.py — Autonomous Daily Application Queue Generator.

Filters all_jobs.json and scores.json for:
1. Target ATS: Greenhouse and Ashby (expandable to Workday).
2. Lookback: Last 48 hours (fresh and unexpired).
3. Quality: AI Fit Score >= 50.

Outputs clean, ready-to-process queue to:
- Daily/daily_queue.json (structured with metadata & ATS grouping)
- Daily/daily_queue.txt  (simple list of URLs for fast piping)
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ALL_JOBS_PATH = os.path.join(SCRIPT_DIR, "all_jobs.json")
SCORES_PATH = os.path.join(SCRIPT_DIR, "scores.json")
DAILY_DIR = os.path.join(SCRIPT_DIR, "Daily")
QUEUE_JSON_PATH = os.path.join(DAILY_DIR, "daily_queue.json")
QUEUE_TXT_PATH = os.path.join(DAILY_DIR, "daily_queue.txt")
WORKDAY_QUEUE_JSON_PATH = os.path.join(DAILY_DIR, "workday_daily_queue.json")
WORKDAY_QUEUE_TXT_PATH = os.path.join(DAILY_DIR, "workday_daily_queue.txt")


def get_effective_direct_url(job: dict) -> tuple[str, str]:
    """
    Returns (direct_url, ats_name) if the job has a valid direct ATS URL
    (Greenhouse, Ashby, Workday, Lever, SmartRecruiters, or Universal).
    Prefers job['direct_url'], then job['url'].
    """
    d_url = (job.get("direct_url") or "").strip()
    u = (job.get("url") or "").strip()
    ats_field = (job.get("ats") or "").strip().lower()

    for candidate in [d_url, u]:
        if not candidate:
            continue
        c_low = candidate.lower()
        if "greenhouse.io" in c_low or "gh_jid=" in c_low:
            return candidate, "Greenhouse"
        if "ashbyhq.com" in c_low or "ashby_jid=" in c_low:
            return candidate, "Ashby"
        if ("myworkdayjobs.com" in c_low or "myworkdaysite.com" in c_low or ".myworkday.com" in c_low) and "/job/" in c_low:
            return candidate, "Workday"
        if "lever.co" in c_low or "jobs.lever.co" in c_low:
            return candidate, "Lever"
        if "smartrecruiters.com" in c_low:
            return candidate, "SmartRecruiters"
        if "rippling.com" in c_low:
            return candidate, "Rippling"
        if "oraclecloud.com" in c_low and "/hcmui/candidateexperience/" in c_low:
            return candidate, "OracleHCM"

    if "greenhouse" in ats_field and ("boards.greenhouse.io" in u or "job-boards.greenhouse.io" in u):
        return u, "Greenhouse"
    if "ashby" in ats_field and "jobs.ashbyhq.com" in u:
        return u, "Ashby"
    if "workday" in ats_field and ("myworkdayjobs.com" in u.lower() or "myworkdaysite.com" in u.lower() or ".myworkday.com" in u.lower()) and "/job/" in u.lower():
        return u, "Workday"
    if "lever" in ats_field and "lever.co" in u.lower():
        return u, "Lever"
    if "smartrecruiters" in ats_field and "smartrecruiters.com" in u.lower():
        return u, "SmartRecruiters"
    if "rippling" in ats_field and "rippling.com" in u.lower():
        return u, "Rippling"
    if "oracle" in ats_field and "oraclecloud.com" in u.lower():
        return u, "OracleHCM"

    # Direct company career site or generic ATS (Universal form engine)
    for candidate in [d_url, u]:
        if not candidate:
            continue
        c_low = candidate.lower()
        if any(agg in c_low for agg in ["linkedin.com", "indeed.com", "ziprecruiter.com", "glassdoor.com", "dice.com", "monster.com", "simplyhired.com"]):
            continue
        if any(k in c_low for k in ["/job", "/career", "/apply", "bamboohr.com", "breezy.hr", "applytojob.com", "workable.com"]):
            return candidate, "Universal"

    return "", ""


def parse_timestamp(ts_str: str) -> datetime | None:
    """Parses ISO or standard datetime strings into UTC timezone-aware datetime."""
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        s_clean = s.replace("Z", "+00:00")
        if " " in s_clean and "T" not in s_clean:
            s_clean = s_clean.replace(" ", "T")
        dt = datetime.fromisoformat(s_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except Exception:
            pass
    return None


def _job_timestamp(job: dict, strict_hours: bool = False) -> datetime | None:
    """Returns best freshness timestamp (first_seen -> scraped_at -> timestamped date_posted)."""
    for field in ("first_seen", "scraped_at"):
        fs = parse_timestamp(job.get(field, ""))
        if fs:
            return fs
    dp_raw = str(job.get("date_posted") or "").strip()
    if dp_raw:
        if strict_hours and "T" not in dp_raw and ":" not in dp_raw:
            return None  # Date-only YYYY-MM-DD is too coarse for a <=12h Sniper window
        dp = parse_timestamp(dp_raw)
        if dp:
            return dp
    return None


def compute_age_and_priority(first_seen_str: str, fit_score: int, now_utc: datetime = None) -> tuple[float, int, int, bool]:
    """
    Computes (age_hours, freshness_bonus, composite_score, is_sniper_hot).
    Boosts fresh postings so <6h & <12h jobs always outrank 40h+ stale postings.
    """
    now = now_utc or datetime.now(timezone.utc)
    dt = parse_timestamp(first_seen_str)
    if dt:
        age_hours = max(0.0, round((now - dt).total_seconds() / 3600.0, 2))
    else:
        age_hours = 999.0

    if age_hours <= 6.0:
        freshness_bonus = 15
    elif age_hours <= 12.0:
        freshness_bonus = 8
    elif age_hours <= 24.0:
        freshness_bonus = 3
    else:
        freshness_bonus = 0

    is_sniper_hot = (age_hours <= 6.0) and (fit_score >= 75 or fit_score == 0)
    composite_score = int(fit_score) + freshness_bonus
    return age_hours, freshness_bonus, composite_score, is_sniper_hot


def _fresh_priority_sort_key(item: dict) -> tuple:
    return (
        1 if item.get("is_sniper_hot") else 0,
        item.get("composite_score", item.get("score", 0)),
        -float(item.get("age_hours", 999.0)),
        item.get("score", 0),
    )


def is_recent(job: dict, max_hours: int = 48) -> bool:
    """Checks if job was first seen, scraped, or posted within the lookback window."""
    if max_hours <= 0:
        return True
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_hours)
    strict_hours = max_hours <= 12

    for field in ("first_seen", "scraped_at"):
        fs = parse_timestamp(job.get(field, ""))
        if fs and fs >= cutoff:
            return True

    dp_raw = str(job.get("date_posted") or "").strip()
    if dp_raw:
        if strict_hours and "T" not in dp_raw and ":" not in dp_raw:
            return False
        dp = parse_timestamp(dp_raw)
        if dp:
            grace = timedelta(hours=0) if strict_hours else timedelta(days=1)
            if dp >= (cutoff - grace):
                return True

    return False


def is_eligible_daily_job(title: str, location: str, direct_url: str, company: str = "") -> bool:
    """
    Filters daily SWE / AI-ML / Backend / Data application queue:
    - Excludes internships, co-ops, German gender tags, and non-US locations/URLs/foreign-HQ boards.
    - Excludes over-senior/executive roles (Staff/Principal/Architect/Director/Manager/VP/Lead).
    - Excludes US-citizenship / security-clearance / municipal traps.
    - Excludes pure Ops / DevOps / SRE / Cloud Ops / Network / Pre-Sales / Hardware / Build-Systems noise,
      while keeping 100% of SWE (I/II/Mid/Senior), Backend, Full-Stack, AI/ML, LLM/Agents,
      Computer Vision, Data Engineer/Platform, C++/Distributed Systems, and Robotics SWE tracks.
    """
    title_low = (title or "").lower()
    loc_low = (location or "").lower()
    u_low = (direct_url or "").lower()
    comp_low = (company or "").lower()

    # 1. Internships, co-ops, and German gender-tag titles
    if re.search(r"\bintern\b|\binternship\b|\bco-?op\b|\bco\s+op\b|\(m/w/d\)|\(f/m/d\)|\(w/m/d\)", title_low):
        return False

    # 2. Over-senior / executive titles (keep SWE I / II / Mid / Senior)
    if re.search(
        r"\b(staff|principal|architect|distinguished|fellow|director|manager|head of|vp|vice president|chief|lead)\b",
        title_low,
    ):
        return False
    # Catch Workday URL slugs that reveal hidden Architect / GPU Driver requisitions
    if any(slug in u_low for slug in ["gpu-driver", "-architect_", "-architect/"]):
        return False

    # 3. Pure Ops / DevOps / SRE / Pre-Sales / Hardware / Build-Systems / Support / QA noise
    if re.search(
        r"\b(devops|devsecops|site reliability|sre|solutions architect|sales engineer|pre-?sales|"
        r"field engineer|support engineer|technical support|customer engineer|hyperscaler|cloud titans|"
        r"datacenter network(?:ing)?|data center network(?:ing)?|network engineer|gpu driver|silicon|fpga|asic|"
        r"firmware|hardware engineer|qa engineer|quality assurance|sdet|test engineer|"
        r"build platforms?|build systems?)\b",
        title_low,
    ):
        return False

    # Pure Cloud / Infrastructure / Platform roles (keep when clearly AI/ML/Data/LLM/Backend/SWE)
    if re.search(
        r"\b(cloud engineer|aws cloud|azure cloud|gcp cloud|infrastructure engineer|platform engineer)\b",
        title_low,
    ) and not re.search(
        r"\b(ai|ml|machine learning|llm|inference|data|backend|full[\s-]?stack|software|distributed|vision|robotics)\b",
        title_low,
    ):
        return False

    # 4. US-citizenship / security-clearance / federal / municipal traps
    if re.search(
        r"\b(ts/sci|ts-sci|top secret|secret clearance|security clearance|active clearance|"
        r"clearance required|polygraph|dod|federal|govcloud|public sector)\b",
        title_low,
    ):
        return False
    if any(
        blocked in comp_low or blocked in u_low
        for blocked in [
            "metrostar", "morse corp", "morsecorp", "city of new york", "cityofnewyork",
            "booz allen", "leidos", "peraton", "general dynamics", "raytheon",
            "lockheed martin", "northrop grumman", "l3harris", "bae systems",
        ]
    ):
        return False

    # 5. Foreign-HQ slip-throughs (boards that omit country in the location field)
    if any(
        fq in comp_low or fq in u_low
        for fq in ["bjakcareer", "/bjak", "bjak."]
    ):
        return False

    # 6. Non-US locations and international URLs
    if any(nu in loc_low for nu in [
        "united kingdom", "london", "germany", "berlin", "munich", "india", "bengaluru", "bangalore",
        "pune", "noida", "hyderabad", "chennai", "mumbai", "gurgaon", "gurugram", "delhi",
        "trivandrum", "thiruvananthapuram", "kochi", "coimbatore", "kolkata", "ahmedabad", "canada",
        "toronto", "vancouver", "montreal", "australia", "sydney", "melbourne", "singapore", "poland",
        "warsaw", "krakow", "ireland", "dublin", "amsterdam", "netherlands", "france", "paris",
        "romania", "bucharest", "saudi arabia", "khobar", "riyadh", "jeddah", "uae", "dubai",
        "abu dhabi", "qatar", "doha", "egypt", "cairo", "mexico", "ciudad de mexico",
        "ciudad de méxico", "mexico city", "monterrey", "guadalajara", "colombia", "bogota", "bogotá",
        "argentina", "buenos aires", "chile", "santiago", "peru", "lima", "brazil", "sao paulo",
        "são paulo", "costa rica", "malaysia", "kuala lumpur", "selangor", "petaling jaya",
        "philippines", "manila", "vietnam", "ho chi minh", "hanoi", "indonesia", "jakarta",
        "thailand", "bangkok", "taiwan", "taipei", "japan", "tokyo", "south korea", "seoul",
        "china", "beijing", "shanghai", "hong kong", "israel", "tel aviv", "spain", "madrid",
        "barcelona", "italy", "milan", "rome", "portugal", "lisbon", "sweden", "stockholm",
        "norway", "oslo", "denmark", "copenhagen", "finland", "helsinki", "switzerland", "zurich",
        "austria", "vienna", "belgium", "brussels", "czech", "prague", "hungary", "budapest",
        "greece", "athens", "turkey", "istanbul", "south africa", "cape town", "johannesburg",
        "new zealand", "auckland", "wellington", "remote - emea", "remote - apac", "remote - latam",
        "remote (uk)", "remote (eu)", "remote - europe", "remote - canada", "remote - india",
    ]):
        return False
    if re.search(
        r"\b(canada|toronto|vancouver|montreal|london|uk|romania|bucharest|india|noida|bangalore|bengaluru|"
        r"hyderabad|pune|mumbai|delhi|gurgaon|gurugram|chennai|trivandrum|thiruvananthapuram|kochi|coimbatore|"
        r"kolkata|ahmedabad|singapore|poland|warsaw|krakow|germany|berlin|"
        r"munich|australia|sydney|melbourne|dublin|ireland|amsterdam|netherlands|paris|france|saudi|khobar|riyadh|jeddah|"
        r"dubai|qatar|doha|cairo|mexico|monterrey|guadalajara|bogota|santiago|buenos-aires|"
        r"malaysia|kuala-lumpur|philippines|manila|vietnam|jakarta|bangkok|tokyo|seoul|tel-aviv|"
        r"madrid|barcelona|stockholm|zurich|prague|athens|auckland)\b",
        u_low,
    ) or "/job/in-" in u_low:
        return False
    return True


def build_daily_queue(min_score: int = 50, max_hours: int = 48, allowed_ats: set[str] = None) -> dict:
    """Extracts, scores, and categorizes eligible jobs with freshness-weighted priority."""
    if not os.path.exists(ALL_JOBS_PATH):
        raise FileNotFoundError(f"Missing {ALL_JOBS_PATH}")

    with open(ALL_JOBS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    all_jobs = data.get("jobs", []) if isinstance(data, dict) else data

    scores = {}
    if os.path.exists(SCORES_PATH):
        try:
            with open(SCORES_PATH, "r", encoding="utf-8") as f:
                sc_data = json.load(f)
                scores = sc_data.get("scores", {}) if isinstance(sc_data, dict) else {}
        except Exception as e:
            print(f"⚠️ Warning loading scores.json: {e}")

    now_utc = datetime.now(timezone.utc)
    allowed = {a.lower() for a in allowed_ats} if allowed_ats and "all" not in allowed_ats else None

    greenhouse_jobs = []
    ashby_jobs = []
    workday_jobs = []
    lever_jobs = []
    smartrecruiters_jobs = []
    rippling_jobs = []
    oraclehcm_jobs = []
    universal_jobs = []
    seen_urls = set()

    for job in all_jobs:
        url = job.get("url", "").strip()
        if not url or url in seen_urls:
            continue

        direct_url, ats = get_effective_direct_url(job)
        if not direct_url or not ats:
            continue
        if allowed and ats.lower() not in allowed:
            continue

        if not is_eligible_daily_job(
            job.get("title") or "",
            job.get("location") or "",
            direct_url,
            job.get("company") or "",
        ):
            continue

        if not is_recent(job, max_hours=max_hours):
            continue

        score_info = scores.get(url, {}) or scores.get(direct_url, {})
        fit_score = score_info.get("score")
        if fit_score is None:
            fit_score = job.get("fit_score", 0)

        try:
            fit_score = int(fit_score)
        except (ValueError, TypeError):
            fit_score = 0

        if fit_score < min_score:
            continue

        seen_key = direct_url.strip().lower().rstrip("/")
        if seen_key in seen_urls:
            continue
        seen_urls.add(seen_key)

        first_seen_val = job.get("first_seen", "") or job.get("scraped_at", "")
        ts_ref = first_seen_val or job.get("date_posted", "")
        age_hours, freshness_bonus, composite_score, is_sniper_hot = compute_age_and_priority(ts_ref, fit_score, now_utc)

        item = {
            "company": job.get("company", "").strip(),
            "title": job.get("title", "").strip(),
            "location": job.get("location", "").strip(),
            "score": fit_score,
            "freshness_bonus": freshness_bonus,
            "composite_score": composite_score,
            "age_hours": age_hours,
            "is_sniper_hot": is_sniper_hot,
            "verdict": score_info.get("verdict", "strong" if fit_score >= 80 else "good"),
            "ats": ats,
            "date_posted": job.get("date_posted", ""),
            "first_seen": first_seen_val,
            "url": direct_url,
            "source_url": url,
        }

        if ats == "Greenhouse":
            greenhouse_jobs.append(item)
        elif ats == "Ashby":
            ashby_jobs.append(item)
        elif ats == "Workday":
            workday_jobs.append(item)
        elif ats == "Lever":
            lever_jobs.append(item)
        elif ats == "SmartRecruiters":
            smartrecruiters_jobs.append(item)
        elif ats == "Rippling":
            rippling_jobs.append(item)
        elif ats == "OracleHCM":
            oraclehcm_jobs.append(item)
        elif ats == "Universal":
            universal_jobs.append(item)

    for grp in (greenhouse_jobs, ashby_jobs, workday_jobs, lever_jobs, smartrecruiters_jobs, rippling_jobs, oraclehcm_jobs, universal_jobs):
        grp.sort(key=_fresh_priority_sort_key, reverse=True)

    all_eligible = sorted(
        greenhouse_jobs + ashby_jobs + workday_jobs + lever_jobs + smartrecruiters_jobs + rippling_jobs + oraclehcm_jobs + universal_jobs,
        key=_fresh_priority_sort_key,
        reverse=True,
    )

    now_est_str = now_utc.astimezone(timezone(timedelta(hours=-5))).strftime("%Y-%m-%d %I:%M %p EST")

    return {
        "generated_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date_est": now_est_str,
        "min_score": min_score,
        "lookback_hours": max_hours,
        "summary": {
            "total": len(all_eligible),
            "greenhouse_count": len(greenhouse_jobs),
            "ashby_count": len(ashby_jobs),
            "workday_count": len(workday_jobs),
            "lever_count": len(lever_jobs),
            "smartrecruiters_count": len(smartrecruiters_jobs),
            "rippling_count": len(rippling_jobs),
            "oraclehcm_count": len(oraclehcm_jobs),
            "universal_count": len(universal_jobs),
        },
        "greenhouse": greenhouse_jobs,
        "ashby": ashby_jobs,
        "workday": workday_jobs,
        "lever": lever_jobs,
        "smartrecruiters": smartrecruiters_jobs,
        "rippling": rippling_jobs,
        "oraclehcm": oraclehcm_jobs,
        "universal": universal_jobs,
        "all": all_eligible,
    }


def main():
    parser = argparse.ArgumentParser(description="Generate Daily Application Queue")
    parser.add_argument("--min-score", type=int, default=50, help="Minimum fit score (default: 50)")
    parser.add_argument("--lookback", type=int, default=48, help="Lookback window in hours (default: 48)")
    parser.add_argument("--ats", nargs="+", default=["all"], help="ATS platforms to include (default: all)")
    parser.add_argument("--out-json", default=None, help="Optional custom output JSON path (e.g. Daily/sniper_queue.json)")
    parser.add_argument("--out-txt", default=None, help="Optional custom output TXT path")
    parser.add_argument("--skip-enrich", action="store_true", help="Skip running resolve_ats enrichment before building queue")
    parser.add_argument("--skip-liveness", action="store_true", help="Skip rapid HTTP liveness verification")
    args = parser.parse_args()

    if not args.skip_enrich:
        try:
            from resolve_ats import enrich_jobs
            enrich_jobs(ALL_JOBS_PATH, max_known=150, max_unknown=5)
        except Exception as e:
            print(f"⚠️ Warning running ATS resolver enrichment: {e}")

    os.makedirs(DAILY_DIR, exist_ok=True)
    allowed_ats = {tok.strip().lower() for a in args.ats for tok in a.replace(",", " ").split() if tok.strip()}
    queue = build_daily_queue(min_score=args.min_score, max_hours=args.lookback, allowed_ats=allowed_ats)

    if not args.skip_liveness:
        try:
            from auto_apply.core.liveness_filter import filter_live_jobs
            print("🔍 [Pre-Apply] Running rapid HTTP liveness verification on candidate queues...")
            for k in ("greenhouse", "ashby", "workday", "lever", "smartrecruiters", "rippling", "oraclehcm", "universal"):
                if queue.get(k):
                    queue[k] = filter_live_jobs(queue[k])

            all_eligible = sorted(
                queue["greenhouse"] + queue["ashby"] + queue["workday"] + queue["lever"] + queue["smartrecruiters"] + queue["rippling"] + queue.get("oraclehcm", []) + queue["universal"],
                key=_fresh_priority_sort_key,
                reverse=True,
            )
            queue["all"] = all_eligible
            queue["summary"] = {
                "total": len(all_eligible),
                "greenhouse_count": len(queue["greenhouse"]),
                "ashby_count": len(queue["ashby"]),
                "workday_count": len(queue["workday"]),
                "lever_count": len(queue["lever"]),
                "smartrecruiters_count": len(queue["smartrecruiters"]),
                "rippling_count": len(queue["rippling"]),
                "oraclehcm_count": len(queue.get("oraclehcm", [])),
                "universal_count": len(queue["universal"]),
            }
        except Exception as e:
            print(f"⚠️ Warning running liveness verification: {e}")

    out_json = os.path.abspath(args.out_json) if args.out_json else QUEUE_JSON_PATH
    out_txt = os.path.abspath(args.out_txt) if args.out_txt else QUEUE_TXT_PATH
    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    os.makedirs(os.path.dirname(out_txt), exist_ok=True)

    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(queue, f, indent=2)

    with open(out_txt, "w", encoding="utf-8") as f:
        for item in queue.get("all", []):
            f.write(f"{item['url']}\n")

    # Only write dedicated Workday queue files when building the default daily queue
    if not args.out_json:
        workday_only = {
            "generated_at": queue["generated_at"],
            "date_est": queue["date_est"],
            "min_score": queue["min_score"],
            "lookback_hours": queue["lookback_hours"],
            "total": len(queue.get("workday", [])),
            "workday": queue.get("workday", []),
        }
        with open(WORKDAY_QUEUE_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(workday_only, f, indent=2)

        with open(WORKDAY_QUEUE_TXT_PATH, "w", encoding="utf-8") as f:
            for item in queue.get("workday", []):
                f.write(f"{item['url']}\n")

    print(f"✅ Daily Queue successfully generated in '{os.path.dirname(out_json)}':")
    print(f"   • Total Eligible Roles (Score >={args.min_score}, Lookback {args.lookback}h): {queue['summary'].get('total', 0)}")
    print(f"     - Greenhouse:      {queue['summary'].get('greenhouse_count', 0)}")
    print(f"     - Ashby:           {queue['summary'].get('ashby_count', 0)}")
    print(f"     - Workday:         {queue['summary'].get('workday_count', 0)}")
    print(f"     - Lever:           {queue['summary'].get('lever_count', 0)}")
    print(f"     - SmartRecruiters: {queue['summary'].get('smartrecruiters_count', 0)}")
    print(f"     - Rippling:        {queue['summary'].get('rippling_count', 0)}")
    print(f"     - OracleHCM:       {queue['summary'].get('oraclehcm_count', 0)}")
    print(f"     - Universal:       {queue['summary'].get('universal_count', 0)}")
    print(f"   • Files created: {out_json}, {out_txt}")


if __name__ == "__main__":
    main()
