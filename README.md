# Job Hunt Agent

A self-tuning job-search and interview-management agent. It watches your Gmail
for genuine interview invitations, adds them to your calendar, drafts
confirmation replies, and separately searches LinkedIn and bdjobs.com for
roles that actually match your CV — learning from real search results over
time instead of running on a fixed, hardcoded strategy.

Built for one person's job hunt, then generalized so anyone can run it
against their own CV, country, and preferences without touching code — and
now supports multiple independent users running simultaneously from the same
installation.

---

## What it actually does

**Email side (every 30 minutes):**
Reads unread primary-inbox emails, asks Gemini to judge whether each one is
a *genuine* interview invitation (not a rejection, not an "application
received" auto-reply, not a job-alert digest), and only surfaces the real
ones to you. You get a terminal prompt to confirm, reject, or view the full
email. On confirm, it adds the event to Google Calendar in your own
timezone, then drafts a natural-language confirmation reply with Gemini,
lets you review or edit it, and only sends it after your explicit approval.

**Job search side (every 4–8 hours, randomized):**
Generates a search strategy from your profile with Gemini, filters out
combinations that real search history shows are a waste of time, then runs
two independent pipelines:

- **LinkedIn** — searches via LinkedIn's public guest API (not the logged-in
  search UI, which turned out to be an unscrapable virtual-DOM list), opens
  one permanent browser tab per search query pointed at the real LinkedIn
  results page. You browse and apply manually — nothing is auto-submitted.
  Already-seen job IDs are persisted to `seen_jobs.json` per user so the
  same listing never opens a tab twice.
- **bdjobs.com** — searches, filters by title relevance, fetches the full
  description for anything that passes, has Gemini score it 0–100 against
  your profile, and opens *apply-online* tabs only for the top-scoring
  matches (score ≥ 55), capped at 3 tabs per run. Already-seen bdjobs IDs
  are persisted separately (`seen_jobs_bdjobs.json`) and expire after 14
  days by default, since listings cycle off the platform. You still fill in
  the final form and click Apply yourself — the agent never submits on your
  behalf.

**Self-tuning (automatic, no input needed):**
The first time you run it, the agent goes through a **discovery** phase
(silently tests ~28 broad role/location combinations on both platforms,
recording real result counts) and a **refinement** phase (feeds that real
data to Gemini, which rewrites your country's market-intelligence file from
observed reality instead of generic assumptions). After that it runs
normally, and once a day it quietly re-tests any combination that didn't
get enough data yet. If you update your profile, this whole cycle resets
automatically.

**Borderline-title batching:**
Instead of sending one Gemini call per borderline job title, the agent
queues all ambiguous titles from a search session and judges them in a
single batched call — keeping Gemini usage well inside the free-tier limit
even on busy days.

---

## What it will NOT do

- It will not submit a job application without you clicking Apply yourself.
- It will not send a confirmation email without you approving the exact
  wording first.
- It will not run more than 3 bdjobs tabs or a handful of LinkedIn searches
  per session — this is intentional, to stay well inside human-like usage
  patterns and avoid platform bans.
- It will not silently drop an interview invite if you're away from the
  keyboard — anything you don't respond to within 5 minutes is left
  unprocessed and re-offered on the next check instead of discarded.

---

## Architecture

```
job_agent/
├── setup.py                  One-time interactive setup wizard (multi-user aware)
├── update_profile.py         Edit your saved profile later
├── main.py                   Scheduler / orchestrator — the actual long-running process
│                               Accepts --user <path> to run as any user
├── discovery.py              Discovery → refinement → normal phase lifecycle
├── cv_brain.py               Strategy generation, query filtering, job-match scoring,
│                               borderline-title batch queue (flush_match_queue)
├── linkedin_handler.py       LinkedIn guest-API search + tab opener
├── bdjobs_source.py          bdjobs search → score → apply-tab pipeline
│                               Supports --explore mode for safe data collection
├── search_memory.py          Tracks real result counts per role/location/source
├── gmail_handler.py          Google OAuth — returns Gmail + Calendar clients
├── email_reader.py           Fetches & cleans email bodies
├── interview_detector.py     Classifies + extracts interview details via Gemini
├── notifier.py               Terminal approve/reject/view prompt for interviews
├── calendar_handler.py       Adds calendar events in the user's own timezone
├── confirmation_sender.py    Drafts, edits, and sends the confirmation reply
├── tracker.py                Appends outcomes to applications.json
├── input_utils.py            Timeout-bounded input() so a silent terminal never
│                               freezes the whole scheduler
│
├── users/                    One subfolder per user — all runtime data lives here
│   ├── opy/
│   │   ├── .env
│   │   ├── credentials.json
│   │   ├── token.pickle
│   │   ├── user_profile.json
│   │   ├── agent_state.json
│   │   ├── search_memory.json
│   │   ├── seen_jobs.json          LinkedIn dedup list (never re-opens a tab)
│   │   ├── seen_jobs_bdjobs.json   bdjobs dedup list (expires after 14 days)
│   │   └── market_intelligence/
│   └── shanto/
│       └── (same structure)
│
├── add_user.bat              Create a new user directory and run setup for them
├── start_opy.bat             Launch Chrome + agent for user opy
├── start_shanto.bat          Launch Chrome + agent for user shanto
├── start_all.bat             Launch Chrome + agent for EVERY user in users\ at once
└── env.example               Template — copy to each user's folder and fill in
```

