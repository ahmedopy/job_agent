"""
discovery.py — Self-tuning discovery/refinement lifecycle.

Three phases the agent moves through automatically:

  Phase 1 — DISCOVERY
    Triggered once after setup.py completes (or after update_profile.py saves
    a changed profile). Generates a broad set of 25-30 role/location combos,
    searches every one on both bdjobs and LinkedIn (title-only, no apply tabs,
    no cover letters), and records real result counts + relevance rates into
    search_memory.json. This is purely data collection — nothing opens, nothing
    is applied to.

  Phase 2 — REFINEMENT
    Triggered automatically on the first main.py start after discovery completes.
    Feeds the full search_memory dump into Gemini, which ranks every combo by
    real yield and rewrites market_intelligence/<country>.txt from actual data
    instead of Gemini's generic country knowledge. From this point on,
    filter_smart_queries() in cv_brain.py is grounded in real observations.

  Phase 3 — NORMAL
    Every subsequent run. Standard LinkedIn + bdjobs pipeline, fully self-tuned.
    Every day (REDISCOVERY_INTERVAL_DAYS) a mini re-discovery sweep runs for any combo still tagged
    'insufficient_data' in search_memory (new combos the profile update may have
    introduced, or roles that were never tested enough to classify).

agent_state.json is the single source of truth for which phase the agent is in.
If user_profile.json changes (detected via MD5 hash), the phase resets to
'discovery' automatically so refinement reruns against the new profile.
"""

import os
import json
import re
import hashlib
import asyncio
import random
import time
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Use cv_brain's shared _call_gemini so all Gemini calls in the agent
# go through one rate-limited choke point — discovery.py used to have its
# own client + _last_gemini_call float, which meant discovery and cv_brain
# could burst past the free-tier 15 req/min limit when both ran close together.
from cv_brain import _call_gemini

load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)

AGENT_STATE_FILE  = os.path.join(os.getcwd(), 'agent_state.json')
PROFILE_FILE      = os.path.join(os.getcwd(), 'user_profile.json')
CHROME_PORT       = os.getenv('CHROME_DEBUG_PORT', '9222')

# How many broad combos to generate during discovery
DISCOVERY_ROLE_COUNT = 28

# Days between mini re-discovery sweeps in normal mode
REDISCOVERY_INTERVAL_DAYS = 1


# ─────────────────────────────────────────────────────────────────────────────
# agent_state.json helpers
# ─────────────────────────────────────────────────────────────────────────────

def _default_state():
    return {
        "phase": "discovery",
        "discovery_started": None,
        "discovery_complete": False,
        "refinement_complete": False,
        "last_discovery_date": None,
        "last_profile_hash": None,
        "total_combos_discovered": 0,
    }


def load_agent_state():
    if os.path.exists(AGENT_STATE_FILE):
        with open(AGENT_STATE_FILE, 'r') as f:
            state = json.load(f)
        # Back-fill any keys added in later versions
        for k, v in _default_state().items():
            state.setdefault(k, v)
        return state
    return _default_state()


def save_agent_state(state):
    with open(AGENT_STATE_FILE, 'w') as f:
        json.dump(state, f, indent=4)


def get_profile_hash():
    """MD5 of user_profile.json — used to detect profile changes."""
    if not os.path.exists(PROFILE_FILE):
        return None
    with open(PROFILE_FILE, 'rb') as f:
        return hashlib.md5(f.read()).hexdigest()


def profile_has_changed(state):
    current_hash = get_profile_hash()
    stored_hash  = state.get('last_profile_hash')
    if stored_hash is None:
        return False          # first run — no baseline yet
    return current_hash != stored_hash


def reset_to_discovery(state, reason="profile changed"):
    """Reset phase to discovery — call after any profile update."""
    print(f"\n♻️  Agent phase reset to DISCOVERY ({reason}).")
    state['phase']               = 'discovery'
    state['discovery_complete']  = False
    state['refinement_complete'] = False
    save_agent_state(state)


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 — Discovery
# ─────────────────────────────────────────────────────────────────────────────

