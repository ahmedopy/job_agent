import sys
import os
import argparse

# ── User directory resolution ──────────────────────────────────────────────
# Must happen before any relative-path file I/O or module imports that touch
# the filesystem, so every 'seen_jobs.json', 'user_profile.json', etc. that
# the codebase opens as a bare filename resolves inside the user's own directory.
_parser = argparse.ArgumentParser(add_help=False)
_parser.add_argument('--user', default=None,
                     help='Path to user data directory (e.g. users/opy). '
                          'If omitted the current working directory is used.')
_args, _ = _parser.parse_known_args()

if _args.user:
    user_dir = os.path.abspath(_args.user)
    if not os.path.isdir(user_dir):
        print(f"❌  --user directory not found: {user_dir}")
        sys.exit(1)
    os.chdir(user_dir)
    print(f"📁 Running as user: {os.path.basename(user_dir)}  ({user_dir})")

# Load .env from user directory immediately — BEFORE any other module imports.
# cv_brain.py, setup.py, etc. all call load_dotenv() at module level, which
# only works if the correct .env is already in the environment by then.
from dotenv import load_dotenv
load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)

import time
import schedule
import random
import threading
import json
from interview_detector import scan_for_interviews, mark_email_read
from notifier import notify_and_confirm
from calendar_handler import add_to_calendar
from confirmation_sender import preview_and_send
from tracker import track_application
from search_memory import backfill_classifications

PROCESSED_IDS_FILE = os.path.join(os.getcwd(), 'processed_ids.json')


def load_processed_ids():
    """Load the set of already-handled email IDs from disk so restarts
    don't re-process interviews that were already confirmed/skipped."""
    if os.path.exists(PROCESSED_IDS_FILE):
        with open(PROCESSED_IDS_FILE, 'r') as f:
            return set(json.load(f))
    return set()


def save_processed_ids(ids):
    with open(PROCESSED_IDS_FILE, 'w') as f:
        json.dump(sorted(ids), f)


# Track already processed emails so we don't process them twice.
# Loaded from disk so restarts don't re-send calendar invites / confirmation emails.
processed_ids = load_processed_ids()

# The `schedule` library isn't documented as thread-safe. Now that job search
# runs on a background thread (see run_job_search_once_background below)
# while the main thread's loop keeps calling schedule.run_pending() every
# minute, any place that MUTATES the schedule (clear/every) from off the
# main thread needs to go through this lock, and the main loop's run_pending()
# call is wrapped in it too, so a mutation never happens mid-iteration.
schedule_lock = threading.Lock()

# Guards against two job-search runs overlapping — e.g. if a run is still
# waiting on a bdjobs OTP response when its own next scheduled trigger fires.
job_search_running = threading.Event()


def safe_call(func, label):
    """Run a scheduled job with a catch-all around it. The `schedule` library
    propagates exceptions out of run_pending() and kills the whole loop —
    _run_job_search_once_impl() already avoids this for the job-search path
    via try/finally, but run_agent() and run_daily_phase_check() run directly
    on the main thread with no such guard, so a single transient Gmail/Gemini/
    Calendar error would take down the entire long-running process. This
    wraps any main-thread scheduled job the same way, logging and continuing
    instead of crashing."""
    def _wrapped():
        try:
            func()
        except Exception as e:
            print(f"\n❌ [{label}] Unhandled error this run — continuing "
                  f"(will retry next scheduled time): {e}")
    return _wrapped


def run_agent():
    print("\n" + "="*60)
    print("🤖 JOB APPLICATION AGENT RUNNING")
    print("="*60)

    # Step 1 — Scan emails for interviews
    interviews = scan_for_interviews()

    if not interviews:
        print("\n📭 No new interview invitations found.")
        return

    # Step 2 — Process each interview found
    for interview in interviews:
        email_id = interview['email_id']

        # Skip already processed emails
        if email_id in processed_ids:
            print(f"\n⏭️  Already processed: {interview['subject']}")
            continue

        # Step 3 — Notify and ask for approval
        decision = notify_and_confirm(interview)

        if decision == 'confirm':
            # Step 4 — Add to calendar
            calendar_success = add_to_calendar(interview)

            # Step 5 — Send confirmation email
            if calendar_success:
                preview_and_send(interview)

            # Step 6 — Track it
            track_application({
                'company': interview['company'],
                'status': 'Interview Confirmed',
                'date': interview['interview_date'],
                'time': interview['interview_time'],
                'location': interview['location'],
                'email_id': email_id
            })

            # A real decision was made — safe to mark read now.
            mark_email_read(email_id)

        elif decision == 'reject':
            # Track as skipped
            track_application({
                'company': interview['company'],
                'status': 'Interview Skipped',
                'date': interview['interview_date'],
                'time': interview['interview_time'],
                'location': interview['location'],
                'email_id': email_id
            })

            # A real decision was made — safe to mark read now.
            mark_email_read(email_id)

        if decision == 'deferred':
            # Nobody was at the keyboard to respond in time. Deliberately do
            # NOT mark this as processed — leaving it unprocessed means the
            # next 30-min run offers it again, instead of the invite being
            # silently discarded because the prompt timed out.
            print(f"\n⌛ Leaving '{interview['subject']}' unprocessed — will re-offer next check.")
            continue

        # Mark as processed and persist immediately so a crash mid-loop
        # doesn't cause the next restart to re-process this email.
        processed_ids.add(email_id)
        save_processed_ids(processed_ids)

    print("\n✅ Agent run complete!")


