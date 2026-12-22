import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch

import scrape_direct_ats
from scrape_jobs import is_excluded_company, is_excluded_location


class _FakeResponse:
    def __init__(self, payload: dict):
        self._bytes = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestAuditFixes(unittest.TestCase):
    def test_defense_acronyms_word_bounded(self):
        for name in (
            "Bah", "Ngc", "Gdit", "Snc", "SAIC", "KBR", "PAE", "SMX",
            "General Dynamics", "Sierra Nevada Corporation",
            "SpaceX", "Rocket Lab", "Agile Defense", "Terran Orbital Corporation",
            "Mondo", "Engine", "STIC",
        ):
            self.assertTrue(is_excluded_company(name), f"Expected excluded: {name}")
        for safe in ("BahaCorp", "Syncro", "SingingBowl", "Elastic", "Mondoo", "WP Engine", "Squarespace", "Cohesity"):
            self.assertFalse(is_excluded_company(safe), f"Unexpectedly excluded: {safe}")

    def test_foreign_cities_excluded(self):
        for loc in ("Shanghai", "Beijing", "DE Bundesweit", "Ramat Gan,", "Herzliya"):
            self.assertTrue(is_excluded_location(loc), f"Expected excluded: {loc}")
        self.assertFalse(is_excluded_location("San Francisco, CA"))
        self.assertFalse(is_excluded_location("Remote - US"))

    def test_ashby_graphql_fallback_on_404(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        def fake_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "posting-api/job-board" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            if "ApiJobBoardWithTeams" in url:
                return _FakeResponse({
                    "data": {
                        "jobBoard": {
                            "jobPostings": [
                                {"id": "j1", "title": "Senior Infrastructure Engineer", "locationName": "San Francisco, CA", "workplaceType": "Hybrid"},
                                {"id": "j2", "title": "Senior Software Engineer", "locationName": "Shanghai", "workplaceType": "OnSite"},
                                {"id": "j3", "title": "Platform Engineer", "locationName": "Remote", "workplaceType": "Remote"},
                            ]
                        }
                    }
                })
            if "ApiJobPosting" in url:
                body = json.loads(req.data.decode("utf-8"))
                jid = body["variables"]["jobPostingId"]
                if jid == "j1":
                    return _FakeResponse({
                        "data": {
                            "jobPosting": {
                                "id": "j1",
                                "title": "Senior Infrastructure Engineer",
                                "publishedDate": today,
                                "locationName": "San Francisco, CA",
                                "workplaceType": "Hybrid",
                                "isListed": True,
                                "descriptionHtml": "<p>Build distributed backend infra.</p>",
                            }
                        }
                    })
                return _FakeResponse({
                    "data": {
                        "jobPosting": {
                            "id": "j3",
                            "title": "Platform Engineer",
                            "publishedDate": today,
                            "locationName": "Remote",
                            "workplaceType": "Remote",
                            "isListed": True,
                            "descriptionHtml": "<p>Requires active TS/SCI security clearance.</p>",
                        }
                    }
                })
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(scrape_direct_ats.urllib.request, "urlopen", side_effect=fake_urlopen):
            jobs = scrape_direct_ats.probe_ashby_company("Whatnot", "whatnot", max_lookback_hours=48)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["title"], "Senior Infrastructure Engineer")
        self.assertEqual(jobs[0]["url"], "https://jobs.ashbyhq.com/whatnot/j1")
        self.assertEqual(jobs[0]["ats"], "Ashby")

    def test_smartrecruiters_probe(self):
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        payload = {
            "totalFound": 3,
            "content": [
                {
                    "id": "7440001",
                    "name": "Senior Cloud Engineer",
                    "releasedDate": now_iso,
                    "company": {"identifier": "CheckPointSoftwareTechnologies2"},
                    "location": {"city": "Dallas", "region": "TX", "country": "us", "remote": False, "fullLocation": "Dallas, TX, United States"},
                },
                {
                    "id": "7440002",
                    "name": "Principal Software Engineer",
                    "releasedDate": now_iso,
                    "company": {"identifier": "CheckPointSoftwareTechnologies2"},
                    "location": {"city": "San Jose", "region": "CA", "country": "us", "remote": False, "fullLocation": "San Jose, CA, United States"},
                },
                {
                    "id": "7440003",
                    "name": "Senior DevOps Engineer",
                    "releasedDate": "2025-01-01T00:00:00Z",
                    "company": {"identifier": "CheckPointSoftwareTechnologies2"},
                    "location": {"city": "Austin", "region": "TX", "country": "us", "remote": True, "fullLocation": "Austin, TX, United States"},
                },
            ],
        }
        with patch.object(scrape_direct_ats.urllib.request, "urlopen", return_value=_FakeResponse(payload)):
            jobs = scrape_direct_ats.probe_smartrecruiters_company("Check Point Software", "CheckPointSoftwareTechnologies2", max_lookback_hours=48)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["title"], "Senior Cloud Engineer")
        self.assertEqual(jobs[0]["ats"], "SmartRecruiters")
        self.assertEqual(jobs[0]["url"], "https://jobs.smartrecruiters.com/CheckPointSoftwareTechnologies2/7440001")

    def test_unwrap_linkedin_apply_url_get_embedded_oracle_and_meta_refresh(self):
        import discover_candidate_portals
        import resolve_ats

        class _FakeHtmlResp:
            def __init__(self, final_url: str, body: str):
                self._url = final_url
                self._bytes = body.encode("utf-8")

            def geturl(self):
                return self._url

            def read(self, n=-1):
                return self._bytes if n < 0 else self._bytes[:n]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "linkedin.com/jobs-guest/jobs/api/jobPosting/4200000001" in url:
                return _FakeHtmlResp(
                    url,
                    '<code id="applyUrl" style="display: none"><!--"https://careers.acme-health.com/apply/123"--></code>',
                )
            if "careers.acme-health.com/apply/123" in url:
                return _FakeHtmlResp(
                    url,
                    '<html><script>window.TARGET="https:\\/\\/fa-acme.fa.ocs.oraclecloud.com\\/hcmUI\\/CandidateExperience\\/en\\/sites\\/CX_1001\\/job\\/9876";</script></html>',
                )
            if "careers.betafin.com" in url:
                return _FakeHtmlResp(
                    url,
                    '<html><head><meta http-equiv="refresh" content="0;url=https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2/jobs"></head></html>',
                )
            if "recruitingCEJobRequisitions" in url:
                return _FakeResponse({
                    "items": [{"requisitionList": [{"Id": "551", "Title": "Platform Engineer"}]}]
                })
            raise urllib.error.URLError("not mapped")

        with patch.object(resolve_ats.urllib.request, "urlopen", side_effect=fake_urlopen):
            direct, ats, root, slug = resolve_ats.unwrap_linkedin_apply_url("https://www.linkedin.com/jobs/view/4200000001/")
            self.assertEqual(ats, "OracleHCM")
            self.assertEqual(root, "https://fa-acme.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs")
            self.assertIn("/job/9876", direct)

            with patch.object(discover_candidate_portals, "check_greenhouse_board", return_value=[]), \
                 patch.object(discover_candidate_portals, "check_ashby_board", return_value=[]), \
                 patch.object(discover_candidate_portals, "check_lever_board", return_value=[]), \
                 patch.object(discover_candidate_portals, "check_smartrecruiters_board", return_value=[]), \
                 patch.object(discover_candidate_portals, "check_rippling_board", return_value=[]), \
                 patch.object(discover_candidate_portals, "discover_workday_sites_from_robots", return_value=(False, [])):
                p_ats, p_root, p_total = discover_candidate_portals.probe_company_portals("BetaFin", job_count=3)
            self.assertEqual(p_ats, "OracleHCM")
            self.assertEqual(p_root, "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2/jobs")
            self.assertEqual(p_total, 1)

    def test_seed_oracle_hcm_uscis_full_scan_max_probe_zero(self):
        import seed_oracle_hcm_boards

        class _FakeHtmlResp:
            def __init__(self, final_url: str, body: str):
                self._url = final_url
                self._bytes = body.encode("utf-8")

            def geturl(self):
                return self._url

            def read(self, n=-1):
                return self._bytes if n < 0 else self._bytes[:n]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        probed_urls = []

        def fake_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            probed_urls.append(url)
            if "careers.gammahealth.com" in url:
                return _FakeHtmlResp(
                    "https://gamma.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs",
                    "<html></html>",
                )
            raise urllib.error.URLError("timeout")

        sponsors = {"alpha-corp": 500, "beta-systems": 100, "gamma-health": 15}
        with patch.object(seed_oracle_hcm_boards.urllib.request, "urlopen", side_effect=fake_urlopen):
            found = seed_oracle_hcm_boards.discover_uscis_redirect_boards(
                sponsors,
                existing_companies={"beta-systems": {"ats": "Workday", "career_url": "https://beta.wd5.myworkdayjobs.com/Ext"}},
                max_probe=0,
                max_workers=2,
            )

        self.assertIn(("https://gamma.fa.us6.oraclecloud.com", "CX_1"), found)
        self.assertTrue(any("careers.alpha-corp".replace("-", "") in u or "careers.alphacorp.com" in u for u in probed_urls))
        self.assertFalse(any("betasystems" in u for u in probed_urls))

    def test_generate_daily_queue_fast_ats_summary_has_oraclehcm_count_and_dedups_sr_case(self):
        import os
        import sys
        import tempfile
        import generate_daily_queue as gdq

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake_jobs = {
            "jobs": [
                {
                    "company": "Boyd Gaming",
                    "title": "Sr Data Engineer",
                    "location": "Remote, US",
                    "ats": "SmartRecruiters",
                    "direct_url": "https://jobs.smartrecruiters.com/BoydGaming/3743990017569296",
                    "url": "https://jobs.smartrecruiters.com/BoydGaming/3743990017569296",
                    "first_seen": now_iso,
                    "fit_score": 80,
                },
                {
                    "company": "Boyd Gaming",
                    "title": "Sr Data Engineer",
                    "location": "Remote, US",
                    "ats": "SmartRecruiters",
                    "direct_url": "https://jobs.smartrecruiters.com/boydgaming/3743990017569296",
                    "url": "https://jobs.smartrecruiters.com/boydgaming/3743990017569296",
                    "first_seen": now_iso,
                    "fit_score": 80,
                },
                {
                    "company": "Oracle",
                    "title": "Core Infrastructure Engineer",
                    "location": "Austin, TX",
                    "ats": "OracleHCM",
                    "direct_url": "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_45001/job/352950",
                    "url": "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_45001/job/352950",
                    "first_seen": now_iso,
                    "fit_score": 85,
                },
            ]
        }

        with tempfile.TemporaryDirectory() as tmp:
            all_path = os.path.join(tmp, "all_jobs.json")
            scores_path = os.path.join(tmp, "scores.json")
            out_json = os.path.join(tmp, "sniper.json")
            out_txt = os.path.join(tmp, "sniper.txt")
            with open(all_path, "w", encoding="utf-8") as f:
                json.dump(fake_jobs, f)
            with open(scores_path, "w", encoding="utf-8") as f:
                json.dump({}, f)

            q = None
            orig_load = gdq.build_daily_queue

            def _wrapped_build(**kwargs):
                nonlocal q
                q = orig_load(**kwargs)
                return q

            import auto_apply.core.liveness_filter as lf
            with patch.object(gdq, "ALL_JOBS_PATH", all_path), \
                 patch.object(gdq, "SCORES_PATH", scores_path), \
                 patch.object(gdq, "DAILY_DIR", tmp), \
                 patch.object(gdq, "build_daily_queue", side_effect=_wrapped_build), \
                 patch.object(lf, "filter_live_jobs", side_effect=lambda items: items), \
                 patch.object(sys, "argv", [
                     "generate_daily_queue.py", "--min-score", "50", "--lookback", "48",
                     "--ats", "greenhouse", "ashby", "lever", "rippling", "smartrecruiters",
                     "--skip-enrich", "--out-json", out_json, "--out-txt", out_txt,
                 ]):
                gdq.main()

            written = json.load(open(out_json, encoding="utf-8"))
            self.assertIn("oraclehcm_count", written["summary"])
            self.assertEqual(written["summary"]["oraclehcm_count"], 0)
            self.assertEqual(len(written["smartrecruiters"]), 1)

    def test_triage_agent_ollama_think_false_and_keep_alive(self):
        import triage_agent

        captured = {}

        class _MockResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "message": {"content": '{"score": 85}'},
                    "prompt_eval_count": 42,
                    "eval_count": 7,
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _MockResp()

        with patch.object(triage_agent.urllib.request, "urlopen", side_effect=_fake_urlopen):
            fn = triage_agent.make_call_model(
                "gemma4:e2b",
                use_ai_server=True,
                ai_server_url="http://localhost:11434/v1",
                ai_server_model="gemma4:e2b",
            )
            out = fn("SYSTEM", "JOB")

        self.assertEqual(out, '{"score": 85}')
        self.assertEqual(captured["url"], "http://localhost:11434/api/chat")
        self.assertEqual(captured["timeout"], 180)
        self.assertEqual(captured["payload"]["model"], "gemma4:e2b")
        self.assertFalse(captured["payload"]["think"])
        self.assertEqual(captured["payload"]["keep_alive"], "60m")
        self.assertEqual(captured["payload"]["format"], "json")


if __name__ == "__main__":
    unittest.main()