def _generate_broad_role_list(profile):
    """Ask Gemini for a wide discovery net — 25-30 roles, not the focused 8-10
    that generate_job_search_strategy() produces for normal runs.

    Returns (roles, quota_exhausted). quota_exhausted=True means a 429 daily
    quota error fired — the caller should abort the discovery run entirely and
    stay in discovery phase so it retries after the quota resets, rather than
    proceeding with a tiny fallback list and immediately burning the quota on
    refinement too.
    """
    analysis  = profile.get('ai_analysis', {})
    city      = profile.get('city', 'Dhaka')
    country   = profile.get('country', 'Bangladesh')

    prompt = f"""You are a career advisor helping a job seeker discover every plausible role they should explore.

Candidate Profile:
- Experience Level : {analysis.get('experience_level', 'fresh_graduate')}
- Education        : {analysis.get('education', 'Not specified')}
- Primary Stack    : {', '.join(analysis.get('primary_stack', []))}
- Skills           : {', '.join(analysis.get('skills', []))}
- Interests        : {profile.get('interests', 'Not specified')}
- Avoid            : {profile.get('avoid_roles', 'None')}
- Location         : {city}, {country}
- Open to remote   : {profile.get('open_to_remote', True)}

Generate a BROAD discovery list — not just the obvious best fits, but every
role this candidate could plausibly apply for given their stack and education,
including adjacent roles they might not have considered. Aim for {DISCOVERY_ROLE_COUNT} roles.

Return ONLY valid JSON, no markdown:
{{
  "roles": ["Role Title 1", "Role Title 2", ...]
}}"""

    try:
        response = _call_gemini(prompt)
        text = re.sub(r'^```json\s*|\s*```$', '', response.text.strip())
        data = json.loads(text)
        roles = data.get('roles', [])
        print(f"   🧠 Gemini proposed {len(roles)} roles for discovery.")
        return roles, False
    except Exception as e:
        err_str = str(e)
        is_quota = '429' in err_str and ('quota' in err_str.lower() or 'RESOURCE_EXHAUSTED' in err_str)
        print(f"   ⚠️  Could not generate broad role list: {e}")
        if is_quota:
            # Daily quota exhausted — don't fall back to a tiny list and don't
            # burn the remaining quota on refinement. Signal caller to abort.
            print("   ⛔ Daily Gemini quota exhausted — will retry discovery on next run.")
            return [], True
        # Non-quota failure: fall back to profile's suggested_roles
        return analysis.get('suggested_roles', ['Software Engineer', 'Developer']), False


async def _run_bdjobs_discovery_search(page, job_title):
    """Lightweight bdjobs search — counts only, no scoring, no apply tabs.
    Returns (results_count, relevant_count) using is_good_match() on titles."""
    from urllib.parse import quote
    from cv_brain import is_good_match

    url = f"https://bdjobs.com/h/jobs?qOT=&txtsearch={quote(job_title)}&lang=en"
    try:
        await page.goto(url)
        try:
            await page.wait_for_load_state('networkidle', timeout=12000)
        except Exception:
            pass

        for _ in range(5):
            count = await page.locator('a[href*="/h/details/"]').count()
            if count > 0:
                break
            await asyncio.sleep(2)

        jobs = await page.evaluate("""() => {
            const results = [];
            const anchors = Array.from(document.querySelectorAll('a[href*="/h/details/"]'));
            anchors.forEach(a => {
                const titleEl = a.querySelector('p[data-testid="job-title"]');
                const title = titleEl ? titleEl.innerText.trim() : '';
                if (title) results.push(title);
            });
            // Dedupe
            return [...new Set(results)];
        }""")

        relevant = [t for t in jobs if is_good_match(t, '', None)]
        return len(jobs), len(relevant)
    except Exception as e:
        print(f"      ⚠️  bdjobs discovery search failed for '{job_title}': {e}")
        return 0, 0


async def _run_linkedin_discovery_search(page, job_title, location):
    """Lightweight LinkedIn guest-API search — counts only, no tabs.
    Returns (results_count, relevant_count)."""
    from cv_brain import is_good_match

    query = job_title.replace(' ', '+')
    if 'remote' in location.lower():
        url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&f_WT=2&start=0"
    else:
        url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&location=Bangladesh&start=0"

    try:
        await page.goto(url)
        await page.wait_for_load_state('domcontentloaded')
        await asyncio.sleep(2)

        titles = await page.evaluate("""() => {
            const cards = document.querySelectorAll('.job-search-card, .base-card, article, li');
            const titles = [];
            cards.forEach(card => {
                const el = card.querySelector('h3, .base-search-card__title, .job-search-card__title');
                if (el && el.innerText.trim().length > 2) titles.push(el.innerText.trim());
            });
            // Dedupe — '.job-search-card, .base-card, article, li' commonly
            // matches nested elements for the SAME physical listing (e.g. an
            // <li> wrapping a '.base-card' wrapping an <article>), each of
            // which finds the same inner title text, otherwise double- (or
            // triple-) counting one job as multiple results.
            return [...new Set(titles)];
        }""")

        relevant = [t for t in titles if is_good_match(t, '', None)]
        return len(titles), len(relevant)
    except Exception as e:
        print(f"      ⚠️  LinkedIn discovery search failed for '{job_title}': {e}")
        return 0, 0


