import asyncio
import random
import time
from datetime import datetime
from playwright.async_api import async_playwright
from cv_brain import get_search_queries, is_good_match, flush_match_queue, MAX_RESULTS_PER_SEARCH, MAX_SEARCHES_PER_SESSION
from dotenv import load_dotenv
import os
import json
from search_memory import save_search_result
from input_utils import wait_for_enter_with_timeout, DEFAULT_TIMEOUT_SECONDS



load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)

LINKEDIN_EMAIL = os.getenv('LINKEDIN_EMAIL')
LINKEDIN_PASSWORD = os.getenv('LINKEDIN_PASSWORD')

# Store found jobs so we don't show duplicates
SEEN_JOBS_FILE = os.path.join(os.getcwd(), 'seen_jobs.json')

SOURCE_NAME = 'linkedin'


def load_seen_jobs():
    if os.path.exists(SEEN_JOBS_FILE):
        with open(SEEN_JOBS_FILE, 'r') as f:
            return set(json.load(f))
    return set()


def save_seen_jobs(seen_jobs):
    with open(SEEN_JOBS_FILE, 'w') as f:
        json.dump(list(seen_jobs), f)


async def human_delay(min_sec=1, max_sec=3):
    """Random delay to mimic human behavior"""
    await asyncio.sleep(random.uniform(min_sec, max_sec))


async def is_linkedin_logged_in(page):
    """Quick check — navigate to feed and see if LinkedIn keeps us there.
    A logged-out session gets redirected to /login or /authwall."""
    try:
        await page.goto('https://www.linkedin.com/feed/', wait_until='domcontentloaded')
        await asyncio.sleep(2)
        url = page.url
        return 'feed' in url or 'mynetwork' in url or 'jobs' in url
    except Exception:
        return False


async def login_linkedin(page):
    """Log into LinkedIn"""
    print("🔐 Logging into LinkedIn...")
    await page.goto('https://www.linkedin.com/login')
    await human_delay()

    await page.fill('#username', LINKEDIN_EMAIL)
    await human_delay(0.5, 1.5)
    await page.fill('#password', LINKEDIN_PASSWORD)
    await human_delay(0.5, 1.5)
    await page.click('button[type="submit"]')
    await human_delay(3, 5)

    # Check if login was successful
    if 'feed' in page.url or 'checkpoint' in page.url:
        print("✅ Logged into LinkedIn successfully!")
        return True
    else:
        print("❗ Login may have failed. Check your credentials.")
        return False


async def search_jobs(page, job_title, location):
    """Search LinkedIn guest API for jobs — returns proper HTML, no virtual DOM issues"""
    print(f"\n🔍 Searching: '{job_title}' in '{location}'...")

    query = job_title.replace(' ', '+')
    all_jobs = []
    seen_jobs = load_seen_jobs()
    current_seen = set(seen_jobs)

    for start in [0, 25, 50]:
        if 'remote' in location.lower():
            # No location= param — let LinkedIn's remote filter (f_WT=2) return
            # results globally. Adding location=Bangladesh here was silently
            # restricting the global remote pool to only BD-relevant postings,
            # defeating the entire point of searching remote.
            url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&f_WT=2&start={start}"
        else:
            url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&location=Bangladesh&start={start}"

        await page.goto(url)
        await page.wait_for_load_state('domcontentloaded')
        await asyncio.sleep(2)

        jobs = await page.evaluate("""() => {
            const results = [];
            const cards = document.querySelectorAll(
                '.job-search-card, .base-card, article, li'
            );

            cards.forEach(card => {
                try {
                    const titleEl = card.querySelector(
                        'h3, .base-search-card__title, .job-search-card__title, a[href*="/jobs/view/"]'
                    );
                    const title = titleEl ? titleEl.innerText.trim() : '';
                    if (!title || title.length < 3) return;

                    const companyEl = card.querySelector(
                        'h4, .base-search-card__subtitle, .job-search-card__company-name'
                    );
                    const company = companyEl ? companyEl.innerText.trim() : 'Unknown Company';

                    const locationEl = card.querySelector(
                        '.job-search-card__location, .base-search-card__metadata'
                    );
                    const location = locationEl ? locationEl.innerText.trim() : 'Unknown Location';

                    const linkEl = card.querySelector('a[href*="/jobs/view/"]');
                    const link = linkEl ? linkEl.href.split('?')[0] : '';
                    if (!link) return;

                    results.push({ title, company, location, link });
                } catch(e) {}
            });

            return results;
        }""")

        new_count = 0
        for job in jobs:
            job_id = job['link']
            if job_id not in current_seen and job['title']:
                current_seen.add(job_id)
                is_new = job_id not in seen_jobs
                all_jobs.append({
                    'title': job['title'],
                    'company': job['company'],
                    'location': job['location'].replace('\n', ' ').strip(),
                    'link': job_id,
                    'job_id': job_id,
                    'searched_for': job_title,
                    'is_new': is_new,
                    'found_at': datetime.now().strftime('%d/%m/%Y %H:%M')
                })
                new_count += 1

        print(f"   Page {start//25 + 1}: {new_count} new jobs found")

        if new_count == 0:
            break

        await human_delay(2, 4)

    # Update seen jobs
    all_seen = set(seen_jobs) | {j['job_id'] for j in all_jobs}
    save_seen_jobs(list(all_seen))

    print(f"   Total: {len(all_jobs)} jobs extracted")

    # Navigate tab to proper LinkedIn search page so user sees real results
    if 'remote' in location.lower():
        display_url = (
            f"https://www.linkedin.com/jobs/search-results/?keywords={query.replace('+', '%20')}"
            f"&geoId=92000000&f_WT=2&origin=SEMANTIC_SEARCH_LANDING_PAGE"
        )
    else:
        display_url = f"https://www.linkedin.com/jobs/search-results/?keywords={query.replace('+', '%20')}&location=Bangladesh&origin=SEMANTIC_SEARCH_LANDING_PAGE"

    await page.goto(display_url)
    await page.wait_for_load_state('domcontentloaded')

    return all_jobs





