import os
import json
import re
import sys
import pytz
from google import genai
from dotenv import load_dotenv

# ── User folder resolution ─────────────────────────────────────────────────
# Accept --user <path> so each user's .env, profile, and market intelligence
# stay inside their own folder (e.g. users\opy) instead of the project root.
_user_dir = '.'
for i, arg in enumerate(sys.argv[1:], 1):
    if arg == '--user' and i < len(sys.argv):
        _user_dir = sys.argv[i + 1]
        break
    elif arg.startswith('--user='):
        _user_dir = arg.split('=', 1)[1]
        break

_user_dir = os.path.abspath(_user_dir)
os.makedirs(_user_dir, exist_ok=True)

# Load .env from the user folder, not the project root
load_dotenv(os.path.join(_user_dir, '.env'))
client = genai.Client(api_key=os.getenv('GEMINI_API_KEY'))

PROFILE_FILE = os.path.join(_user_dir, 'user_profile.json')
MARKET_INTEL_DIR = os.path.join(_user_dir, 'market_intelligence')


def clear():
    os.system('cls' if os.name == 'nt' else 'clear')


def print_header():
    print("=" * 60)
    print("   JOB HUNT AGENT — SETUP WIZARD")
    print("=" * 60)
    print()


def ask(question, required=True, default=None):
    """Ask a question and return the answer"""
    if default:
        prompt = f"{question} [{default}]: "
    else:
        prompt = f"{question}: "

    while True:
        answer = input(prompt).strip()
        if not answer and default:
            return default
        if not answer and required:
            print("   This field is required. Please enter a value.")
            continue
        return answer


def ask_multiline(question):
    """Ask for multiline input"""
    print(f"{question}")
    print("   (Press Enter twice when done)\n")
    lines = []
    while True:
        line = input()
        if line == '' and lines and lines[-1] == '':
            break
        lines.append(line)
    return '\n'.join(lines[:-1]).strip()


def ask_yes_no(question, default='yes'):
    """Ask a yes/no question"""
    options = '[Y/n]' if default == 'yes' else '[y/N]'
    while True:
        answer = input(f"{question} {options}: ").strip().lower()
        if not answer:
            return default == 'yes'
        if answer in ('y', 'yes'):
            return True
        if answer in ('n', 'no'):
            return False
        print("   Please enter 'y' or 'n'")


_COMMON_TIMEZONES = {
    'bangladesh': 'Asia/Dhaka', 'india': 'Asia/Kolkata', 'pakistan': 'Asia/Karachi',
    'sri lanka': 'Asia/Colombo', 'nepal': 'Asia/Kathmandu',
    'uk': 'Europe/London', 'united kingdom': 'Europe/London',
    'usa': 'America/New_York', 'united states': 'America/New_York', 'us': 'America/New_York',
    'canada': 'America/Toronto', 'australia': 'Australia/Sydney',
    'uae': 'Asia/Dubai', 'united arab emirates': 'Asia/Dubai',
    'singapore': 'Asia/Singapore', 'malaysia': 'Asia/Kuala_Lumpur',
    'germany': 'Europe/Berlin', 'france': 'Europe/Paris', 'netherlands': 'Europe/Amsterdam',
}


def guess_timezone(country):
    """Best-effort IANA timezone default from a free-text country name, used
    only to pre-fill the setup prompt — the user still confirms/overrides it."""
    return _COMMON_TIMEZONES.get(country.strip().lower())


def ask_timezone(country):
    """calendar_handler.py reads profile['timezone'] and silently falls back
    to UTC (with only a console warning) if it's missing — the wizard used to
    never collect this field at all, so every fresh setup got UTC-scheduled
    interview invites unless someone hand-edited user_profile.json afterward.
    This asks for it explicitly, validated against pytz."""
    default_tz = guess_timezone(country) or 'UTC'
    while True:
        tz_name = ask(
            "Your IANA timezone (e.g. Asia/Dhaka, America/New_York) — "
            "used to schedule interview calendar events correctly",
            default=default_tz
        )
        try:
            pytz.timezone(tz_name)
            return tz_name
        except pytz.UnknownTimeZoneError:
            print(f"   '{tz_name}' isn't a recognized IANA timezone name. "
                  f"See https://en.wikipedia.org/wiki/List_of_tz_database_time_zones")