async def _run_discovery_sweep_async(roles, profile):
    """Run both bdjobs and LinkedIn searches for every role in the broad list.
    Purely data collection — records to search_memory, opens nothing."""
    from search_memory import save_search_result
    from playwright.async_api import async_playwright

    locations = profile.get('locations', ['Remote'])
    city      = profile.get('city', 'Dhaka')
    total     = len(roles)

    async with async_playwright() as p:
        # Attach to existing Chrome session if available, otherwise launch fresh
        using_existing = False
        try:
            browser = await p.chromium.connect_over_cdp(f"http://localhost:{CHROME_PORT}")
            context = browser.contexts[0]
            using_existing = True
            print("   ✅ Connected to existing Chrome session for discovery.")
        except Exception:
            print("   ⚠️  No existing Chrome session — launching a fresh one for discovery.")
            browser = await p.chromium.launch(headless=True)   # headless — no tabs to review
            context = await browser.new_context(
                viewport={'width': 1280, 'height': 800},
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            )

        bdjobs_page   = await context.new_page()
        linkedin_page = await context.new_page()

        for i, role in enumerate(roles, 1):
            print(f"   [{i:2d}/{total}] Testing '{role}'...")

            # ── bdjobs (location is always Dhaka — platform is BD-only) ──
            bd_results, bd_relevant = await _run_bdjobs_discovery_search(bdjobs_page, role)
            save_search_result(role, city, bd_results, bd_relevant, source='bdjobs')
            print(f"           bdjobs  → {bd_results} results, {bd_relevant} relevant")
            await asyncio.sleep(random.uniform(3, 6))

            # ── LinkedIn (one search per location in profile) ──
            for loc in locations:
                li_results, li_relevant = await _run_linkedin_discovery_search(linkedin_page, role, loc)
                save_search_result(role, loc, li_results, li_relevant, source='linkedin')
                print(f"           LinkedIn ({loc}) → {li_results} results, {li_relevant} relevant")
                await asyncio.sleep(random.uniform(4, 8))

        await bdjobs_page.close()
        await linkedin_page.close()

        if not using_existing:
            await browser.close()


def run_discovery_sweep():
    """Phase 1 entry point — called by setup.py after profile save,
    and by main.py if agent_state.json says phase == 'discovery'."""
    if not os.path.exists(PROFILE_FILE):
        print("⚠️  No profile found — run setup.py first.")
        return

    with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
        profile = json.load(f)

    state = load_agent_state()
    state['phase']             = 'discovery'
    state['discovery_started'] = datetime.now().strftime('%d/%m/%Y %H:%M')
    state['last_profile_hash'] = get_profile_hash()
    save_agent_state(state)

    print("\n" + "="*60)
    print("🔍 PHASE 1 — DISCOVERY SWEEP")
    print("="*60)
    print("Testing every plausible role/location combination on both")
    print("bdjobs and LinkedIn. No tabs will open — purely data collection.")
    print("This runs once and won't repeat until your profile changes.\n")

    roles, quota_exhausted = _generate_broad_role_list(profile)
    if quota_exhausted:
        # Don't burn another Gemini call on refinement — stay in discovery
        # phase so the whole sweep retries after the daily quota resets.
        print("\n⏸️  Discovery paused — Gemini quota exhausted.")
        print("   Quota resets daily at ~1–2 PM Dhaka time (midnight PT).")
        print("   Restart the agent after that and discovery will resume.\n")
        return
    if not roles:
        print("⚠️  No roles generated — skipping discovery.")
        return

    print(f"   📋 {len(roles)} roles to test across all your locations.\n")
    asyncio.run(_run_discovery_sweep_async(roles, profile))

    # Mark discovery complete
    state = load_agent_state()
    state['discovery_complete']      = True
    state['phase']                   = 'refinement'
    state['last_discovery_date']     = datetime.now().strftime('%d/%m/%Y')
    state['total_combos_discovered'] = len(roles)
    save_agent_state(state)

    print("\n✅ Discovery sweep complete!")
    print(f"   {len(roles)} combinations tested and recorded.")
    print("   The agent will refine its strategy on the next run.\n")


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 — Refinement
# ─────────────────────────────────────────────────────────────────────────────

