#!/usr/bin/env python3
"""Check whether job listings are still open.

Reads a CSV of job links, opens each one and gives it one of four labels:

  open             the page shows this job and a way to apply
  closed           the page says applications are closed, or the deadline has passed
  broken           the link is malformed, or the page errors out
  couldn't verify  the page loaded but we can't tell (blocked by the site,
                   didn't render, or it isn't this job's page)

Every label comes with the evidence that produced it, so a person can check it.

Usage:
  python listing_check.py picks.csv                 # plain HTTP only, fast
  python listing_check.py picks.csv --browser       # HTTP first; if it can't tell,
                                                    # retry in headless Chrome
  python listing_check.py picks.csv --browser --headed   # same, with a visible browser
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

OPEN, CLOSED, BROKEN, UNKNOWN = "open", "closed", "broken", "couldn't verify"

# Phrases job boards use when a listing stops taking applications.
# Kept specific on purpose: a bare "closed" appears on plenty of open pages.
CLOSED_PHRASES = [
    "no longer accepting applications",      # LinkedIn, Instahyre
    "this job is no longer available",
    "this job has expired",
    "job has expired",
    "this job is closed",
    "this position has been filled",
    "position has been filled",
    "applications are closed",
    "applications have closed",
    "registrations closed",                  # Unstop
    "registration closed",
    "internship is no longer accepting",     # Internshala
    "this internship has expired",
    "no longer accepting responses",
    "job you are looking for is no longer",  # Naukri
    "this job is not available",
]

# Signs the site served a bot check or a login wall instead of the job.
BLOCK_PHRASES = [
    "just a moment",
    "checking your browser",
    "verify you are human",
    "are you a robot",
    "access denied",
    "enable javascript and cookies",
    "captcha",
    "sign in to view",
    "please log in to continue",
]
BLOCK_URL_HINTS = ["authwall", "/login", "/signin", "checkpoint", "/uas/"]

# Signs the job is open and can be applied to.
OPEN_PHRASES = [
    "easy apply",
    "apply now",
    "apply for this job",
    "apply on company site",
    "actively hiring",
    "already applied",
    "submit application",
    "i'm interested",
]

# URL paths that usually mean "general search page", not one job.
GENERIC_PATH_HINTS = ["/jobsearch", "/job-search", "/search", "/careers/search"]

# Query parameters that identify the job; empty means the link is malformed.
ID_PARAMS = ["id", "jobid", "job_id", "jid", "reqid", "requisitionid"]

TITLE_STOPWORDS = {
    "and", "the", "for", "with", "intern", "internship", "wfh", "part", "time",
    "full", "remote", "from", "home", "work", "winter", "summer",
}

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
# "APPLY BY 25 Dec' 26" (Internshala), "Application Deadline 9 Jul'25" (Unstop)
DEADLINE_RE = re.compile(
    r"(?:apply by|deadline)\D{0,25}?(\d{1,2})\s*([a-z]{3})[a-z]*\.?'?\s*,?\s*'?(\d{2,4})",
    re.I,
)


@dataclass
class Page:
    """What came back when we opened a link."""
    final_url: str = ""
    status: int | None = None
    text: str = ""
    title: str = ""
    error: str = ""


@dataclass
class Result:
    id: str
    company: str
    job_title: str
    url: str
    label: str
    reason: str
    evidence: str = ""
    final_url: str = ""
    http_status: int | None = None
    checked_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    method: str = "http"
    expected: str = ""


# ---------------------------------------------------------------- classify

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _clean(s: str, limit: int = 160) -> str:
    """One line of evidence: whitespace collapsed, length capped."""
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _apply_button(text: str) -> str | None:
    """A line that is just an Apply button label, e.g. 'Apply' or 'Apply now'.

    Matching whole lines avoids things like 'Apply filter' on search pages.
    """
    for line in text.splitlines():
        s = line.strip().lower()
        if s in ("apply", "apply now", "easy apply", "apply for this job", "apply on company website"):
            return line.strip()
    return None


def _snippet(text: str, phrase: str, width: int = 70) -> str:
    """The phrase with a little surrounding text, as evidence."""
    low = text.lower()
    i = low.find(phrase)
    if i < 0:
        return phrase
    start, end = max(0, i - width // 2), min(len(text), i + len(phrase) + width // 2)
    return ("..." if start else "") + re.sub(r"\s+", " ", text[start:end]).strip() + (
        "..." if end < len(text) else "")


def check_url_shape(url: str) -> tuple[str, str, str] | None:
    """Catch malformed links before opening them."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return BROKEN, "not a valid web link", url
    params = parse_qs(parsed.query, keep_blank_values=True)
    for name, values in params.items():
        if name.lower() in ID_PARAMS and all(not v.strip() for v in values):
            return BROKEN, f"the job id in the link is empty ({name}=)", url
    return None


