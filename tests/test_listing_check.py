"""Tests for listing_check.

The page texts below are short stand-ins for what each job board showed on
27 Nov 2026 (closed notices, apply-by dates, bot checks). Run with:

    python -m unittest discover tests
"""

import csv
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import listing_check as lc  # noqa: E402

TODAY = date(2026, 11, 27)
FILLER = " ".join(["Company overview, responsibilities, perks and skills."] * 12)


def page(text, status=200, url="https://example.com/job/1", title="", error=""):
    return lc.Page(final_url=url, status=status, text=text, title=title, error=error)


class ClassifyTests(unittest.TestCase):

    def label(self, p, job_title):
        return lc.classify(p, job_title, TODAY)[0]

    # closed
    def test_instahyre_closed(self):
        p = page("SDE Intern\nyellow.ai\nThis job is no longer accepting applications\n" + FILLER)
        self.assertEqual(self.label(p, "SDE Intern"), lc.CLOSED)

    def test_linkedin_closed_even_with_easy_apply_on_other_jobs(self):
        p = page("Software Engineer Intern\nUdyaibase\nNo longer accepting applications\n"
                 "Similar jobs\nBackend Intern Easy Apply\n" + FILLER)
        self.assertEqual(self.label(p, "Software Engineer Intern"), lc.CLOSED)

    def test_deadline_passed(self):
        p = page("Web Development internship\nAPPLY BY\n9 Jul' 25\nApply now\n" + FILLER)
        label, reason, evidence = lc.classify(p, "Web Development Internship", TODAY)
        self.assertEqual(label, lc.CLOSED)
        self.assertIn("9 Jul", evidence)

    # open
    def test_internshala_open_with_future_deadline(self):
        p = page("Agentic AI work from home internship\nSwitchYourVendor\nAPPLY BY\n25 Dec' 26\n"
                 "Posted 1 day ago\nApply now\n" + FILLER)
        self.assertEqual(self.label(p, "Agentic AI - Internship (WFH)"), lc.OPEN)

    def test_wellfound_open(self):
        p = page("Full Stack Developer Intern\nTimbre\nActively Hiring\nPOSTED 4 WEEKS AGO\nApply\n"
                 + FILLER)
        self.assertEqual(self.label(p, "Full Stack Developer Intern"), lc.OPEN)

    def test_already_applied_counts_as_open(self):
        p = page("AI Full Stack Developer work from home internship\nAlready applied\n" + FILLER)
        self.assertEqual(self.label(p, "AI Full Stack Developer - Internship (WFH)"), lc.OPEN)

    # broken
    def test_empty_job_id_is_broken_without_fetching(self):
        url = ("https://www.naukri.com/cloudgateway-apply/apply-services/v0/apply/"
               "saveCompanyApply?id=&file=161026501475&logstr=srprestapi")
        label, reason, _ = lc.check_url_shape(url)
        self.assertEqual(label, lc.BROKEN)
        self.assertIn("id", reason)

    def test_normal_url_passes_shape_check(self):
        self.assertIsNone(lc.check_url_shape("https://wellfound.com/jobs/4897602-full-stack"))

    def test_404_means_taken_down(self):
        self.assertEqual(self.label(page("Not found", status=404), "SDE Intern"), lc.CLOSED)

    def test_apply_filter_on_search_page_is_not_an_apply_button(self):
        text = ("Search jobs\nData Science Associate\nNo results found\nApply filter\n" + FILLER)
        p = page(text, url="https://www.accenture.com/in-en/careers/jobsearch")
        self.assertEqual(self.label(p, "Global Network Data Science Associate"), lc.UNKNOWN)

    def test_standalone_apply_button(self):
        p = page("AI Engineering Intern (Agentic Workflows)\niion\nIndia\nApply\n" + FILLER)
        self.assertEqual(self.label(p, "AI Engineering Intern (Agentic Workflows)"), lc.OPEN)

    def test_linkedin_logged_out_without_apply_button(self):
        p = page("Software Engineer - Winter Intern\nRubrik\n6 days ago\nOver 200 applicants\n"
                 "Sign in\n" + FILLER,
                 url="https://www.linkedin.com/jobs/view/software-engineer-winter-intern-4492789475/")
        label, reason, evidence = lc.classify(p, "Software Engineer - Winter Intern", TODAY)
        self.assertEqual(label, lc.OPEN)
        self.assertIn("200 applicants", evidence)

    def test_connection_error_is_broken(self):
        p = page("", status=None, error="net::ERR_NAME_NOT_RESOLVED")
        self.assertEqual(self.label(p, "SDE Intern"), lc.BROKEN)

    # couldn't verify
    def test_cloudflare_challenge(self):
        p = page("Just a moment...\nVerify you are human", status=403)
        label, reason, _ = lc.classify(p, "SDE Intern", TODAY)
        self.assertEqual(label, lc.UNKNOWN)
        self.assertIn("blocked", reason)

    def test_challenge_page_with_200(self):
        p = page("Just a moment... Checking your browser before accessing", status=200)
        self.assertEqual(self.label(p, "SDE Intern"), lc.UNKNOWN)

    def test_linkedin_rate_limit(self):
        self.assertEqual(self.label(page("", status=429), "Software Engineer Intern"), lc.UNKNOWN)

    def test_timeout_is_not_broken(self):
        p = page("", status=None, error="Timeout 30000ms exceeded")
        self.assertEqual(self.label(p, "SDE Intern"), lc.UNKNOWN)

    def test_general_search_page(self):
        text = ("Search jobs at Accenture\n10000 Results\nCustom Software Engineer\nAhmedabad\n"
                "AI / ML Engineer\nFull Stack Engineer\nArtificial Intelligence (AI) & Data Science\n"
                + FILLER)
        p = page(text, url="https://www.accenture.com/in-en/careers/jobsearch")
        label, reason, _ = lc.classify(
            p, "S&C Global Network - AI - Hi Tech - Data Science Associate", TODAY)
        self.assertEqual(label, lc.UNKNOWN)
        self.assertIn("search page", reason)

    def test_no_apply_and_no_closed_notice(self):
        p = page("Software Engineer Internship\nVisa Inc.\nEligibility\nUndergraduate\n"
                 "Read More\nRefer now\n" + FILLER)
        self.assertEqual(self.label(p, "Software Engineer Internship"), lc.UNKNOWN)

    def test_empty_shell_page(self):
        self.assertEqual(self.label(page("Loading..."), "SDE Intern"), lc.UNKNOWN)


