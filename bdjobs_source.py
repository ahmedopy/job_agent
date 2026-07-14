"""
bdjobs_source.py — bdjobs.com job search + apply-tab opener.

Two-stage funnel, mirrors linkedin_handler.py's CDP-attach pattern but
never opens more than MAX_TABS_PER_SESSION tabs, regardless of how many
jobs loosely match:

    search results (pages 1–SEARCH_PAGES, titles only)
        -> Stage 1: is_good_match() on titles         (cheap, cv_brain.py)
        -> Stage 2: fetch_job_details() full text      (bdjobs details page)
        -> Stage 3: score_job_match() 0-100             (cv_brain.py, Gemini)
        -> rank all candidates by score, descending
        -> Stage 4: open top MAX_TABS_PER_SESSION only, at /h/apply-online/{id}

No login, no submit automation — bdjobs search + details pages work fully
in guest mode; only the apply-online page needs you logged in, and this
agent stops right there for you to fill in expected salary and click Apply.

Usage:
    python bdjobs_source.py                      # run the real pipeline
    python bdjobs_source.py --inspect "query"     # selector-discovery mode (debugging only)
"""

import asyncio
import random
import sys
import os
import re
import json
import threading
from urllib.parse import quote
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
from dotenv import load_dotenv

from cv_brain import get_search_queries, is_good_match, flush_match_queue, score_job_match, rewrite_queries_for_bdjobs, load_user_profile
from search_memory import save_search_result
from input_utils import wait_for_enter_with_timeout

load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)

CHROME_PORT = os.getenv('CHROME_DEBUG_PORT', '9222')
SEEN_JOBS_BDJOBS_FILE = os.path.join(os.getcwd(), 'seen_jobs_bdjobs.json')
# bdjobs listings typically stay live ~30 days, but this pool is small per
# title (~50 results) with slow turnover, so marking everything "seen"
# forever means Stage 1 sees 0 new candidates run after run. Expiring
# entries lets a still-live listing resurface and get re-scored — it's not
# re-applied-to (score_job_match / apply-tab logic is unaffected by this),
# just re-evaluated in case scoring criteria (profile, strategy) changed.
SEEN_JOBS_EXPIRY_DAYS = int(os.getenv('BDJOBS_SEEN_EXPIRY_DAYS', '14'))
MIN_SCORE_TO_OPEN_TAB = 40   # only open a tab for genuinely good matches — a bad session opens 0 tabs, not "the least-bad option"

SOURCE_NAME = 'bdjobs'

BDJOBS_EMAIL = os.getenv('BDJOBS_EMAIL')
# No BDJOBS_PASSWORD — bdjobs logs in via a one-time code sent to your
# email/phone (confirmed via --inspect-login), not a static password.
# There's nothing to automate for that step; see login_bdjobs() below.

# The "Create Account" link on bdjobs points to .../signin?tp=signup, which
# strongly implies the same path WITHOUT that query param is the real
# sign-in page (a proper URL, not just a JS modal on the search page).
# Confirm exact form field selectors with --inspect-login before relying on this.
BDJOBS_SIGNIN_URL = "https://mybdjobs.bdjobs.com/jobseeker-panel/signin?lang=en"
BDJOBS_ACCOUNT_HOME_URL = "https://mybdjobs.bdjobs.com/jobseeker-panel/jobseeker-home?lang=en"


def build_search_url(query):
    return f"https://bdjobs.com/h/jobs?txtsearch={quote(query)}&expRange=&qOT=0&hidJobSearch=jobsearch&lang=en"


def build_details_url(job_id):
    return f"https://bdjobs.com/h/details/{job_id}?ln=1"


def build_apply_url(job_id):
    # Confirmed: apply-online uses the exact same numeric id as the details page
    # (e.g. /h/details/1496520 -> /h/apply-online/1496520)
    return f"https://bdjobs.com/h/apply-online/{job_id}"


# ─────────────────────────────────────────────────────────────────────────
# Seen-jobs dedup (kept separate from LinkedIn's seen_jobs.json — different
# domain, different id space)
# ─────────────────────────────────────────────────────────────────────────