def title_matches(job_title: str, page_text: str) -> tuple[bool, list[str]]:
    """Does the page mention most of the significant words in the job title?"""
    words = [w for w in re.findall(r"[a-z0-9+#.]+", job_title.lower())
             if len(w) >= 3 and w not in TITLE_STOPWORDS]
    if not words:
        return True, []
    page_words = set(re.findall(r"[a-z0-9+#.]+", page_text.lower()))
    missing = [w for w in words if w not in page_words]
    return len(missing) <= len(words) * 0.4, missing


def deadline_passed(text: str, today: date) -> tuple[bool | None, str]:
    """Look for an 'apply by' date. Returns (passed?, the matched text)."""
    m = DEADLINE_RE.search(text)
    if not m:
        return None, ""
    day, mon, year = int(m.group(1)), m.group(2).lower()[:3], int(m.group(3))
    if mon not in MONTHS:
        return None, ""
    if year < 100:
        year += 2000
    try:
        d = date(year, MONTHS[mon], day)
    except ValueError:
        return None, ""
    return d < today, re.sub(r"\s+", " ", m.group(0)).strip()


def classify(page: Page, job_title: str, today: date | None = None) -> tuple[str, str, str]:
    """Turn what we saw on the page into (label, reason, evidence).

    Order matters: hard failures first, then explicit 'closed' notices,
    then checks that the page is really this job, then signs it is open.
    """
    today = today or date.today()
    text = page.text or ""
    low = _norm(text)

    # 1. The page never loaded.
    if page.error:
        err = page.error.lower()
        if any(k in err for k in ("timeout", "timed out")):
            return UNKNOWN, "the page took too long to load", page.error[:120]
        return BROKEN, "the link didn't open", page.error[:120]

    # 2. The server answered with an error.
    if page.status in (404, 410):
        return CLOSED, f"the job page is gone (HTTP {page.status}), usually means it was taken down", page.final_url
    if page.status in (401, 403, 429, 999):
        hint = next((p for p in BLOCK_PHRASES if p in low), "")
        return UNKNOWN, f"the site blocked the check (HTTP {page.status})", hint or page.final_url
    if page.status and page.status >= 500:
        return UNKNOWN, f"the site had a server error (HTTP {page.status})", page.final_url

    # 3. A bot check or login wall instead of the job.
    if any(h in page.final_url.lower() for h in BLOCK_URL_HINTS):
        return UNKNOWN, "redirected to a login page", page.final_url
    if len(low) < 1500:
        hit = next((p for p in BLOCK_PHRASES if p in low), None)
        if hit:
            return UNKNOWN, "the site showed a bot check instead of the job", _snippet(text, hit)

    # 4. The page says it's closed.
    hit = next((p for p in CLOSED_PHRASES if p in low), None)
    if hit:
        return CLOSED, "the job page says it's closed", _snippet(text, hit)

    # 5. The apply-by date has passed.
    passed, raw = deadline_passed(text, today)
    if passed:
        return CLOSED, "the apply-by date has passed", raw

    # 6. Nothing usable rendered.
    if len(low) < 300:
        return UNKNOWN, "the page didn't show any job content (try --browser)", text[:120]

    # 7. The page isn't about this job (e.g. a general careers search).
    ok, missing = title_matches(job_title, page.title + " " + text)
    path = urlparse(page.final_url).path.lower()
    generic = any(path.rstrip("/").endswith(h) for h in GENERIC_PATH_HINTS)
    if generic and missing:
        return UNKNOWN, "landed on a general search page, not this job", \
            f"missing from page: {', '.join(missing)} | {page.final_url}"
    if not ok:
        return UNKNOWN, "the page doesn't mention this job", \
            f"missing from page: {', '.join(missing)} | {page.final_url}"

    # 8. Signs it's open.
    hit = next((p for p in OPEN_PHRASES if p in low), None)
    if hit:
        return OPEN, "job page with a way to apply", _snippet(text, hit)
    if passed is False:
        return OPEN, "the apply-by date is still ahead", raw
    button = _apply_button(text)
    if button:
        return OPEN, "job page with an Apply button", button

    # 9. Board-specific rule: LinkedIn hides Apply from logged-out visitors,
    #    but a live job page with no closed notice means the job is up.
    host = urlparse(page.final_url).netloc.lower()
    if host.endswith("linkedin.com") and "/jobs/view/" in path and page.status == 200:
        m = re.search(r"(over )?\d[\d,]* applicants", low)
        return OPEN, "LinkedIn job page with no closed notice (Apply is hidden when logged out)", \
            m.group(0) if m else page.final_url

    return UNKNOWN, "job page found, but no Apply button or closed notice", page.final_url