**How a run actually flows:**
A per-user `.bat` (or `start_all.bat`) → Chrome opens with
`--remote-debugging-port` on that user's configured port → `main.py --user
users/<name>` changes into the user directory (so all bare-filename I/O
resolves there), loads that user's `.env`, connects Playwright to that
Chrome session → checks `agent_state.json` for discovery/refinement →
enters the scheduler loop: email check every 30 min, combined LinkedIn +
bdjobs search every 4–8 randomized hours on a background thread, phase
check daily.

The job search runs on a **background thread** so a bdjobs OTP prompt or any
slow network call never blocks the 30-minute email check on the main thread.
A lock guards every mutation of the `schedule` object across threads.

---

## Multi-user support

Each user gets their own isolated directory under `users/`. Their profile,
Gmail credentials, Chrome session, search memory, seen-jobs dedup lists, and
market intelligence are all kept separate — one user's run never touches
another's data.

**Adding a new user:**

```bat
add_user.bat alice
```

This creates `users\alice\`, pauses so you can drop in `credentials.json`
for that Gmail account, then runs `main.py --user users\alice` which
auto-triggers the setup wizard because no profile exists yet.

**Starting a specific user:**

```bat
start_opy.bat
start_shanto.bat
```

Each script reads `CHROME_SESSION_DIR` and `CHROME_DEBUG_PORT` from that
user's `.env`, launches a Chrome instance on the right port, and starts
`main.py --user users\<name>` in its own terminal window.

**Starting everyone at once:**

```bat
start_all.bat
```

Iterates over every subfolder in `users\`, skips any without a
`user_profile.json`, and launches a Chrome + agent pair for each. Every user
gets their own terminal window titled with their username.

**Per-user Chrome ports:**
Because two Chrome instances can't share a debug port, each user's `.env`
must declare a unique `CHROME_DEBUG_PORT` (e.g. opy = 9222, shanto = 9223).
`start_all.bat` and the per-user scripts read this from `.env` automatically.

---

## Setup

### 1. Prerequisites

- Python 3.10+
- Google Chrome
- A Gmail account per user
- A [Gemini API key](https://aistudio.google.com/apikey) per user (free tier)
- A bdjobs.com account (optional — only needed for the bdjobs pipeline)
- A LinkedIn account, logged in via each user's Chrome profile

### 2. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 3. Google Cloud — Gmail & Calendar API

For **each user**:

1. Go to [Google Cloud Console](https://console.cloud.google.com), create a project.
2. Enable **Gmail API** and **Google Calendar API**.
3. Create OAuth credentials → Application type **Desktop app**.
4. Download the JSON, rename it to `credentials.json`, place it in
   `users\<username>\credentials.json`.
5. The first time that user's agent runs, it'll open a browser for OAuth
   consent — this creates `token.pickle` so they won't be asked again.

### 4. Configure `.env` per user

Each user needs their own `.env` inside their folder:

```bash
# users\opy\.env
GEMINI_API_KEY=your_gemini_api_key
LINKEDIN_EMAIL=your_linkedin_email
LINKEDIN_PASSWORD=your_linkedin_password
BDJOBS_EMAIL=your_bdjobs_email
CHROME_DEBUG_PORT=9222          # unique per user
CHROME_SESSION_DIR=C:\chrome_opy_session
```

```bash
# users\shanto\.env
GEMINI_API_KEY=shanto_gemini_key
...
CHROME_DEBUG_PORT=9223          # different port!
CHROME_SESSION_DIR=C:\chrome_shanto_session
```

You can also set `BDJOBS_SEEN_EXPIRY_DAYS` in a user's `.env` to override
the default 14-day seen-jobs expiry for bdjobs listings.

> **Never commit `.env` files.** They are gitignored. If you ever paste their
> contents somewhere by accident, rotate those credentials immediately.

### 5. Run the setup wizard

For the first user:

```bat
add_user.bat opy
```

For subsequent users:

```bat
add_user.bat shanto
```

Or run setup manually for an existing directory:

```bash
python main.py --user users\alice
```

If no `user_profile.json` exists, `main.py` auto-triggers `setup.py` before
starting the agent. The wizard asks for name, email, country, city, timezone,
CV, interests, roles/technologies to avoid, and remote/local preference.
Gemini analyzes the CV to extract skills, experience level, and suggested
roles, and generates (or reuses) a market-intelligence file for the user's
country.

To change anything later:

```bash
python update_profile.py --user users\alice
```

Lets you update interests, avoid-list, locations, name, or force-regenerate
AI analysis / market intelligence. Any saved change resets the agent to
discovery phase so its strategy re-tunes from the new profile.

### 6. Start the agent

Single user:

```bat
start_opy.bat
```

All users at once:

```bat
start_all.bat
```

**Log into LinkedIn manually in each user's Chrome window the first time.**
After that, sessions persist in their respective `CHROME_SESSION_DIR` folders.

Leave the terminal windows open. Each agent runs continuously until closed
(`Ctrl+C` to stop cleanly).

---

## Day-to-day use

- **First run** per user takes longer — discovery-testing ~28 role/location
  combinations on both platforms before doing anything visible. This only
  happens once, or after a profile change.
- **Interview prompts** appear in each user's terminal. Respond within 5
  minutes or the invite is left unprocessed and re-offered next check — it's
  never silently dropped.
- **LinkedIn tabs** open in that user's Chrome window for manual browsing and
  applying. Each user's seen LinkedIn job IDs are tracked separately so the
  same posting never re-opens.
- **bdjobs tabs** open straight to the apply-online page for top-scoring
  matches. Check the expected-salary field and click Apply yourself. Seen
  bdjobs IDs expire after 14 days (configurable via `BDJOBS_SEEN_EXPIRY_DAYS`)
  so relisted roles re-surface automatically.
- **bdjobs login** uses a one-time code, not a password. If a session expires
  mid-run, the agent pauses and prompts you to log in and press Enter — with
  a 5-minute timeout.
- Check `users\<name>\applications.json` for a log of every interview outcome.
- Check `users\<name>\search_memory.json` to see which searches are yielding
  results.

---

## Explore mode

Run bdjobs in explore mode to collect real search-result data without opening
any apply tabs or requiring a login:

```bash
python bdjobs_source.py --explore
```

Results are recorded to `search_memory.json` (in the active user's directory)
so the agent's strategy tuning improves even from a dry run. Seen-jobs dedup
is not updated in this mode, so the same listings will re-appear in a real run.

---

## Design decisions worth knowing about

- **One shared, rate-limited Gemini call point.** Every module — email
  classification, job scoring, strategy generation, borderline-title batching,
  discovery, refinement — routes through `cv_brain._call_gemini()`, which
  enforces a minimum gap between calls. This prevents two independent Gemini
  clients blowing through the free-tier 15 req/min limit when email and job
  search loops fire close together.
- **Borderline-title batch queue.** Ambiguous job titles that need Gemini
  review are queued during a search session and sent in a single batched call
  (`flush_match_queue`), keyed by `title|company` so two postings with the
  same title at different companies each get their own verdict.
- **Job search on a background thread.** The email check (every 30 min) and
  the job search (every 4–8 h) both originate from the same main-thread
  scheduler loop. Putting job search on a daemon thread means a slow bdjobs
  OTP prompt or a hung Playwright call can never block the next email check.
  A `threading.Lock` guards all `schedule` mutations across threads.
- **All user data under `users/<name>/`.** `main.py --user` changes the
  working directory to the user folder before any module imports that touch
  the filesystem — so every bare-filename open (`user_profile.json`,
  `seen_jobs.json`, etc.) resolves inside that user's folder automatically,
  with no per-module path-rewriting needed.
- **Auto-setup on first run.** `main.py` checks for `user_profile.json` on
  startup and runs `setup.py` automatically if it's missing, so
  `add_user.bat <name>` is the only command a new user ever needs.
- **Timezone comes from your profile, not a hardcoded string.** Missing or
  invalid timezone falls back to UTC with a visible warning.
- **Your name in confirmation emails comes from `user_profile.json` only.**
  Missing name gives an explicit terminal warning rather than a silent
  generic sign-off.
- **LinkedIn's logged-in search UI renders jobs as a virtual list** that
  doesn't expose most listings to the DOM even on scroll. The guest API
  endpoint (`/jobs-guest/jobs/api/seeMoreJobPostings/search`) returns real
  scrapable HTML instead, which is what `linkedin_handler.py` actually uses.
- **bdjobs apply-tabs are capped at 3 per session and gated at score ≥ 55.**
  A weak session opens zero tabs rather than opening tabs for the least-bad
  options. The cap exists to stay inside human-like usage patterns.
- **Processed interview IDs persist to disk** (`processed_ids.json` inside
  each user's directory), so restarting the agent doesn't re-surface
  interviews already confirmed or rejected.

---

## A note on platform risk

LinkedIn's User Agreement explicitly prohibits bots and automated scraping.
This agent minimizes that risk by attaching to your own already-logged-in
Chrome session (not a fresh automated browser), keeping search volume low
and randomized, and never automating the apply step. bdjobs.com appears to
have far lighter anti-automation infrastructure, but "weaker detection" isn't
the same as "explicitly permitted" — read their terms before relying on this
long-term. Regardless of platform, this tool keeps a human in the loop for
every irreversible action (sending an email, submitting an application) by
design, not as an afterthought.

---

## Requirements

See `requirements.txt`. Core dependencies: `playwright`, `python-dotenv`,
`google-genai`, `google-api-python-client`, `google-auth-oauthlib`,
`google-auth-httplib2`, `pytz`, `schedule`.