def run_refinement():
    """Phase 2 entry point — called by main.py when phase == 'refinement'.
    Feeds all search_memory data into Gemini and rewrites market_intelligence."""
    from search_memory import get_search_performance_summary

    if not os.path.exists(PROFILE_FILE):
        print("⚠️  No profile found — skipping refinement.")
        return

    with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
        profile = json.load(f)

    country    = profile.get('country', 'Bangladesh')
    city       = profile.get('city', 'Dhaka')
    # Use `or` (not just .get()'s default) because setup.py can store this key
    # as an explicit None when market-intel generation failed — .get()'s
    # default only applies when the key is missing entirely, so a stored
    # None would otherwise sail straight through un-caught.
    intel_file = profile.get('market_intel_file') or f"market_intelligence/{country.lower().replace(' ', '_')}.txt"
    # Normalize separators the same way cv_brain.py's load_market_intelligence()
    # does. Profiles can have this stored with either '\' or '/' (e.g. written
    # on Windows), and without this normalization os.path.dirname()/open() on
    # a non-Windows host treat a literal '\' as part of the filename instead
    # of a directory separator — silently writing the refined file to the
    # wrong path while cv_brain.py keeps reading the (never-updated) real one.
    intel_file = intel_file.replace('\\', os.sep).replace('/', os.sep)
    analysis   = profile.get('ai_analysis', {})

    print("\n" + "="*60)
    print("🧠 PHASE 2 — REFINEMENT")
    print("="*60)
    print("Reading real search results to tune your strategy...\n")

    all_history    = get_search_performance_summary()            # both platforms
    bdjobs_history = get_search_performance_summary(source='bdjobs')
    linkedin_history = get_search_performance_summary(source='linkedin')

    prompt = f"""You are a job search strategist. A job-search agent just completed a full
discovery sweep for a specific candidate, testing {profile.get('city', 'Dhaka')}-based roles
on bdjobs and remote/local roles on LinkedIn. Here are the real results:

Candidate:
- Experience : {analysis.get('experience_level', 'fresh_graduate')}
- Stack      : {', '.join(analysis.get('primary_stack', []))}
- Skills     : {', '.join(analysis.get('skills', [])[:12])}
- Country    : {country} ({city})
- Remote OK  : {profile.get('open_to_remote', True)}

ALL Search Performance Data (both platforms combined):
{all_history}

Based on this REAL data (not generic market knowledge), write an updated market
intelligence file for this candidate's country ({country}). This file is read by
the agent's search strategy generator before every run.

Structure it as plain text with these sections:
1. HIGH YIELD — roles to search every run (consistently returned relevant results)
2. MODERATE YIELD — roles to search occasionally (some results, worth retrying)
3. LOW YIELD — roles to skip on bdjobs (no/poor local results, but may be ok remotely)
4. NEVER SEARCH — roles that returned nothing relevant on either platform
5. PLATFORM NOTES — which roles perform better on LinkedIn vs bdjobs specifically
6. STRATEGY NOTES — anything else the agent should know for this specific candidate

Be specific. Use the actual role names from the data. Do NOT give generic advice."""

    try:
        response = _call_gemini(prompt)
        refined_intel = response.text.strip()

        # Write the updated market intelligence file
        os.makedirs(os.path.dirname(intel_file) if os.path.dirname(intel_file) else '.', exist_ok=True)
        with open(intel_file, 'w', encoding='utf-8') as f:
            f.write(f"# Market Intelligence — {country}\n")
            f.write(f"# Refined from real discovery data on {datetime.now().strftime('%d/%m/%Y')}\n\n")
            f.write(refined_intel)

        print(f"✅ Market intelligence rewritten from real data → {intel_file}")

        # Print a quick summary of what changed
        lines = refined_intel.split('\n')
        for line in lines[:20]:
            if line.strip():
                print(f"   {line}")
        if len(lines) > 20:
            print(f"   ... ({len(lines) - 20} more lines)")

    except Exception as e:
        print(f"⚠️  Refinement failed: {e}")
        print("   Keeping existing market intelligence file.")
        # Don't reset phase — let it try again next run
        return

    # Mark refinement complete, switch to normal
    state = load_agent_state()
    state['refinement_complete'] = True
    state['phase']               = 'normal'
    save_agent_state(state)

    print("\n✅ Refinement complete — switching to normal mode.")
    print("   Future runs will use data-driven search strategy.\n")


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3 — Mini re-discovery (runs every REDISCOVERY_INTERVAL_DAYS in normal)
# ─────────────────────────────────────────────────────────────────────────────