# ---------------------------------------------------------------- fetch

class _TextExtractor(HTMLParser):
    """Visible text and <title> from HTML, without external libraries."""
    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BREAKS:
            self.parts.append("\n")

    BREAKS = {"br", "p", "div", "li", "h1", "h2", "h3", "h4", "tr", "section",
              "button", "a", "label"}

    def handle_endtag(self, tag):
        if tag in self.BREAKS:
            self.parts.append("\n")
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"[ \t]+", " ", "".join(self.parts))


def html_to_text(html: str) -> tuple[str, str]:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        pass
    return p.title.strip(), p.text()


UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def fetch_http(url: str, timeout: float = 20, retry_wait: float = 5) -> Page:
    import requests
    headers = {"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"}
    try:
        r = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        if r.status_code == 429 and retry_wait:  # rate limited: wait once, then try again
            time.sleep(retry_wait)
            r = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    except requests.Timeout as e:
        return Page(final_url=url, error=f"timeout: {e}")
    except requests.RequestException as e:
        return Page(final_url=url, error=f"{type(e).__name__}: {e}")
    title, text = html_to_text(r.text)
    return Page(final_url=r.url, status=r.status_code, text=text, title=title)


class BrowserFetcher:
    """Opens pages in headless Chrome so JavaScript-rendered job boards show their content."""

    def __init__(self, headed: bool = False, timeout_ms: int = 30000) -> None:
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=not headed)
        self._ctx = self._browser.new_context(user_agent=UA, locale="en-IN",
                                              viewport={"width": 1280, "height": 900})
        self.timeout_ms = timeout_ms

    def fetch(self, url: str) -> Page:
        page = self._ctx.new_page()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass  # busy pages never go idle; what's there is enough
            page.wait_for_timeout(1500)
            text = page.inner_text("body") if page.query_selector("body") else ""
            return Page(final_url=page.url, status=resp.status if resp else None,
                        text=text, title=page.title())
        except Exception as e:
            msg = str(e).splitlines()[0]
            return Page(final_url=url, error=msg)
        finally:
            page.close()

    def close(self) -> None:
        self._browser.close()
        self._pw.stop()


# ---------------------------------------------------------------- run

COLORS = {OPEN: "\033[32m", CLOSED: "\033[31m", BROKEN: "\033[35m", UNKNOWN: "\033[33m"}
RESET, DIM, BOLD = "\033[0m", "\033[2m", "\033[1m"


def paint(label: str, s: str, on: bool) -> str:
    return f"{COLORS[label]}{s}{RESET}" if on else s


def check_one(row: dict, fetch, today: date, method: str = "http") -> Result:
    url = (row.get("url") or "").strip()
    base = dict(id=row.get("id", ""), company=row.get("company", ""),
                job_title=row.get("title", ""), url=url,
                expected=(row.get("expected") or "").strip().lower())
    shape = check_url_shape(url)
    if shape:
        label, reason, evidence = shape
        return Result(**base, label=label, reason=reason, evidence=evidence, final_url=url,
                      method="link check")
    page = fetch(url)
    label, reason, evidence = classify(page, base["job_title"], today)
    return Result(**base, label=label, reason=reason, evidence=_clean(evidence),
                  final_url=page.final_url, http_status=page.status, method=method)