def analyze_cv_with_ai(cv_text, interests):
    """Use Gemini to extract structured info from CV"""
    print("\n   Analyzing your CV with AI...")

    prompt = f"""Analyze this CV and the candidate's stated interests to extract structured information.

CV Text:
{cv_text}

Candidate's stated interests and preferences (raw text — interpret intent, do not copy verbatim):
{interests}

Return ONLY valid JSON, no markdown:
{{
  "skills": ["list of technical skills extracted from CV"],
  "experience_level": "fresh_graduate / junior / mid / senior",
  "education": "highest degree and field",
  "primary_stack": ["main technologies they use"],
  "relevant_signals": ["15-25 words/phrases that appear in actual JOB TITLES for this person — not skill names or CV keywords. These are words the agent uses to filter job title strings, so they must be words that actually appear in job titles. Include: role words (Developer, Engineer, Analyst, Researcher, Intern), tech-specific title phrases (React Developer, Python Engineer, ML Engineer, Data Analyst, Full Stack Developer, Software Engineer, AI Engineer), and entry-level variants (Junior Developer, Graduate Trainee, Intern). If experience_level is fresh_graduate, include intern and trainee variants. Do NOT include: skill names like Neural Networks, Unsupervised Learning, MERN Stack, Model Optimization — these appear in job descriptions, never in job titles."],
  "hard_reject_keywords": ["10-15 keywords indicating clearly irrelevant roles for this person. IMPORTANT: never include career-level words such as 'junior', 'entry', 'entry-level', 'associate', 'fresher', 'graduate', 'trainee', 'intern', 'internship', or 'senior' here — these describe seniority, not role fit, and including them would silently block entire categories of jobs the candidate should be seeing. Only include domain/function words that are genuinely irrelevant (e.g. 'sales', 'hr', 'accounting', 'driver', 'nurse') for THIS candidate's profile."],
  "suggested_roles": ["5-6 most suitable job titles based on CV and interests. If experience_level is fresh_graduate or the candidate otherwise has limited professional experience, at least 1-2 of these MUST be internship/trainee variants of their core roles (e.g. 'Machine Learning Intern', 'Software Engineering Internship', 'Data Science Trainee') — derived from THIS candidate's own stack/interests, not generic titles. This field is used directly as a fallback search query list if the main strategy generator fails, so it must independently reflect internship suitability rather than relying on relevant_signals alone. Omit internship variants entirely if the candidate already has significant professional experience."],
  "career_tracks": [
    {{
      "name": "short track label derived from the candidate's skills and interests (e.g. 'AI / LLM Engineering', 'Software Engineering', 'Data Science')",
      "priority": "integer 1-100 — distribute across tracks based on how much of the CV and interests actually supports each; two equally strong tracks both get 50",
      "target_roles": ["4-6 real job title variants companies actually use for this track — derived from THIS candidate's stack, not generic"]
    }}
  ],
  "employment_types": ["list only types the candidate is open to, inferred from experience level and stated preferences — e.g. Full-time, Internship, Trainee, Contract"],
  "company_preference": ["2-4 company types that genuinely match this candidate's profile and stated interests"],
  "summary": "2 sentence professional summary of the candidate"
}}"""

    try:
        response = client.models.generate_content(
            model='gemini-flash-lite-latest',
            contents=prompt
        )
        text = response.text.strip()
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        return json.loads(text)
    except Exception as e:
        print(f"   AI analysis failed: {e}")
        return None