def load_seen_jobs():
    """Returns {job_id: date_first_seen} for entries within SEEN_JOBS_EXPIRY_DAYS.
    Entries older than that are dropped so a still-live listing can resurface
    as "new" and get re-evaluated by Stage 1 instead of being suppressed forever.

    Backward-compatible with the old flat-list format (no dates) — those
    entries have no known age, so they're treated as already expired and
    dropped on first load, letting the whole pool refresh once cleanly.
    """
    if not os.path.exists(SEEN_JOBS_BDJOBS_FILE):
        return {}

    with open(SEEN_JOBS_BDJOBS_FILE, 'r') as f:
        raw = json.load(f)

    if isinstance(raw, list):
        # Old format, no timestamps — nothing to check age against, so don't
        # keep them around indefinitely; let them re-enter as new this run.
        return {}

    cutoff = datetime.now() - timedelta(days=SEEN_JOBS_EXPIRY_DAYS)
    fresh = {}
    for job_id, date_str in raw.items():
        try:
            seen_date = datetime.strptime(date_str, '%d/%m/%Y')
        except (ValueError, TypeError):
            continue  # malformed entry — drop rather than keep forever
        if seen_date >= cutoff:
            fresh[job_id] = date_str
    return fresh


def save_seen_jobs(seen_jobs):
    with open(SEEN_JOBS_BDJOBS_FILE, 'w') as f:
        json.dump(seen_jobs, f, indent=2)


async def human_delay(min_sec=1, max_sec=3):
    await asyncio.sleep(random.uniform(min_sec, max_sec))


# ─────────────────────────────────────────────────────────────────────────
# Bounded wait-for-Enter — main.py now runs the whole LinkedIn+bdjobs search
# in a background thread specifically so a plain input() here can't freeze
# run_agent()'s 30-minute email check on the main thread. This adds a second,
# independent safety net: even within that background thread, a forgotten
# OTP prompt shouldn't block forever — after LOGIN_WAIT_TIMEOUT_SECONDS with
# no response, we give up on bdjobs for this cycle instead of hanging.
#
# The implementation itself now lives in input_utils.py and is shared by
# every prompt in the pipeline (notifier, confirmation_sender,
# calendar_handler, linkedin_handler) instead of being redefined per file.
# ─────────────────────────────────────────────────────────────────────────

LOGIN_WAIT_TIMEOUT_SECONDS = 300  # 5 minutes — enough time to find/type an OTP


# ─────────────────────────────────────────────────────────────────────────
# Login — your applications need to go out under your account, since your
# tailored CV is uploaded there. Anonymous browsing was only ever fine for
# search/details; the apply-online page needs a real session.
# ─────────────────────────────────────────────────────────────────────────

async def is_logged_in(page):
    """Visit the account home page. If bdjobs bounces us to sign-in, we're
    logged out — much more reliable than guessing at a logged-in-only DOM
    element we haven't seen yet."""
    await page.goto(BDJOBS_ACCOUNT_HOME_URL)
    await page.wait_for_load_state('domcontentloaded')
    await asyncio.sleep(2)
    return 'signin' not in page.url.lower() and 'login' not in page.url.lower()


async def login_bdjobs(page):
    """Log into bdjobs.

    Confirmed via --inspect-login: this is OTP-based, not password-based.
      Step 1: username/email/mobile field -> "Continue" -> triggers bdjobs
              to send a one-time code to your email/phone.
      Step 2: a 6-digit code field with a 30-second timer -> you enter it
              and click Continue yourself. That part is NOT automated —
              reading a time-sensitive OTP off your phone/email is real
              account-auth automation, not just form-filling, so this agent
              stops at "code has been sent" and waits for you.
    """
    print("🔐 [bdjobs] Starting login — filling email and requesting a one-time code...")
    await page.goto(BDJOBS_SIGNIN_URL)
    await page.wait_for_load_state('domcontentloaded')
    await human_delay(1, 2)

    try:
        await page.fill('input[placeholder="Type username email or mobile no"]', BDJOBS_EMAIL)
        await human_delay(0.5, 1.5)
        await page.click('button:has-text("Continue")')
        await human_delay(2, 3)
    except Exception as e:
        print(f"⚠️  [bdjobs] Could not complete step 1 (email/Continue): {e}")
        return False

    print("\n📩 A one-time code should now be on its way to your email/phone.")
    print("   Enter it in the browser window and click Continue there.")
    pressed = wait_for_enter_with_timeout(
        "   Press Enter here once you're logged in to continue... "
    )
    if not pressed:
        print(f"\n⌛ [bdjobs] No response within {LOGIN_WAIT_TIMEOUT_SECONDS // 60} minutes — "
              f"giving up on bdjobs login this session (will retry next scheduled run).")
        return False

    return await is_logged_in(page)


