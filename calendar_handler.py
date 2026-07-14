from datetime import datetime, timedelta
import json
import os
import pytz
from gmail_handler import get_service
from input_utils import read_input_with_timeout, DEFAULT_TIMEOUT_SECONDS


PROFILE_FILE = os.path.join(os.getcwd(), 'user_profile.json')
_FALLBACK_TIMEZONE = 'UTC'


def get_user_timezone():
    """Read the candidate's timezone from user_profile.json. This used to be
    hardcoded to 'Asia/Dhaka', which silently produced wrong calendar times
    for anyone outside Bangladesh. Falls back to UTC with an explicit warning
    (never silently) if the profile is missing the field or the value isn't
    a real pytz timezone, so a bad/missing config is visible instead of
    quietly scheduling interviews at the wrong hour."""
    try:
        with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
            profile = json.load(f)
        tz_name = profile.get('timezone')
    except (FileNotFoundError, json.JSONDecodeError):
        tz_name = None

    if not tz_name:
        print(f"⚠️  No 'timezone' set in {PROFILE_FILE} — falling back to {_FALLBACK_TIMEZONE}.")
        print(f"   Add e.g. \"timezone\": \"Asia/Dhaka\" to {PROFILE_FILE} to fix this.")
        return pytz.timezone(_FALLBACK_TIMEZONE)

    try:
        return pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        print(f"⚠️  '{tz_name}' in {PROFILE_FILE} isn't a valid timezone — falling back to {_FALLBACK_TIMEZONE}.")
        print(f"   Use an IANA name like 'Asia/Dhaka' or 'America/New_York'.")
        return pytz.timezone(_FALLBACK_TIMEZONE)


def parse_datetime(date_str, time_str):
    """Parse ISO format date (YYYY-MM-DD) and 24hr time (HH:MM) from AI extraction"""
    try:
        return datetime.strptime(f"{date_str.strip()} {time_str.strip()}", "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return None


def add_to_calendar(interview_details):
    _, calendar = get_service()

    print(f"\n📅 Adding interview to calendar...")

    # Try to parse date and time from AI extraction
    start_datetime = parse_datetime(
        interview_details['interview_date'],
        interview_details['interview_time']
    )

    # If parsing failed (e.g. AI said "Not specified"), ask user to enter manually
    if not start_datetime:
        print(f"\n⚠️  Could not auto-parse date/time from email.")
        print(f"   Extracted Date: {interview_details['interview_date']}")
        print(f"   Extracted Time: {interview_details['interview_time']}")

        date_input = read_input_with_timeout("\nEnter interview date (YYYY-MM-DD): ")
        if date_input is None:
            print(f"\n⌛ No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                  f"skipping calendar entry.")
            return False
        time_input = read_input_with_timeout("Enter interview time (24hr, e.g. 14:30): ")
        if time_input is None:
            print(f"\n⌛ No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                  f"skipping calendar entry.")
            return False

        start_datetime = parse_datetime(date_input.strip(), time_input.strip())

        if not start_datetime:
            print("❗ Could not parse date/time. Skipping calendar entry.")
            return False

    # Interview duration — default 1 hour
    end_datetime = start_datetime + timedelta(hours=1)

    # Localize to the candidate's own timezone (from user_profile.json)
    user_tz = get_user_timezone()
    start_localized = user_tz.localize(start_datetime)
    end_localized = user_tz.localize(end_datetime)

    # Build event description
    description = f"""
🏢 Company: {interview_details['company']}
📧 Contact: {interview_details['sender']}
📍 Location: {interview_details['location']}
🔗 Meeting Link: {interview_details['meeting_link']}

--- Original Email ---
{interview_details['body'][:500]}...
    """.strip()

    # Build calendar event — conferenceData is added separately below so we
    # never pass an empty dict for it (causes Google Calendar API 400 error)
    event = {
        'summary': f"Interview - {interview_details['company']}",
        'location': interview_details['location'],
        'description': description,
        'start': {
            'dateTime': start_localized.isoformat(),
            'timeZone': str(user_tz),
        },
        'end': {
            'dateTime': end_localized.isoformat(),
            'timeZone': str(user_tz),
        },
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'email', 'minutes': 24 * 60},  # 1 day before
                {'method': 'popup', 'minutes': 60},        # 1 hour before
                {'method': 'popup', 'minutes': 15},        # 15 mins before
            ],
        },
    }

    # Only attach conferenceData when there's a real link — an empty dict here
    # with conferenceDataVersion=1 causes a 400 Bad Request from Google Calendar.
    # A manually-specified entryPoints array also needs a conferenceSolution
    # block (type 'addOn' with a name/iconUri) — without it, Google's API can
    # reject the whole insert as malformed conference data, since entryPoints
    # alone doesn't tell Calendar what kind of conferencing this is.
    meeting_link = interview_details.get('meeting_link')
    if meeting_link and meeting_link not in ('No link found', 'Not specified', ''):
        event['conferenceData'] = {
            'entryPoints': [{
                'entryPointType': 'video',
                'uri': meeting_link,
                'label': 'Join Meeting'
            }],
            'conferenceSolution': {
                'key': {'type': 'addOn'},
                'name': 'Interview Link',
                'iconUri': 'https://www.gstatic.com/images/icons/material/system/1x/videocam_googblue_48dp.png',
            },
            'conferenceId': f"interview-{abs(hash((interview_details.get('company', ''), meeting_link))) % (10**10)}",
        }

    # Add event to calendar
    event_result = calendar.events().insert(
        calendarId='primary',
        body=event,
        conferenceDataVersion=1
    ).execute()

    print(f"\n✅ Interview added to Google Calendar!")
    print(f"   Event: {event_result.get('summary')}")
    print(f"   Start: {start_localized.strftime('%d %B %Y at %I:%M %p')}")
    print(f"   End:   {end_localized.strftime('%d %B %Y at %I:%M %p')}")
    print(f"   Link:  {event_result.get('htmlLink')}")

    return True


if __name__ == '__main__':
    print("⚠️  This file only contains calendar functions.")
    print("   Run 'python main.py' to scan real emails and process interviews end-to-end.")