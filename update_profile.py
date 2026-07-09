import os
import json
import re
from google import genai
from dotenv import load_dotenv

load_dotenv()
client = genai.Client(api_key=os.getenv('GEMINI_API_KEY'))
PROFILE_FILE = 'user_profile.json'


def load_profile():
    if not os.path.exists(PROFILE_FILE):
        print("No profile found. Run setup.py first.")
        exit(1)
    with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)


def save_profile(profile, reset_phase=True):
    with open(PROFILE_FILE, 'w', encoding='utf-8') as f:
        json.dump(profile, f, indent=4)
    print("\n✅ Profile updated successfully!")

    if not reset_phase:
        # Caller explicitly opted out of a discovery reset (e.g. option 6,
        # "Regenerate market intelligence" — resetting there would kick off
        # a full discovery+refinement sweep that immediately overwrites the
        # freshly-written intel file, making the regeneration pointless).
        return

    # Reset agent phase so discovery + refinement rerun against the new profile.
    # filter_smart_queries() and market_intelligence are grounded in the OLD
    # profile's data — a profile change invalidates that baseline.
    try:
        from discovery import load_agent_state, save_agent_state, get_profile_hash
        state = load_agent_state()
        state['phase']               = 'discovery'
        state['discovery_complete']  = False
        state['refinement_complete'] = False
        state['last_profile_hash']   = get_profile_hash()
        save_agent_state(state)
        print("♻️  Agent phase reset — discovery will rerun on next start to reflect your changes.")
    except Exception as e:
        print(f"⚠️  Could not reset agent phase: {e}")


def show_menu(profile):
    print("\n" + "="*60)
    print("UPDATE PROFILE")
    print("="*60)
    print(f"\n  Name     : {profile['name']}")
    print(f"  Location : {profile['city']}, {profile['country']}")
    print(f"  Interests: {(profile.get('interests') or 'None')[:80]}...")
    print(f"  Avoid    : {profile.get('avoid_roles', 'None')}")
    print(f"  Locations: {', '.join(profile.get('locations', []))}")
    print()
    print("What would you like to update?")
    print("  [1] Add/edit additional interests")
    print("  [2] Update roles/technologies to avoid")
    print("  [3] Update work locations")
    print("  [4] Update name")
    print("  [5] Regenerate AI analysis from CV")
    print("  [6] Regenerate market intelligence")
    print("  [7] View full profile")
    print("  [8] Exit")
    print()


def update_interests(profile):
    print("\nCurrent interests:")
    print(f"  {profile.get('interests', 'None')}")
    print()
    print("Options:")
    print("  [1] Add to existing interests")
    print("  [2] Replace interests completely")
    print()
    choice = input("Choose (1/2): ").strip()

    if choice == "1":
        print("\nType your additional interests (press Enter twice when done):")
        lines = []
        while True:
            line = input()
            if line == '' and lines and lines[-1] == '':
                break
            lines.append(line)
        new_interests = '\n'.join(lines[:-1]).strip()
        if new_interests:
            existing = profile.get('interests', '')
            profile['interests'] = existing + '\n' + new_interests if existing else new_interests
            print(f"\n✅ Added new interests")
    elif choice == "2":
        print("\nType your new interests (press Enter twice when done):")
        lines = []
        while True:
            line = input()
            if line == '' and lines and lines[-1] == '':
                break
            lines.append(line)
        profile['interests'] = '\n'.join(lines[:-1]).strip()
        print(f"\n✅ Interests updated")

    # Regenerate AI analysis with new interests
    regen = input("\nRegenerate AI analysis with new interests? (y/n): ").strip().lower()
    if regen == 'y':
        regenerate_ai_analysis(profile)

    return profile


def update_avoid_roles(profile):
    print(f"\nCurrent avoid list: {profile.get('avoid_roles', 'None')}")
    print()
    print("Options:")
    print("  [1] Add to existing avoid list")
    print("  [2] Replace avoid list completely")
    print()
    choice = input("Choose (1/2): ").strip()

    new_avoid = input("\nEnter roles/technologies to avoid (comma separated): ").strip()

    if choice == "1":
        existing = profile.get('avoid_roles', '')
        if existing and existing != 'None':
            profile['avoid_roles'] = existing + ', ' + new_avoid
        else:
            profile['avoid_roles'] = new_avoid
    else:
        profile['avoid_roles'] = new_avoid

    print(f"\n✅ Avoid list updated: {profile['avoid_roles']}")
    return profile