async def ensure_logged_in(page):
    """Check login state, and if logged out, walk through login — which
    itself fills your email automatically then waits for you to enter the
    OTP bdjobs sends you. This never silently proceeds as a guest, since
    that would open apply tabs missing your uploaded CV."""
    if await is_logged_in(page):
        print("✅ [bdjobs] Already logged in.")
        return True

    if BDJOBS_EMAIL:
        if await login_bdjobs(page):
            print("✅ [bdjobs] Logged in successfully!")
            return True
        print("⚠️  [bdjobs] Login flow didn't complete.")
    else:
        print("\n👉 BDJOBS_EMAIL not set — please log into bdjobs manually in the open Chrome window.")
        pressed = wait_for_enter_with_timeout(
            "   Press Enter once you're logged in to continue... "
        )
        if not pressed:
            print(f"\n⌛ [bdjobs] No response within {LOGIN_WAIT_TIMEOUT_SECONDS // 60} minutes — "
                  f"giving up on bdjobs this session (will retry next scheduled run).")
            return False

    return await is_logged_in(page)


# ─────────────────────────────────────────────────────────────────────────
# Stage 1 — search results page -> list of {title, company, job_id, link}
# ─────────────────────────────────────────────────────────────────────────

SEARCH_PAGES = 3  # how many result pages to scrape per query (pages 1 through N)

_SCRAPE_JS = """() => {
    const results = [];
    const anchors = Array.from(document.querySelectorAll('a[href*="/h/details/"]'));

    anchors.forEach(a => {
        try {
            const titleEl = a.querySelector('p[data-testid="job-title"]');
            const title = titleEl ? titleEl.innerText.trim() : '';
            if (!title) return;

            // Company is the next sibling <p class="font-bold..."> after the title element
            let company = 'Unknown Company';
            if (titleEl && titleEl.nextElementSibling) {
                company = titleEl.nextElementSibling.innerText.trim();
            }

            // Fallback: parse the anchor's full innerText positionally —
            // it reliably comes back as Title / Company / Location / Experience / Deadline
            const lines = a.innerText.split('\\n').map(l => l.trim()).filter(Boolean);

            const match = a.href.match(/\\/h\\/details\\/(\\d+)/);
            const job_id = match ? match[1] : null;
            if (!job_id) return;

            results.push({
                title,
                company,
                raw_lines: lines,
                href: a.href,
                job_id
            });
        } catch (e) {}
    });

    return results;
}"""


async def _collect_page_jobs(page):
    """Scrape job cards from whatever page is currently loaded.
    Polls until Angular hydrates the job cards (up to ~12 s)."""
    for _ in range(6):
        count = await page.locator('a[href*="/h/details/"]').count()
        if count > 0:
            break
        await asyncio.sleep(2)

    return await page.evaluate(_SCRAPE_JS)