def print_row(i: int, n: int, r: Result, color: bool) -> None:
    name = f"{r.company} · {r.job_title}"
    name = name if len(name) <= 52 else name[:51] + "…"
    tag = paint(r.label, f"{r.label.upper():<16}", color)
    via = " (browser)" if r.method == "browser" else ""
    print(f"[{i:>2}/{n}] {name:<53} {tag} {r.reason}{via}", flush=True)
    if r.evidence:
        ev = r.evidence if len(r.evidence) <= 110 else r.evidence[:109] + "…"
        print(f"        {DIM if color else ''}↳ {ev}{RESET if color else ''}", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check whether job listings are still open.")
    ap.add_argument("csv", help="CSV with columns: id, company, title, url (optional: expected)")
    ap.add_argument("--browser", action="store_true", help="render pages in headless Chrome")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--workers", type=int, default=6, help="parallel requests in HTTP mode")
    ap.add_argument("--out", default="results", help="output file prefix (writes .csv and .json)")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args(argv)

    color = sys.stdout.isatty() and not args.no_color
    with open(args.csv, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("url") or "").strip()]
    if not rows:
        print("No rows with a url in", args.csv)
        return 1

    today = date.today()
    mode = "browser" if args.browser else "http"
    print(f"{BOLD if color else ''}Checking {len(rows)} job links ({mode} mode){RESET if color else ''}\n")
    started = time.time()
    results: list[Result] = []

    # Pass 1: plain HTTP, in parallel.
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        results = list(pool.map(lambda row: check_one(row, fetch_http, today), rows))

    # Pass 2: open the ones HTTP couldn't decide in a real (headless) browser.
    if args.browser:
        retry = [i for i, r in enumerate(results) if r.label == UNKNOWN]
        if retry:
            print(f"{len(rows) - len(retry)} decided over HTTP; "
                  f"opening {len(retry)} in a browser...\n", flush=True)
            fetcher = BrowserFetcher(headed=args.headed)
            try:
                for i in retry:
                    r = check_one(rows[i], fetcher.fetch, today, method="browser")
                    if r.label != UNKNOWN:
                        results[i] = r
                    else:  # keep HTTP's reason, and say the browser couldn't tell either
                        old = results[i]
                        old.reason = old.reason.replace(" (try --browser)", "") + \
                            "; the browser couldn't tell either"
            finally:
                fetcher.close()

    for i, r in enumerate(results, 1):
        print_row(i, len(rows), r, color)

    # Summary
    counts = {lbl: sum(r.label == lbl for r in results) for lbl in (OPEN, CLOSED, BROKEN, UNKNOWN)}
    print(f"\n{BOLD if color else ''}Summary{RESET if color else ''} "
          f"({time.time() - started:.0f}s): " + ", ".join(
              paint(k, f"{v} {k}", color) for k, v in counts.items()))
    not_usable = [r for r in results if r.label != OPEN]
    if not_usable:
        print("Can't be applied to right now:")
        for r in not_usable:
            print(f"  - {r.company}: {r.job_title} ({r.label}: {r.reason})")

    with_expected = [r for r in results if r.expected]
    if with_expected:
        same = [r for r in with_expected if r.expected == r.label]
        diff = [r for r in with_expected if r.expected != r.label]
        print(f"\nCompared with the manual check: {len(same)}/{len(with_expected)} match")
        for r in diff:
            print(f"  ≠ {r.company}: manual said {r.expected}, now {r.label} ({r.reason})")

    fields = list(asdict(results[0]).keys())
    with open(f"{args.out}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(asdict(r) for r in results)
    with open(f"{args.out}.json", "w", encoding="utf-8") as f:
        json.dump([asdict(r) for r in results], f, indent=2, ensure_ascii=False)
    print(f"\nSaved {args.out}.csv and {args.out}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