def load_market_intelligence_for_country(country):
    """Load or create market intelligence for the user's country"""
    os.makedirs(MARKET_INTEL_DIR, exist_ok=True)

    # Check if we have a pre-built file for this country
    country_file = os.path.join(
        MARKET_INTEL_DIR,
        f"{country.lower().replace(' ', '_')}.txt"
    )

    if os.path.exists(country_file):
        print(f"   Loading market intelligence for {country}...")
        return country_file

    # Generate market intelligence for this country using Gemini
    print(f"   Generating market intelligence for {country}...")

    prompt = f"""You are a job market expert. Create a market intelligence file for job seekers in {country}.

Cover:
1. What tech roles are in strong demand locally
2. What tech roles are better searched remotely (global market)
3. What technologies/domains to avoid (low demand locally)
4. Entry-level role naming conventions used by companies in {country}
5. Growing sectors worth targeting
6. Any country-specific job search advice

Format as plain text with clear sections. Be specific and practical.
Write it as instructions for a job search AI agent."""

    try:
        response = client.models.generate_content(
            model='gemini-flash-lite-latest',
            contents=prompt
        )
        intel = response.text.strip()

        with open(country_file, 'w', encoding='utf-8') as f:
            f.write(f"# Market Intelligence — {country}\n")
            f.write(f"# Auto-generated by Job Hunt Agent Setup\n\n")
            f.write(intel)

        print(f"   Market intelligence generated and saved!")
        return country_file

    except Exception as e:
        print(f"   Could not generate market intelligence: {e}")
        # Don't use hardcoded fallback — return None and let Gemini use its own knowledge
        print(f"   Market intelligence generation failed — Gemini will use its own knowledge about {country}.")
        return None