async def _click_next_page(page):
    """Click the Next / › pagination button and wait for new cards to load.

    bdjobs is an Angular SPA — the URL never changes between pages; the
    router swaps the card list in-place when you click Next. We therefore
    cannot use goto() for pages 2+; we must click the button.

    Strategy:
      1. Record the job_id of the first visible card before clicking.
      2. Click the Next button (tried by aria-label, then by text content).
      3. Poll until the first card's job_id changes — that confirms Angular
         has rendered a genuinely new page, not just re-rendered the same one.
      4. Return True on success, False if no Next button exists (last page)
         or the page didn't change within the timeout.
    """
    # Grab first card's job_id before clicking so we can detect a real page change.
    first_id_before = await page.evaluate("""() => {
        const a = document.querySelector('a[href*="/h/details/"]');
        if (!a) return null;
        const m = a.href.match(/\\/h\\/details\\/(\\d+)/);
        return m ? m[1] : null;
    }""")

    # Try several selectors for the Next button — bdjobs may render it as
    # an <a>, <button>, or a <li> with aria-label. Order: most specific first.
    NEXT_SELECTORS = [
        'a[aria-label="Next"]',
        'button[aria-label="Next"]',
        'li[aria-label="Next"] a',
        'a:has-text("›")',
        'a:has-text("Next")',
        'button:has-text("Next")',
        'li.page-item:not(.disabled) a[aria-label="next page"]',
    ]

    clicked = False
    for sel in NEXT_SELECTORS:
        try:
            btn = page.locator(sel).first
            if await btn.count() == 0:
                continue
            # Make sure it's not disabled (bdjobs often wraps last-page Next in a
            # disabled <li> rather than removing it entirely).
            is_disabled = await btn.evaluate(
                "el => el.closest('li')?.classList.contains('disabled') || el.hasAttribute('disabled')"
            )
            if is_disabled:
                return False  # we're already on the last page
            await btn.scroll_into_view_if_needed()
            await btn.click()
            clicked = True
            break
        except Exception:
            continue

    if not clicked:
        return False  # no Next button found → last page

    # Wait for Angular to swap in new cards (up to 15 s).
    for _ in range(15):
        await asyncio.sleep(1)
        first_id_after = await page.evaluate("""() => {
            const a = document.querySelector('a[href*="/h/details/"]');
            if (!a) return null;
            const m = a.href.match(/\\/h\\/details\\/(\\d+)/);
            return m ? m[1] : null;
        }""")
        if first_id_after and first_id_after != first_id_before:
            return True  # new page loaded

    return False  # page didn't change — treat as last page


async def search_bdjobs(page, job_title):
    """Scrape up to SEARCH_PAGES pages of bdjobs search results for one query.

    bdjobs is an Angular SPA: the URL stays identical across all pages —
    pagination is driven by clicking the Next button, not by changing the URL.
    We load page 1 via goto(), then click Next for pages 2–SEARCH_PAGES.

    Results are deduped by job_id across all pages so any accidental
    re-render of the same page never inflates counts. Stops early when
    Next is absent/disabled or the page content didn't change after clicking.

    Note: bdjobs' search URL only takes a free-text query (qOT/txtsearch) —
    there's no confirmed location query param the way LinkedIn has f_WT/location,
    and bdjobs listings are overwhelmingly Bangladesh/Dhaka-based anyway, so
    location from the (role, location) query pairs is not applied here."""
    print(f"\n🔍 [bdjobs] Searching: '{job_title}' (up to {SEARCH_PAGES} pages)...")

    url = build_search_url(job_title)
    await page.goto(url)
    try:
        await page.wait_for_load_state('networkidle', timeout=15000)
    except Exception:
        pass

    # Accumulate all raw hits across pages; dedup by job_id so cross-page
    # overlaps or accidental same-page re-scrapes don't inflate counts.
    all_jobs: dict[str, dict] = {}

    for pg_num in range(1, SEARCH_PAGES + 1):
        raw = await _collect_page_jobs(page)

        new_this_page = 0
        for j in raw:
            jid = j.get('job_id')
            if jid and jid not in all_jobs:
                all_jobs[jid] = j
                new_this_page += 1

        print(f"   Page {pg_num}: {new_this_page} new listing(s) (running total: {len(all_jobs)})")

        if pg_num == SEARCH_PAGES:
            break  # reached the page limit — don't bother clicking Next

        # Try to advance to the next page by clicking the Next button.
        await human_delay(1, 2)  # brief pause before clicking — looks human, gives Angular time
        advanced = await _click_next_page(page)
        if not advanced:
            print(f"   ↳ No Next button or last page reached after page {pg_num} — stopping early.")
            break

        await human_delay(1, 2)  # let Angular finish rendering before we scrape

    parsed_jobs = []
    today_str = datetime.now().strftime('%d/%m/%Y %H:%M')
    for j in all_jobs.values():
        lines = j.get('raw_lines', [])
        parsed_jobs.append({
            'title': j['title'],
            'company': j['company'],
            'location': lines[2] if len(lines) > 2 else 'Unknown Location',
            'experience': lines[3] if len(lines) > 3 else '',
            'deadline': lines[4] if len(lines) > 4 else '',
            'job_id': j['job_id'],
            'link': j['href'],
            'searched_for': job_title,
            'found_at': today_str,
        })

    print(f"   Total across all pages: {len(parsed_jobs)} listings")
    return parsed_jobs


