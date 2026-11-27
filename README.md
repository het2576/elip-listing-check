# Elip listing check

A small prototype of the "listing check" from my Elip write-up. It opens each job's
Apply link and says whether the job can still be applied to, with the evidence it used.

| Label | Meaning | Example from my picks |
| --- | --- | --- |
| open | Page shows this job and a way to apply | Internshala page with "Apply now" and a future apply-by date |
| closed | Page says it's closed, the deadline passed, or the page is gone (404) | Instahyre: "This job is no longer accepting applications" |
| broken | Link is malformed or won't open | Naukri apply link with an empty `id=` |
| couldn't verify | Site blocked the check, page didn't render, or it isn't this job's page | Accenture link that lands on their general job search |

## Setup (about 2 minutes)

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium        # only for --browser
```

## Run

```bash
python listing_check.py picks.csv              # plain HTTP, ~5 seconds
python listing_check.py picks.csv --browser    # HTTP first, then a headless browser
                                               # for pages that need JavaScript (~1 min)
python -m unittest discover tests              # 26 tests
```

`picks.csv` has my 29 Elip picks from 23–26 Nov, with an `expected` column holding what I
found by hand on 27 Nov. The script prints which ones still match and which changed.
Results are saved to `results.csv` and `results.json`.

## How it decides

Checks run in this order, and the first one that applies wins:

1. Link shape: an empty job id in the URL means broken, without opening it.
2. Page didn't load: connection error means broken; a timeout means couldn't verify.
3. HTTP status: 404/410 means closed (job taken down); 401/403/429 means the site blocked us.
4. Bot check or login wall instead of the job: couldn't verify.
5. A "closed" notice on the page, using phrases each board actually uses: closed.
6. An apply-by date in the past: closed.
7. The page doesn't mention the job title, or it's a general search page: couldn't verify.
8. An Apply button, "Actively hiring" or a future apply-by date: open.
9. LinkedIn only: logged-out visitors don't see Apply, so a live job page with no closed notice counts as open.

"Couldn't verify" is deliberate. If the script can't tell, it says so rather than guessing.

## What I found running it (27 Nov, from a cloud machine)

- It caught the 3 closed Instahyre jobs (yellow.ai, Salesforce, Cisco), the broken Mastercard
  link, and the Accenture search page.
- It found one I'd marked open by hand that has **since closed**: Diffzene on Internshala now
  says "Applications are closed for this internship".
- LinkedIn's Udyaibase page returned 404 (taken down) on the first run; on later runs LinkedIn
  rate-limited the machine.
- Indeed, Naukri and Google blocked or served a different page to the cloud machine, so those
  came back "couldn't verify". Results from a normal laptop connection should be better.

## Limits

- It reads page text, so a board that changes its wording needs its phrase list updated.
- Some sites block automated visits. In production this needs caching, polite rate limits,
  and partner feeds where a board offers one.
- It checks whether a job is open, not whether the candidate is eligible. That's the next piece.