def setup_wizard():
    profile = {} 
    clear()
    print_header()
    print("Welcome! This wizard will configure the Job Hunt Agent for you.")
    print("It should take about 5 minutes.\n")
    input("Press Enter to begin...")
    clear()

    # ─── STEP 1: Personal Info ───────────────────────────────────────
    print_header()
    print("STEP 1 of 5 — Personal Information\n")

    name = ask("Your full name")
    email = ask("Your email address")
    country = ask("Your country (e.g. Bangladesh, India, UK)")
    city = ask("Your city (for local job searches)")
    timezone = ask_timezone(country)
    phone = ask("Your phone number (optional)", required=False, default="Not provided")

    print()
    input("Press Enter to continue...")
    clear()

    # ─── STEP 2: CV ──────────────────────────────────────────────────
    print_header()
    print("STEP 2 of 5 — Your CV\n")
    print("Options:")
    print("  [1] Paste your CV text directly")
    print("  [2] Provide path to a text file containing your CV")
    print()

    cv_choice = ask("Choose option (1 or 2)", default="1")
    cv_text = ""

    if cv_choice == "2":
        while True:
            cv_path = ask("Enter full path to your CV text file")
            if os.path.exists(cv_path):
                with open(cv_path, 'r', encoding='utf-8') as f:
                    cv_text = f.read()
                print(f"   CV loaded ({len(cv_text)} characters)")
                break
            else:
                print("   File not found. Please try again.")
    else:
        cv_text = ask_multiline("Paste your CV text below:")

    if not cv_text:
        print("   No CV provided — using minimal profile.")
        cv_text = f"Name: {name}\nEmail: {email}\nLocation: {city}, {country}"

    print()
    input("Press Enter to continue...")
    clear()

    # ─── STEP 3: Interests & Preferences ─────────────────────────────
    print_header()
    print("STEP 3 of 5 — Job Preferences\n")

    interests = ask_multiline(
        "What are your interests NOT already on your CV?\n"
        "   (e.g. AI automation, cloud security, open source, fintech)"
    )

    print()
    avoid_roles = ask(
        "Any specific roles or technologies to avoid?",
        required=False,
        default="None"
    )

    print()
    input("Press Enter to continue...")
    clear()

    # ─── STEP 4: Location Preferences ────────────────────────────────
    print_header()
    print("STEP 4 of 5 — Location Preferences\n")

    open_to_remote = ask_yes_no("Are you open to remote work?", default='yes')
    open_to_local = ask_yes_no(
        f"Are you open to on-site/hybrid roles in {city}?",
        default='yes'
    )

    locations = []
    if open_to_remote:
        locations.append("Remote")
    if open_to_local:
        locations.append(city)

    if not locations:
        print("   At least one location required — defaulting to Remote.")
        locations = ["Remote"]

    print()
    input("Press Enter to continue...")
    clear()

    # ─── STEP 5: AI Analysis ─────────────────────────────────────────
    print_header()
    print("STEP 5 of 5 — AI Analysis\n")
    print("Analyzing your CV and generating your profile...\n")

    cv_analysis = analyze_cv_with_ai(cv_text, interests)

    if not cv_analysis:
        print("   AI analysis failed — using basic profile.")
        cv_analysis = {
            "skills": [],
            "experience_level": "junior",
            "education": "Not specified",
            "primary_stack": [],
            "relevant_signals": ["software", "developer", "engineer", "junior", "intern"],
            "hard_reject_keywords": ["manager", "sales", "hr", "finance", "driver",
                                      "nurse", "accountant", "teacher", "chef"],
            # ^ domain/function words only — never career-level words (junior,
            # senior, intern, etc.) since those would silently block the whole
            # seniority tier the candidate is targeting.
            # Includes a generic "Intern" variant alongside the full-time titles —
            # this fallback profile has no real CV data to judge experience level
            # from, so it can't confidently target internships specifically, but
            # omitting them entirely would silently exclude fresh-grad users who
            # hit this fallback path (e.g. due to a Gemini API failure).
            "suggested_roles": ["Software Engineer", "Developer", "Software Engineering Intern"],
            "summary": f"{name} is a job seeker looking for opportunities."
        }

    # Generate market intelligence for their country
    market_intel_file = load_market_intelligence_for_country(country)

    # Build structured interests from AI analysis (career_tracks, employment_types,
    # company_preference). Gemini derives these from the CV + raw user text, so
    # the agent always sees clean structured intent rather than the user's verbatim
    # phrasing (which may contain contradictory or over-restrictive language).
    structured_interests = {
        "primary_goal": "Maximize probability of getting a suitable technical job opportunity.",
        "career_tracks": cv_analysis.pop("career_tracks", []),
        "employment_types": cv_analysis.pop("employment_types", ["Full-time"]),
        "company_preference": cv_analysis.pop("company_preference", []),
    }
    # Keep raw text for reference / re-analysis, but not as the live search input
    raw_interests_text = interests

    # Build final profile
    profile = {
        "name": name,
        "email": email,
        "country": country,
        "city": city,
        "timezone": timezone,
        "phone": phone,
        "cv_text": cv_text,
        "interests": structured_interests,
        "raw_interests_text": raw_interests_text,
        "avoid_roles": avoid_roles,
        "locations": locations,
        "open_to_remote": open_to_remote,
        "open_to_local": open_to_local,
        "market_intel_file": market_intel_file,
        "ai_analysis": cv_analysis,
        "setup_complete": True
    }

    # Show summary
    print("\n" + "="*60)
    print("PROFILE SUMMARY")
    print("="*60)
    print(f"\n  Name        : {name}")
    print(f"  Location    : {city}, {country}")
    print(f"  Timezone    : {timezone}")
    print(f"  Experience  : {cv_analysis['experience_level']}")
    print(f"  Education   : {cv_analysis['education']}")
    print(f"  Summary     : {cv_analysis['summary']}")
    print(f"\n  Primary Stack:")
    for s in cv_analysis['primary_stack']:
        print(f"    - {s}")
    print(f"\n  Suggested Roles:")
    for r in cv_analysis['suggested_roles']:
        print(f"    - {r}")
    print(f"\n  Locations   : {', '.join(locations)}")
    print("="*60)

    print()
    confirmed = ask_yes_no("\nDoes this look correct?", default='yes')

    if not confirmed:
        print("\nWhat would you like to edit?")
        print("  [1] Edit suggested roles")
        print("  [2] Edit locations")
        print("  [3] Edit skills/stack")
        print("  [4] Start over completely")
        print()

        edit_choice = ask("Enter choice (1/2/3/4)", default="1")

        if edit_choice == "1":
            print("\nCurrent suggested roles:")
            roles = cv_analysis['suggested_roles']
            for i, r in enumerate(roles, 1):
                print(f"  [{i}] {r}")
            print()
            print("Options:")
            print("  - Type a number to remove that role (e.g. '4')")
            print("  - Type 'add: Role Name' to add a new role")
            print("  - Type 'done' when finished")
            print()

            while True:
                action = input("Action: ").strip()
                if action.lower() == 'done':
                    break
                elif action.lower().startswith('add:'):
                    new_role = action[4:].strip()
                    if new_role:
                        roles.append(new_role)
                        print(f"   ✅ Added: {new_role}")
                elif action.isdigit():
                    idx = int(action) - 1
                    if 0 <= idx < len(roles):
                        removed = roles.pop(idx)
                        print(f"   ❌ Removed: {removed}")
                        print("   Remaining roles:")
                        for i, r in enumerate(roles, 1):
                            print(f"     [{i}] {r}")
                else:
                    print("   Invalid input. Enter a number, 'add: Role', or 'done'")

            cv_analysis['suggested_roles'] = roles

        elif edit_choice == "2":
            print(f"\nCurrent locations: {', '.join(locations)}")
            new_locs = ask("Enter locations separated by comma (e.g. Remote, Dhaka)")
            locations = [l.strip() for l in new_locs.split(',') if l.strip()]
            profile['locations'] = locations

        elif edit_choice == "3":
            print("\nCurrent stack:", ', '.join(cv_analysis['primary_stack']))
            new_stack = ask("Enter your primary stack separated by comma")
            cv_analysis['primary_stack'] = [s.strip() for s in new_stack.split(',') if s.strip()]

        elif edit_choice == "4":
            print("\nNo problem — re-run setup.py to start over.")
            return
        
    # Save profile
    with open(PROFILE_FILE, 'w', encoding='utf-8') as f:
        json.dump(profile, f, indent=4)

    print(f"\n✅ Profile saved to {PROFILE_FILE}")

    # Initialise agent state so discovery runs on first main.py start.
    # We trigger it here (after setup) rather than inside main.py so the user
    # gets immediate feedback that the agent is learning — and so the first
    # real run is already tuned instead of starting blind.
    from discovery import run_discovery_sweep, load_agent_state, save_agent_state, get_profile_hash
    state = load_agent_state()
    state['last_profile_hash'] = get_profile_hash()
    save_agent_state(state)

    print("\n" + "="*60)
    print("SETUP COMPLETE!")
    print("="*60)

    run_now = input("\nRun discovery sweep now? This tests every role on bdjobs + LinkedIn\n"
                    "and takes ~5-10 minutes but makes your first real run much smarter. [Y/n]: ").strip().lower()
    if run_now in ('', 'y', 'yes'):
        run_discovery_sweep()
        print("\nAll done! Start the agent with start_agent.bat whenever you're ready.")
    else:
        print("\nSkipped — discovery will run automatically on your first start_agent.bat.")
        print("Next steps:")
        print("  1. Add your Gmail API credentials (credentials.json)")
        print("  2. Add your LinkedIn login to .env")
        print("  3. Double-click start_agent.bat to begin")
    print()


if __name__ == '__main__':
    setup_wizard()