# ─────────────────────────────────────────────────────────────────────────
# Stage 2 — details page -> full description text
# ─────────────────────────────────────────────────────────────────────────

async def fetch_job_details(page, job_id):
    """Fetch the full visible text of a job's details page. Uses innerText
    (not raw HTML) since the description sits behind Angular's generated
    class names, but the visible text itself is stable and readable."""
    url = build_details_url(job_id)
    await page.goto(url)
    await page.wait_for_load_state('domcontentloaded')
    await asyncio.sleep(2)

    body_text = await page.evaluate("() => document.body.innerText")
    return body_text


# ─────────────────────────────────────────────────────────────────────────
# Stage 4 — open apply-online tabs for the winners only
# ─────────────────────────────────────────────────────────────────────────

async def open_apply_tab(context, job):
    try:
        # Open details page first so the user can read the description
        # and decide on expected salary before filling the apply form
        details_url = job.get('details_url', f"https://bdjobs.com/h/details/{job['job_id']}")
        details_tab = await context.new_page()
        await details_tab.goto(details_url)

        # Then open the apply page right beside it
        tab = await context.new_page()
        await tab.goto(build_apply_url(job['job_id']))
        await asyncio.sleep(2)
        print(f"   ✅ Opened apply tab: {job['title']} — {job['company']} (score {job['score']}/100)")
    except Exception as e:
        print(f"   ⚠️  Could not open apply tab for {job['title']}: {e}")


# ─────────────────────────────────────────────────────────────────────────
# Full pipeline
# ─────────────────────────────────────────────────────────────────────────