def run_job_search_once_background():
    """Entry point used at startup and by the scheduler. Launches the actual
    job search on a background thread instead of running it inline, so a
    bdjobs OTP prompt (or anything else slow) can never block run_agent()'s
    30-minute email check, which fires from this same main thread's loop."""
    if job_search_running.is_set():
        print("\n⏭️  Job search already running in the background — skipping this trigger.")
        return

    thread = threading.Thread(target=_run_job_search_once_impl, daemon=True)
    thread.start()


def _run_job_search_once_impl():
    """The actual blocking work — runs on a background thread. Generates the
    search strategy ONCE with cv_brain, then feeds the same (queries, strategy)
    to both LinkedIn and bdjobs so Gemini's strategy call isn't duplicated
    across sources. Reschedules itself with a new random gap when done."""
    job_search_running.set()
    try:
        from cv_brain import get_search_queries
        from linkedin_handler import search_linkedin_jobs
        from bdjobs_source import search_bdjobs_jobs

        queries, strategy = get_search_queries()

        print("\n🔗 Running LinkedIn search...")
        search_linkedin_jobs(queries, strategy)

        print("\n🔗 Running bdjobs search...")
        search_bdjobs_jobs(queries, strategy)
    finally:
        # Reschedule even if something above raised, so one bad run doesn't
        # silently kill all future job searches — and clear the running flag
        # last, protected by the same lock used everywhere else that touches
        # `schedule`.
        with schedule_lock:
            schedule.clear('job_search')
            schedule_next_job_search()
        job_search_running.clear()


def schedule_next_job_search():
    """Schedule next combined LinkedIn+bdjobs search with a random 4-8 hour gap.
    Caller is responsible for holding schedule_lock if called after the main
    loop has started."""
    gap_minutes = random.randint(240, 480)
    hours = gap_minutes // 60
    mins = gap_minutes % 60
    print(f"\n⏰ Next job search (LinkedIn + bdjobs) scheduled in {hours}h {mins}m")
    schedule.every(gap_minutes).minutes.do(run_job_search_once_background).tag('job_search')


def run_daily_phase_check():
    """check_and_handle_phase() only ran once, at startup, before the scheduler
    loop even began — so in a long-running process (which is the whole point
    of this agent), the mini re-discovery interval in discovery.py would NEVER
    actually fire again, no matter how short the interval was set to. This
    schedules the same check to genuinely recur, so REDISCOVERY_INTERVAL_DAYS
    actually means something once the agent's been running for days/weeks
    without a restart."""
    from discovery import check_and_handle_phase
    check_and_handle_phase()


def start_agent():
    print("🚀 Job Application Agent Started!")
    print("   📧 Checking emails every 30 minutes")
    print("   🔍 LinkedIn + bdjobs search every 4-8 hours (randomized, shared strategy)")
    print("   🔄 Re-discovery phase check runs daily (see discovery.py)")
    print("   Press Ctrl+C to stop.\n")

    # Re-score existing search_memory entries with the current classifier
    # logic before anything reads them (e.g. filter_smart_queries). Cheap
    # and idempotent — only rewrites entries whose classification changed.
    backfill_classifications()

    # Phase check — runs discovery/refinement if needed before anything else.
    # In normal mode this is near-instant (just reads agent_state.json).
    # In discovery/refinement mode it blocks until complete, then continues.
    safe_call(run_daily_phase_check, 'phase-check')()

    # Run email agent immediately on start
    safe_call(run_agent, 'email-check')()

    # Kick off the combined job search on a background thread immediately —
    # NOT inline, so if bdjobs needs an OTP right away it doesn't block
    # everything below (scheduling email checks, entering the main loop).
    run_job_search_once_background()

    # Schedule email check every 30 minutes
    schedule.every(30).minutes.do(safe_call(run_agent, 'email-check'))

    # Schedule first combined job search with random gap
    with schedule_lock:
        schedule_next_job_search()

    # Schedule the phase/re-discovery check to actually recur daily —
    # not just once at process startup (see run_daily_phase_check docstring)
    schedule.every(24).hours.do(safe_call(run_daily_phase_check, 'phase-check'))

    while True:
        with schedule_lock:
            schedule.run_pending()
        time.sleep(60)


if __name__ == '__main__':
    # Auto-run setup if this user directory has no profile yet.
    # This means `python main.py --user users/alice` is all you ever need —
    # first run does setup, subsequent runs go straight to the agent.
    if not os.path.exists(os.path.join(os.getcwd(), 'user_profile.json')):
        print("📋 No profile found for this user — running setup wizard first...\n")
        from setup import setup_wizard
        setup_wizard()
        # After setup the profile exists; fall through to start_agent()
        # only if setup completed (setup_wizard() saves the file on success).
        if not os.path.exists(os.path.join(os.getcwd(), 'user_profile.json')):
            print("\n⚠️  Setup did not complete — exiting.")
            sys.exit(0)
        print("\n✅ Setup complete — starting agent...\n")

    start_agent()