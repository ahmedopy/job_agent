import json
import re
import os
from cv_brain import _call_gemini
from dotenv import load_dotenv
from gmail_handler import get_service
from email_reader import read_emails


load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)


def _mark_email_read(gmail, email_id):
    """Remove the UNREAD label from a message so it's never re-scanned next run."""
    try:
        gmail.users().messages().modify(
            userId='me',
            id=email_id,
            body={'removeLabelIds': ['UNREAD']}
        ).execute()
    except Exception as e:
        print(f"⚠️  Could not mark email {email_id} as read: {e}")


def mark_email_read(email_id):
    """Public entry point for callers outside this module (main.py) to mark
    an email read once a FINAL decision (confirm/reject) has actually been
    made about it.

    Genuine interview emails are deliberately left UNREAD by
    scan_for_interviews() below — see the comment there. main.py is
    responsible for calling this only after the user confirms or rejects,
    never for a 'deferred' decision, so a deferred invite's email stays
    unread and is naturally re-offered by the next scan."""
    gmail, _ = get_service()
    _mark_email_read(gmail, email_id)


def extract_interview_details_with_ai(subject, body, sender, date):
    """Use Gemini to read the email and extract structured details"""

    prompt = f"""You are reading a job-related email to determine if it is a genuine interview invitation and extract its details.

Email Subject: {subject}
Email From: {sender}
Email Date: {date}
Email Body:
{body}

Classification rules for "is_genuine_interview":
- TRUE only if the email is directly inviting the candidate to an interview, screening call, or hiring round, with a clear intent to schedule or confirm a meeting.
- FALSE for: rejection emails, "application received" / "thank you for applying" auto-replies, job alert digests or recommendations, marketing/newsletter emails, generic recruiter outreach with no concrete interview being proposed, offer letters (no interview, just hiring), and any email that merely mentions interviews without actually inviting this candidate to one.
- When in doubt, mark FALSE rather than TRUE — false positives waste the candidate's time more than false negatives.

Extract the following information and return ONLY valid JSON, nothing else, no markdown formatting:

{{
  "company": "the company name, inferred from sender/signature/body. If unclear, say 'Not specified'",
  "interview_date": "the interview date in strict ISO format YYYY-MM-DD if mentioned. If not mentioned, say 'Not specified'",
  "interview_time": "the interview time in strict 24-hour format HH:MM if mentioned (convert to 24-hour, no AM/PM, no timezone text). If not mentioned, say 'Not specified'",
  "timezone": "the timezone mentioned in the email (e.g. 'Asia/Dhaka', 'UTC', or best guess based on location). If not mentioned, say 'Not specified'",
  "location": "physical address or 'Online' or 'Not specified' if no location info given",
  "meeting_link": "any video call link (Zoom/Meet/Teams) if present, otherwise 'Not specified'",
  "is_genuine_interview": true or false,
  "summary": "one sentence summary of what this email is asking/informing"
}}"""

    try:
        response = _call_gemini(prompt)
        text = response.text.strip()
        # Remove markdown code fences if present
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        details = json.loads(text)
    except Exception as e:
        print(f"⚠️ AI extraction failed: {e}")
        details = {
            "company": "Not specified",
            "interview_date": "Not specified",
            "interview_time": "Not specified",
            "timezone": "Not specified",
            "location": "Not specified",
            "meeting_link": "Not specified",
            "is_genuine_interview": False,
            "summary": "Could not analyze email content"
        }

    details['subject'] = subject
    details['sender'] = sender
    details['date_received'] = date
    details['body'] = body
    return details


def scan_for_interviews():
    """Scan only UNREAD emails for interview invitations.

    Previously this fetched the last 20 messages with q='' (all mail, no
    unread filter) on every 30-minute run, which meant:
      - The same non-interview emails got re-classified by Gemini indefinitely,
        burning quota on messages already confirmed as irrelevant.
      - A busy inbox could push a real invite outside the top-20 window before
        it was ever seen.

    Now we use q='is:unread category:primary' to only process genuinely new
    emails. Non-interview emails are marked read immediately after
    classification, so Gemini never re-classifies the same irrelevant email
    twice. Genuine interview emails are deliberately left UNREAD here — they
    only get marked read by main.py (via mark_email_read()) once the user
    actually confirms or rejects. This matters because main.py's 'deferred'
    path (nobody responded to the prompt in time) intentionally does NOT
    mark anything read or processed, so the invite is meant to be re-offered
    on the next 30-minute run. If we marked it read here, at classification
    time, this query's 'is:unread' filter would never surface it again and
    a deferred invite would silently vanish instead of being re-offered.
    """
    print("🔍 Scanning unread emails for interview invitations...\n")
    gmail, _ = get_service()
    emails = read_emails(max_results=20, q='is:unread (category:primary OR in:spam)')

    if not emails:
        print("No unread emails found in Primary inbox.")
        return []

    interview_emails = []

    for email in emails:
        details = extract_interview_details_with_ai(
            email['subject'],
            email['body'],
            email['sender'],
            email['date']
        )
        # No manual sleep needed here — _call_gemini() already enforces a
        # shared 4.5s minimum gap between calls (across this module AND
        # cv_brain.py), so this can't burst past the rate limit even if
        # email scanning and job search happen to overlap.

        if not details.get('is_genuine_interview', False):
            # Not an interview — no decision is ever needed for it, so it's
            # safe to mark read right away and never re-classify it.
            _mark_email_read(gmail, email['id'])
            print(f"⏭️  Skipped (not a genuine interview): {email['subject']}")
            continue

        details['email_id'] = email['id']
        interview_emails.append(details)

        print(f"🎯 INTERVIEW FOUND!")
        print(f"   Company: {details['company']}")
        print(f"   Subject: {details['subject']}")
        print(f"   From: {details['sender']}")
        print(f"   Interview Date: {details['interview_date']}")
        print(f"   Interview Time: {details['interview_time']}")
        print(f"   Location: {details['location']}")
        print(f"   Meeting Link: {details['meeting_link']}")
        print(f"   Summary: {details['summary']}")
        print("-" * 50)

    if not interview_emails:
        print("No interview emails found in unread messages.")
    else:
        print(f"\n✅ Found {len(interview_emails)} interview invitation(s)!")

    return interview_emails


if __name__ == '__main__':
    scan_for_interviews()