async def run_bdjobs_search(queries=None, strategy=None, dry_run=False, explore=False):
    """queries/strategy should normally be passed in from main.py so both
    LinkedIn and bdjobs reuse the exact same Gemini strategy call. Falls
    back to generating its own if run standalone.

    dry_run=True runs the full search -> shortlist -> score pipeline but
    skips login and never opens an apply tab — just prints what it WOULD
    have opened. Useful for sanity-checking scoring before trusting it with
    real tabs. Also doesn't persist seen_jobs, so a dry run can be repeated
    freely without jobs disappearing from a later real run.

    explore=True is for building up real search_memory data on roles that
    keep getting filtered out before ever being tested. It forces dry_run
    behavior (no login, no real apply tabs — safety net for untested roles)
    but still calls save_search_result() so real result counts get recorded,
    and it bypasses filter_smart_queries() in get_search_queries() so roles
    market_intelligence would normally skip actually get searched.

    Unlike LinkedIn, bdjobs has no bot-detection risk and no rate-limit
    concern on search pages — so there is no cap on how many roles are
    searched per session. Every role the strategy generates gets searched.
    """
    if explore:
        dry_run = True  # explore mode never opens real apply tabs

    if queries is None:
        queries, strategy = get_search_queries(explore=explore)

    # Rewrite role names into bdjobs-friendly search terms before running.
    # This prevents "Machine Learning Engineer" matching "Machine Operator" etc.
    queries = rewrite_queries_for_bdjobs(queries)

    # In dry runs we don't want to silently lose real search_memory data —
    # only skip recording when explicitly asked to (plain --dry-run), never
    # during --explore, which exists specifically to record data safely.
    record_history = explore or not dry_run

    async with async_playwright() as p:
        using_existing_session = False
        try:
            browser = await p.chromium.connect_over_cdp(f"http://localhost:{CHROME_PORT}")
            context = browser.contexts[0]
            using_existing_session = True
            print("✅ [bdjobs] Connected to existing Chrome session!")
        except Exception:
            print("⚠️  [bdjobs] Could not connect to existing Chrome session — launching a fresh one.")
            print("   (No login needed for search/details — bdjobs guest mode works fine.)\n")
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context(
                viewport={'width': 1280, 'height': 800},
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            )

        seen_jobs = load_seen_jobs()

        if explore:
            print("\n🔭 EXPLORE MODE — no login, no real apply tabs. Results ARE recorded to search_memory.\n")
        elif dry_run:
            print("\n🧪 DRY RUN — scoring only, no login check, no apply tabs will open.\n")
        else:
            # Log in BEFORE searching — bdjobs returns different (more relevant)
            # results when logged in vs guest mode, so login must happen before
            # the search loop, not just before opening apply tabs.
            login_page = await context.new_page()
            logged_in = await ensure_logged_in(login_page)
            await login_page.close()

            if not logged_in:
                print("\n❗ Could not confirm bdjobs login — stopping this session so no")
                print("   search runs as guest and no apply tabs open anonymously.")
                print("   Log in manually and re-run.")
                if not using_existing_session:
                    await browser.close()
                return []

            # Navigate the search page AFTER login so the session cookie is active
            print("✅ [bdjobs] Logged in — searches will now run as your account.\n")

        # bdjobs has no remote/location filter — searching the same role once
        # per location in `queries` (e.g. once for 'Remote', once for 'Dhaka')
        # would just hit the identical URL twice and burn search slots for
        # nothing, so we dedupe by job_title only; the search itself doesn't
        # need a location. But the LOCATION RECORDED IN search_memory should
        # still reflect the user's real city, not a hardcoded 'Dhaka' —
        # otherwise a non-Dhaka user's real bdjobs performance history gets
        # filed under a location key filter_smart_queries() never looks up,
        # and stays 'insufficient_data' forever no matter how many searches
        # actually ran (see BUG-10 in the audit).
        # No cap — bdjobs has no bot-detection risk so every role gets searched.
        user_city = load_user_profile().get('city', 'Dhaka')
        unique_titles = list(dict.fromkeys(job_title for job_title, _ in queries))
        run_queries = [(title, user_city) for title in unique_titles]
        print(f"\n🎯 Running {len(run_queries)} bdjobs searches this session (all roles, no cap)\n")

        candidates = []  # jobs that passed Stage 1 + got a Stage 3 score

        search_page = await context.new_page()

        for job_title, location in run_queries:
            results = await search_bdjobs(search_page, job_title)

            new_results = [j for j in results if j['job_id'] not in seen_jobs]

            # Mark every listing encountered this run as seen — including ones
            # that fail Stage 1 below — so a job that didn't match once isn't
            # repeatedly re-fetched and re-scored (including is_good_match()'s
            # Gemini borderline-check branch) on every future search that
            # happens to surface the same still-live listing again. Entries
            # expire after SEEN_JOBS_EXPIRY_DAYS (see load_seen_jobs), so this
            # suppression isn't permanent.
            today = datetime.now().strftime('%d/%m/%Y')
            for j in new_results:
                seen_jobs[j['job_id']] = today

            # Stage 1a: hard-reject and signal-check (cheap, no Gemini call yet).
            # is_good_match() queues borderline titles instead of calling Gemini
            # per-title. flush_match_queue() does ONE batched Gemini call for all
            # borderline titles found in this query's results.
            candidates_pre_flush = [
                j for j in new_results
                if is_good_match(
                    j['title'], '', strategy,
                    extra_signals=[job_title],
                    company=j.get('company', ''),
                    location=j.get('location', ''),
                )
            ]

            # Stage 1b: batch-judge all queued borderline titles in one Gemini call
            verdicts = flush_match_queue(strategy)

            # Verdicts are keyed by "title|company" to avoid cross-company contamination.
            shortlisted = [
                j for j in candidates_pre_flush
                if verdicts.get(f"{j['title']}|{j.get('company', '')}", True)
            ]

            print(f"   Stage 1: {len(shortlisted)}/{len(new_results)} new listings passed title filter")

            for job in shortlisted:
                description = await fetch_job_details(search_page, job['job_id'])
                job['details_url'] = f"https://bdjobs.com/h/details/{job['job_id']}"
                score, reasoning = score_job_match(job['title'], description, strategy)
                job['score'] = score
                job['reasoning'] = reasoning
                candidates.append(job)
                await human_delay(1, 2)

            if record_history:
                save_search_result(job_title, location, len(results), len(shortlisted), source=SOURCE_NAME)
            await human_delay(4, 10)

        if not dry_run:
            save_seen_jobs(seen_jobs)

        # Stage 4 — rank everything found this run, only open tabs for genuinely
        # good matches (score >= MIN_SCORE_TO_OPEN_TAB), capped at MAX_TABS_PER_SESSION.
        # A session with no candidate clearing the bar opens 0 tabs — it never
        # falls back to "well, this was the best of a bad bunch."
        candidates.sort(key=lambda x: x['score'], reverse=True)
        qualifying = [c for c in candidates if c['score'] >= MIN_SCORE_TO_OPEN_TAB]
        top_matches = qualifying

        if candidates:
            print(f"\n📊 All {len(candidates)} scored candidate(s) this session:")
            for job in candidates:
                marker = "✅" if job['score'] >= MIN_SCORE_TO_OPEN_TAB else "  "
                print(f"   {marker} {job['score']:3d}/100 — {job['title']} @ {job['company']} — {job['reasoning']}")

        if dry_run:
            if top_matches:
                print(f"\n🧪 DRY RUN: would have opened {len(top_matches)} apply tab(s):")
                for job in top_matches:
                    print(f"   → {job['title']} @ {job['company']} — {build_apply_url(job['job_id'])} (score {job['score']})")
            else:
                print(f"\n🧪 DRY RUN: no candidate cleared the {MIN_SCORE_TO_OPEN_TAB}-point bar — would have opened 0 tabs.")
        elif not top_matches:
            print(f"\n📭 No candidate cleared the {MIN_SCORE_TO_OPEN_TAB}-point bar this session — no tabs opened.")
        else:
            print(f"\n🗂️  Opening apply-online tab(s) for {len(top_matches)} match(es) scoring {MIN_SCORE_TO_OPEN_TAB}+...\n")
            for job in top_matches:
                await open_apply_tab(context, job)

        print(f"\n📊 Done! Scored {len(candidates)} candidate(s) total this session, "
              f"{'would have opened' if dry_run else 'opened'} {len(top_matches)} apply tab(s).")

        if not using_existing_session and not dry_run:
            pressed = wait_for_enter_with_timeout(
                "Press Enter when done reviewing to close browser... "
            )
            if not pressed:
                print(f"\n⌛ [bdjobs] No response within {LOGIN_WAIT_TIMEOUT_SECONDS // 60} minutes — "
                      f"closing browser automatically.")
            await browser.close()
        elif not using_existing_session:
            await browser.close()

    return top_matches


