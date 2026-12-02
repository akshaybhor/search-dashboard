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


if __name__ == "__main__":
    unittest.main()