def should_run_mini_rediscovery(state):
    """Returns True if it's been REDISCOVERY_INTERVAL_DAYS since last discovery."""
    last = state.get('last_discovery_date')
    if not last:
        return False
    try:
        last_date = datetime.strptime(last, '%d/%m/%Y')
        return datetime.now() - last_date >= timedelta(days=REDISCOVERY_INTERVAL_DAYS)
    except ValueError:
        return False


def run_mini_rediscovery():
    """Re-test any combos still tagged 'insufficient_data' in search_memory.
    Doesn't reset phase — just quietly fills in gaps in normal mode."""
    from search_memory import load_search_memory, save_search_result

    memory = load_search_memory()
    untested = [
        (data['job_title'], data['location'], data.get('source', 'bdjobs'))
        for data in memory.values()
        if data.get('performance') == 'insufficient_data'
    ]

    if not untested:
        print("   ✅ No gaps in search memory — skipping mini re-discovery.")
        return

    print(f"\n🔄 Mini re-discovery: {len(untested)} under-tested combinations to fill in.")

    with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
        profile = json.load(f)

    async def _run():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                browser = await p.chromium.connect_over_cdp(f"http://localhost:{CHROME_PORT}")
                context = browser.contexts[0]
            except Exception:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()

            page = await context.new_page()
            for role, loc, source in untested:
                if source == 'bdjobs':
                    results, relevant = await _run_bdjobs_discovery_search(page, role)
                    save_search_result(role, loc, results, relevant, source='bdjobs')
                else:
                    results, relevant = await _run_linkedin_discovery_search(page, role, loc)
                    save_search_result(role, loc, results, relevant, source='linkedin')
                print(f"   Tested '{role}' [{source}] → {results} results, {relevant} relevant")
                await asyncio.sleep(random.uniform(3, 7))

            await page.close()

    asyncio.run(_run())

    # Update last discovery date so the re-discovery clock resets
    state = load_agent_state()
    state['last_discovery_date'] = datetime.now().strftime('%d/%m/%Y')
    save_agent_state(state)
    print("   ✅ Mini re-discovery complete.\n")


# ─────────────────────────────────────────────────────────────────────────────
# Convenience — check phase and route correctly (called by main.py)
# ─────────────────────────────────────────────────────────────────────────────

def check_and_handle_phase():
    """Called once at the top of main.py's start_agent().

    - If profile changed since last run  → reset to discovery, run it now
    - If phase == 'discovery'            → run discovery sweep
    - If phase == 'refinement'           → run refinement (then fall through to normal)
    - If phase == 'normal'               → check for mini re-discovery, then continue
    - Returns True if normal run should proceed, False if agent should exit
      (only happens if discovery fails catastrophically)
    """
    state = load_agent_state()

    # Profile-change detection — highest priority
    if state.get('last_profile_hash') and profile_has_changed(state):
        reset_to_discovery(state, reason="user_profile.json changed")
        state = load_agent_state()

    phase = state.get('phase', 'discovery')

    if phase == 'discovery':
        run_discovery_sweep()
        state = load_agent_state()
        phase = state.get('phase', 'refinement')

    if phase == 'refinement':
        run_refinement()
        state = load_agent_state()
        phase = state.get('phase', 'normal')

    if phase == 'normal':
        if should_run_mini_rediscovery(state):
            print(f"\n🔄 {REDISCOVERY_INTERVAL_DAYS}-day re-discovery interval reached — checking for gaps...")
            run_mini_rediscovery()
        return True

    # Should never reach here — but if something broke, don't crash main.py
    print(f"⚠️  Unexpected agent phase '{phase}' — proceeding with normal run anyway.")
    return True 