def search_bdjobs_jobs(queries=None, strategy=None, dry_run=False, explore=False):
    """Entry point — runs the async pipeline."""
    return asyncio.run(run_bdjobs_search(queries, strategy, dry_run, explore))


# ─────────────────────────────────────────────────────────────────────────
# --inspect mode kept for future debugging (e.g. if bdjobs changes its markup)
# ─────────────────────────────────────────────────────────────────────────

async def connect_to_chrome(p):
    try:
        browser = await p.chromium.connect_over_cdp(f"http://localhost:{CHROME_PORT}")
        context = browser.contexts[0]
        print("✅ Connected to existing Chrome session!")
        return browser, context
    except Exception as e:
        print(f"❗ Could not connect to Chrome on port {CHROME_PORT}: {e}")
        print("   Make sure start_agent.bat launched Chrome with --remote-debugging-port first.")
        sys.exit(1)


async def inspect_search_page(context, query):
    page = await context.new_page()
    url = build_search_url(query)
    print(f"\n🔎 Opening search page: {url}")
    await page.goto(url)

    try:
        await page.wait_for_load_state('networkidle', timeout=15000)
    except Exception:
        print("⚠️  networkidle timeout — continuing anyway.")

    for _ in range(6):
        count = await page.locator('a[href*="/h/details/"]').count()
        if count > 0:
            break
        await asyncio.sleep(2)

    print(f"\n📄 Page title: {await page.title()}")
    detail_links = await page.evaluate("""() => {
        const anchors = Array.from(document.querySelectorAll('a[href*="/h/details/"]'));
        return anchors.slice(0, 15).map(a => ({
            href: a.href,
            text: a.innerText.trim().slice(0, 80)
        }));
    }""")
    print(f"\n🔗 Found {len(detail_links)} links matching '/h/details/':")
    for i, link in enumerate(detail_links, 1):
        print(f"[{i}] {link['text']} — {link['href']}")

    # Also print pagination buttons found on the page for debugging
    pagination_info = await page.evaluate("""() => {
        const btns = Array.from(document.querySelectorAll('a, button'));
        return btns
            .filter(el => {
                const t = el.innerText?.trim();
                const a = el.getAttribute('aria-label') || '';
                return t === '›' || t === 'Next' || a.toLowerCase().includes('next');
            })
            .map(el => ({
                tag: el.tagName,
                text: el.innerText?.trim(),
                ariaLabel: el.getAttribute('aria-label'),
                disabled: el.hasAttribute('disabled') || !!el.closest('li')?.classList.contains('disabled'),
                outerHTML: el.outerHTML.slice(0, 200)
            }));
    }""")
    print(f"\n🔢 Pagination 'Next' elements found: {len(pagination_info)}")
    for p_el in pagination_info:
        print(f"   {p_el}")

    if not detail_links:
        return None
    match = re.search(r'/h/details/(\d+)', detail_links[0]['href'])
    return match.group(1) if match else None