class HelperTests(unittest.TestCase):

    def test_title_match_ignores_filler_words(self):
        ok, _ = lc.title_matches("Full Stack Development - Internship (WFH)",
                                 "Full Stack Development work from home internship")
        self.assertTrue(ok)

    def test_title_mismatch(self):
        ok, missing = lc.title_matches("Data Science Associate", "Custom Software Engineer")
        self.assertFalse(ok)
        self.assertIn("science", missing)

    def test_deadline_formats(self):
        self.assertEqual(lc.deadline_passed("APPLY BY 25 Dec' 26", TODAY)[0], False)
        self.assertEqual(lc.deadline_passed("Application Deadline 9 Jul'25, 01:22 PM", TODAY)[0],
                         True)
        self.assertIsNone(lc.deadline_passed("Posted 2 days ago", TODAY)[0])

    def test_html_to_text_skips_scripts(self):
        title, text = lc.html_to_text(
            "<html><head><title>Job</title><script>var a='apply now'</script></head>"
            "<body><h1>SDE Intern</h1><p>No longer accepting applications</p></body></html>")
        self.assertEqual(title, "Job")
        self.assertIn("No longer accepting", text)
        self.assertNotIn("var a", text)


# ---------------------------------------------------------------- end to end

PAGES = {
    "/open": (200, "<title>Full Stack Developer Intern</title><h1>Full Stack Developer Intern"
                   "</h1><p>Actively Hiring</p><button>Apply now</button><p>" + FILLER + "</p>"),
    "/closed": (200, "<h1>SDE Intern</h1><p>This job is no longer accepting applications</p>"
                     "<p>" + FILLER + "</p>"),
    "/blocked": (403, "<title>Just a moment...</title><p>Verify you are human</p>"),
    "/careers/jobsearch": (200, "<h1>Search jobs</h1><p>Custom Software Engineer</p>"
                                "<button>Apply filter</button><p>" + FILLER + "</p>"),
    "/js-only": (200, "<div id=root></div><script>document.getElementById('root').innerHTML="
                      "'<h1>Backend Intern</h1><p>No longer accepting applications</p>"
                      + FILLER.replace("'", "") + "'</script>"),
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = PAGES.get(self.path.split("?")[0], (404, "<h1>Not found</h1>"))
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<html><body>{body}</body></html>".encode())

    def log_message(self, *a):
        pass


class EndToEndTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()
        cls.csv = os.path.join(cls.tmp, "picks.csv")
        rows = [
            ("1", "Timbre", "Full Stack Developer Intern", "/open", "open"),
            ("2", "yellow.ai", "SDE Intern", "/closed", "closed"),
            ("3", "Salesforce", "Software Engineering AMTS", "/blocked", "couldn't verify"),
            ("4", "Accenture", "Data Science Associate", "/careers/jobsearch", "couldn't verify"),
            ("5", "Gone", "SDE Intern", "/missing", "closed"),
            ("6", "Mastercard", "Software Engineer II", "/apply?id=&file=1", "broken"),
        ]
        with open(cls.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "company", "title", "url", "expected"])
            for r in rows:
                w.writerow([r[0], r[1], r[2], cls.base + r[3], r[4]])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def run_cli(self, *extra):
        out = os.path.join(self.tmp, "results" + "-".join(extra))
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "listing_check.py"), self.csv,
             "--out", out, "--no-color", *extra],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out + ".csv", newline="") as f:
            return {r["company"]: r["label"] for r in csv.DictReader(f)}, proc.stdout

    def test_http_mode(self):
        labels, stdout = self.run_cli()
        self.assertEqual(labels, {
            "Timbre": "open", "yellow.ai": "closed", "Salesforce": "couldn't verify",
            "Accenture": "couldn't verify", "Gone": "closed", "Mastercard": "broken"})
        self.assertIn("6/6 match", stdout)

    def test_browser_mode_renders_javascript(self):
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed")
        # A page whose content only appears after JavaScript runs.
        with open(self.csv, "a", newline="") as f:
            csv.writer(f).writerow(["7", "JSBoard", "Backend Intern", self.base + "/js-only", "closed"])
        try:
            labels, _ = self.run_cli("--browser")
            self.assertEqual(labels["JSBoard"], "closed")
            self.assertEqual(labels["yellow.ai"], "closed")
            labels_http, _ = self.run_cli()
            self.assertEqual(labels_http["JSBoard"], "couldn't verify")
        finally:
            with open(self.csv) as f:
                lines = f.readlines()[:-1]
            with open(self.csv, "w") as f:
                f.writelines(lines)


if __name__ == "__main__":
    unittest.main()
