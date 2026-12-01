import unittest
from datetime import datetime, timezone

from import_aggregator_companies import (
    canonicalize_root_url,
    filter_candidate_companies,
    is_excluded_slug_or_name,
    looks_us_location,
    prettify_slug,
)


class TestImportAggregatorCompanies(unittest.TestCase):
    def test_looks_us_location(self):
        self.assertTrue(looks_us_location("San Francisco, CA", "https://jobs.lever.co/acme/123"))
        self.assertTrue(looks_us_location("United States", "https://jobs.ashbyhq.com/acme/123"))
        self.assertTrue(looks_us_location("Remote - US", "https://jobs.lever.co/acme/123"))
        self.assertTrue(looks_us_location("Remote", "https://jobs.lever.co/acme/123"))
        self.assertTrue(looks_us_location("Fort Worth, Texas", "https://alcon.wd5.myworkdayjobs.com/careers_alcon/job/Fort-Worth-Texas/SWE_1"))
        self.assertTrue(looks_us_location("US Ohio", "https://ambarella.wd108.myworkdayjobs.com/ambarella/job/US-Ohio/SWE_1"))
        self.assertTrue(looks_us_location("GA-Atlanta-3500PiedmontRd", "https://amerisbank.wd108.myworkdayjobs.com/ameris/job/GA-Atlanta/SWE_1"))
        self.assertTrue(looks_us_location("San Francisco", "https://adobe.wd5.myworkdayjobs.com/ext/job/San-Francisco/SWE_1"))
        self.assertTrue(looks_us_location("Washington DC", "https://aamc.wd5.myworkdayjobs.com/aamc/job/Washington-DC/SWE_1"))
        self.assertTrue(looks_us_location("2 Locations", "https://amainc.wd12.myworkdayjobs.com/ama_careers/job/Denver-CO-Corporate/SWE_1"))
        self.assertTrue(looks_us_location("48 Locations", "https://amerilife.wd5.myworkdayjobs.com/external/job/Remote-FL/SWE_1"))
        self.assertFalse(looks_us_location("London, United Kingdom", "https://jobs.lever.co/acme/123"))
        self.assertFalse(looks_us_location("Bengaluru, India", "https://jobs.lever.co/acme/123"))
        self.assertFalse(looks_us_location("Remote", "https://acme.wd1.myworkdayjobs.com/careers/job/Toronto-Canada/123"))
        self.assertFalse(looks_us_location("2 Locations", "https://abcfinancial.wd5.myworkdayjobs.com/abc/job/Poland/SWE_1"))
        self.assertFalse(looks_us_location("2 Locations", "https://allstate.wd5.myworkdayjobs.com/allstate/job/Ind--Blr-Sez-1/SWE_1"))
        self.assertFalse(looks_us_location("", "https://jobs.lever.co/acme/123"))

    def test_canonicalize_root_url_custom_domain(self):
        self.assertEqual(
            canonicalize_root_url("https://www.zipline.com/careers?gh_jid=12345", "Greenhouse", "flyzipline"),
            "https://job-boards.greenhouse.io/flyzipline",
        )
        self.assertEqual(
            canonicalize_root_url("https://boards.greenhouse.io/speechify/jobs/999", "Greenhouse", "speechify"),
            "https://job-boards.greenhouse.io/speechify",
        )
        self.assertEqual(
            canonicalize_root_url("https://procore.wd12.myworkdayjobs.com/en-US/procore_external_careers/job/Carpinteria-CA/SWE_1", "Workday", "procore"),
            "https://procore.wd12.myworkdayjobs.com/procore_external_careers",
        )

    def test_excluded_slug_and_spaceless(self):
        self.assertTrue(is_excluded_slug_or_name("accenturefederalservices"))
        self.assertTrue(is_excluded_slug_or_name("Anduril Industries"))
        self.assertFalse(is_excluded_slug_or_name("Speechify"))

    def test_prettify_slug(self):
        self.assertEqual(prettify_slug("hadrian-automation"), "Hadrian Automation")
        self.assertEqual(prettify_slug("field-ai"), "Field AI")

    def test_filter_dedups_existing_and_filters_roles(self):
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        existing = {
            "metrostar": {
                "name": "MetroStar",
                "ats": "Greenhouse",
                "career_url": "https://job-boards.greenhouse.io/metrostarsystems",
            },
            "hewlett-packard-enterprise": {
                "name": "Hewlett Packard Enterprise",
                "ats": "Workday",
                "career_url": "https://hpe.wd5.myworkdayjobs.com/JobsatHPE",
            },
        }
        sample_jobs = [
            # Duplicate via embedded domain -> same slug metrostarsystems
            {
                "ats": "Greenhouse",
                "company": "metrostarsystems",
                "title": "Senior Cloud Engineer",
                "location": "Reston, VA",
                "url": "https://metrostar.com/job-post/?gh_jid=1",
                "scraped_at": now_iso,
                "is_recruiter": False,
            },
            # Duplicate Workday tenant
            {
                "ats": "Workday",
                "company": "hpe",
                "title": "Software Engineer",
                "location": "San Jose, CA",
                "url": "https://hpe.wd5.myworkdayjobs.com/wfmathpe/job/San-Jose-CA/SWE_1",
                "scraped_at": now_iso,
                "is_recruiter": False,
            },
            # Non-tech / non-US / intern / recruiter filtered out
            {
                "ats": "Ashby",
                "company": "recruitingfirm",
                "title": "Software Engineer",
                "location": "New York, NY",
                "url": "https://jobs.ashbyhq.com/recruitingfirm/1",
                "scraped_at": now_iso,
                "is_recruiter": True,
            },
            {
                "ats": "Ashby",
                "company": "goodstartup",
                "title": "Principal Software Engineer",
                "location": "New York, NY",
                "url": "https://jobs.ashbyhq.com/goodstartup/1",
                "scraped_at": now_iso,
                "is_recruiter": False,
            },
            # Net-new valid US tech company
            {
                "ats": "Ashby",
                "company": "whatnot",
                "title": "Senior Infrastructure Engineer",
                "location": "San Francisco, CA",
                "url": "https://jobs.ashbyhq.com/whatnot/123",
                "scraped_at": now_iso,
                "is_recruiter": False,
            },
        ]
        candidates = filter_candidate_companies(sample_jobs, existing, days=14, min_jobs=1)
        self.assertEqual(len(candidates), 1)
        only = next(iter(candidates.values()))
        self.assertEqual(only["name"], "whatnot")
        self.assertEqual(only["root_url"], "https://jobs.ashbyhq.com/whatnot")


if __name__ == "__main__":
    unittest.main()