async def inspect_details_page(context, job_id):
    page = await context.new_page()
    url = build_details_url(job_id)
    print(f"\n🔎 Opening details page: {url}")
    await page.goto(url)
    await page.wait_for_load_state('domcontentloaded')
    await asyncio.sleep(2)
    body_text = await page.evaluate("() => document.body.innerText")
    print(f"\n📦 Details page visible text — {len(body_text)} chars")
    print(body_text)


async def run_inspect(query):
    async with async_playwright() as p:
        browser, context = await connect_to_chrome(p)
        job_id = await inspect_search_page(context, query)
        if job_id:
            await inspect_details_page(context, job_id)


async def inspect_login_page(context):
    """Debugging tool — confirmed bdjobs' sign-in is: username/email/mobile
    field -> "Continue" -> a 6-digit OTP field (30-second timer). Kept
    around in case bdjobs changes this flow later."""
    page = await context.new_page()
    print(f"\n🔎 Opening sign-in page: {BDJOBS_SIGNIN_URL}")
    await page.goto(BDJOBS_SIGNIN_URL)
    await page.wait_for_load_state('domcontentloaded')
    await asyncio.sleep(2)

    print(f"\n📄 Page title: {await page.title()}")

    step1_html = await page.evaluate("""() => {
        const forms = Array.from(document.querySelectorAll('form'));
        return forms.map(f => f.outerHTML).join('\\n\\n---NEXT FORM---\\n\\n');
    }""")
    print("\n📦 STEP 1 (username/email/mobile) form:")
    print("-" * 70)
    print(step1_html[:3000])
    print("-" * 70)

    if not BDJOBS_EMAIL:
        print("\n⚠️  BDJOBS_EMAIL not set in .env — can't proceed to step 2.")
        return

    print(f"\n➡️  Filling username/email field with BDJOBS_EMAIL and clicking Continue...")
    try:
        await page.fill('input[placeholder="Type username email or mobile no"]', BDJOBS_EMAIL)
        await asyncio.sleep(1)
        await page.click('button:has-text("Continue")')
        await asyncio.sleep(2.5)
    except Exception as e:
        print(f"⚠️  Could not complete step 1: {e}")
        return

    print(f"\n📄 Page title after Continue: {await page.title()}")

    step2_html = await page.evaluate("""() => {
        const forms = Array.from(document.querySelectorAll('form'));
        if (forms.length > 0) {
            return forms.map(f => f.outerHTML).join('\\n\\n---NEXT FORM---\\n\\n');
        }
        const inputs = Array.from(document.querySelectorAll('input, button'));
        return inputs.map(el => el.outerHTML).join('\\n');
    }""")

    print("\n📦 STEP 2 (OTP code) form/input elements:")
    print("-" * 70)
    print(step2_html[:4000] if step2_html else "(none found)")
    print("-" * 70)
    print("\n(A real OTP has now been sent to your email/phone — you can ignore or use it.)")


async def run_inspect_login():
    async with async_playwright() as p:
        browser, context = await connect_to_chrome(p)
        await inspect_login_page(context)


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--inspect':
        asyncio.run(run_inspect(sys.argv[2]))
    elif len(sys.argv) >= 2 and sys.argv[1] == '--inspect-login':
        asyncio.run(run_inspect_login())
    elif len(sys.argv) >= 2 and sys.argv[1] == '--dry-run':
        search_bdjobs_jobs(dry_run=True)
    elif len(sys.argv) >= 2 and sys.argv[1] == '--explore':
        search_bdjobs_jobs(explore=True)
    else:
        search_bdjobs_jobs()