def update_locations(profile):
    print(f"\nCurrent locations: {', '.join(profile.get('locations', []))}")
    new_locs = input("\nEnter new locations (comma separated, e.g. Remote, Dhaka): ").strip()
    locations = [l.strip() for l in new_locs.split(',') if l.strip()]
    profile['locations'] = locations
    profile['open_to_remote'] = 'Remote' in locations
    print(f"\n✅ Locations updated: {', '.join(locations)}")
    return profile


def regenerate_ai_analysis(profile):
    print("\nRegenerating AI analysis...")

    prompt = f"""Analyze this CV and extract structured information.

CV Text:
{profile.get('cv_text', '')}

Additional Interests:
{profile.get('interests', '')}

Return ONLY valid JSON, no markdown:
{{
  "skills": ["list of technical skills"],
  "experience_level": "fresh_graduate / junior / mid / senior",
  "education": "highest degree and field",
  "primary_stack": ["main technologies"],
  "relevant_signals": ["15-20 keywords for good job matches"],
  "hard_reject_keywords": ["10-15 keywords for clearly irrelevant roles"],
  "suggested_roles": ["5-6 suitable job titles"],
  "summary": "2 sentence professional summary"
}}"""

    try:
        response = client.models.generate_content(
            model='gemini-flash-lite-latest',
            contents=prompt
        )
        text = response.text.strip()
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        analysis = json.loads(text)
        profile['ai_analysis'] = analysis
        print("✅ AI analysis regenerated!")
        print(f"\n  Suggested roles: {', '.join(analysis['suggested_roles'])}")
        print(f"  Skills detected: {', '.join(analysis['skills'][:8])}")
    except Exception as e:
        print(f"❌ Regeneration failed: {e}")

    return profile


def regenerate_market_intelligence(profile):
    country = profile.get('country', 'Unknown')
    print(f"\nRegenerating market intelligence for {country}...")

    prompt = f"""You are a job market expert. Create market intelligence for job seekers in {country}.

Cover:
1. Tech roles in strong local demand
2. Tech roles better searched remotely
3. Technologies/domains to avoid locally
4. Entry-level role naming conventions in {country}
5. Growing sectors worth targeting
6. Country-specific job search advice

Format as plain text with clear sections.
Write as instructions for a job search AI agent.
Do NOT include generic advice — be specific to {country}."""

    try:
        response = client.models.generate_content(
            model='gemini-flash-lite-latest',
            contents=prompt
        )
        intel = response.text.strip()

        os.makedirs('market_intelligence', exist_ok=True)
        intel_file = f"market_intelligence/{country.lower().replace(' ', '_')}.txt"

        with open(intel_file, 'w', encoding='utf-8') as f:
            f.write(f"# Market Intelligence — {country}\n")
            f.write(f"# Regenerated by update_profile.py\n\n")
            f.write(intel)

        profile['market_intel_file'] = intel_file
        print(f"✅ Market intelligence regenerated and saved to {intel_file}")

    except Exception as e:
        print(f"❌ Regeneration failed: {e}")
        # Don't use hardcoded fallback — just leave existing file
        print("   Keeping existing market intelligence file.")

    return profile


def view_full_profile(profile):
    print("\n" + "="*60)
    print("FULL PROFILE")
    print("="*60)
    print(json.dumps({
        k: v for k, v in profile.items()
        if k not in ('cv_text',)  # Skip CV text — too long
    }, indent=2))


def main():
    profile = load_profile()

    while True:
        show_menu(profile)
        choice = input("Enter choice (1-8): ").strip()

        if choice == '1':
            profile = update_interests(profile)
            save_profile(profile)
        elif choice == '2':
            profile = update_avoid_roles(profile)
            save_profile(profile)
        elif choice == '3':
            profile = update_locations(profile)
            save_profile(profile)
        elif choice == '4':
            profile['name'] = input("\nEnter new name: ").strip()
            save_profile(profile)
        elif choice == '5':
            profile = regenerate_ai_analysis(profile)
            save_profile(profile)
        elif choice == '6':
            profile = regenerate_market_intelligence(profile)
            # reset_phase=False: a market-intel regen doesn't invalidate the
            # profile itself, and resetting would kick off a discovery sweep
            # that immediately overwrites the file we just wrote.
            save_profile(profile, reset_phase=False)
        elif choice == '7':
            view_full_profile(profile)
        elif choice == '8':
            print("\nExiting...")
            break
        else:
            print("Invalid choice.")


if __name__ == '__main__':
    main()