async def run_linkedin_search(queries=None, strategy=None):
    """Each search runs in its own permanent tab — stays open after scraping.

    queries/strategy can be passed in from main.py so both LinkedIn and
    bdjobs share one Gemini strategy-generation call per run. If not given
    (e.g. running this file standalone), it falls back to generating its
    own — same as before."""
    chrome_port = os.getenv('CHROME_DEBUG_PORT', '9222')
    using_existing_session = False
    all_jobs = []

    if queries is None:
        queries, strategy = get_search_queries()

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(f"http://localhost:{chrome_port}")
            context = browser.contexts[0]
            using_existing_session = True
            print("✅ Connected to your existing Chrome session!")

            # Verify the session is still logged in — it may have expired since
            # Chrome was last used. Without this check, a logged-out session
            # scrapes as a guest and returns zero results with no warning.
            check_page = await context.new_page()
            if not await is_linkedin_logged_in(check_page):
                print("⚠️  LinkedIn session expired — logging in again...")
                logged_in = await login_linkedin(check_page)
                if not logged_in:
                    print("❗ LinkedIn login failed — skipping LinkedIn search this run.")
                    await check_page.close()
                    return []
                print("✅ Re-logged into LinkedIn successfully!")
            await check_page.close()

        except Exception:
            print("⚠️  Could not connect to existing Chrome session.")
            print("   Falling back to new browser instance...\n")
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context(
                viewport={'width': 1280, 'height': 800},
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            )
            page = await context.new_page()
            logged_in = await login_linkedin(page)
            if not logged_in:
                await browser.close()
                return []

        random.shuffle(queries)
        queries = queries[:MAX_SEARCHES_PER_SESSION]
        print(f"\n🎯 Running {len(queries)} LinkedIn searches this session\n")

        for job_title, location in queries:
                # Open a brand new tab for this specific search
                tab = await context.new_page()

                # Run the search in this tab — tab stays open permanently
                jobs = await search_jobs(tab, job_title, location)
                # Stage 1: hard-reject and signal-check (cheap, no Gemini call yet)
                # is_good_match() queues borderline titles instead of calling Gemini
                # per-title. flush_match_queue() below does ONE batched Gemini call
                # for all borderline titles found in this query's results.
                candidates = [
                    j for j in jobs
                    if is_good_match(
                        j['title'], '', strategy,
                        extra_signals=[job_title],
                        company=j.get('company', ''),
                        location=j.get('location', ''),
                    )
                ]

                # Stage 2: batch-judge all queued borderline titles in one Gemini call
                verdicts = flush_match_queue(strategy)

                # Apply verdicts — postings that went through Gemini get their real result;
                # postings that were hard-rejected or signal-failed never made it into
                # candidates at all, so we only need to filter the surviving candidates.
                # Verdicts are keyed by "title|company" to avoid cross-company contamination.
                matched = [
                    j for j in candidates
                    if verdicts.get(f"{j['title']}|{j.get('company', '')}", True)  # True = wasn't borderline, already passed
                ]
                all_jobs.extend(matched)

                # Record search performance in memory, tagged as linkedin
                save_search_result(job_title, location, len(jobs), len(matched), source=SOURCE_NAME)

                if matched:
                    print(f"   ✅ '{job_title}' in '{location}' — {len(matched)} relevant jobs")
                else:
                    print(f"   📭 '{job_title}' in '{location}' — no relevant jobs found")

                # Random delay between searches
                await human_delay(8, 20)

        # Don't close anything — all tabs stay open for you to review
        print(f"\n📊 Done! {len(queries)} search tabs are open in your browser.")
        print(f"   Total relevant jobs found: {len(all_jobs)}")

        if not using_existing_session:
            pressed = wait_for_enter_with_timeout(
                "Press Enter when done reviewing to close browser... "
            )
            if not pressed:
                print(f"\n⌛ [linkedin] No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                      f"closing browser automatically.")
            await browser.close()

    return all_jobs

def search_linkedin_jobs(queries=None, strategy=None):
    """Entry point — runs the async search"""
    return asyncio.run(run_linkedin_search(queries, strategy))


if __name__ == '__main__':
    search_linkedin_jobs()