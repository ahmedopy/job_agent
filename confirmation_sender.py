import base64
import os
import json
from email.mime.text import MIMEText
from dotenv import load_dotenv
from gmail_handler import get_service
from cv_brain import _call_gemini
from input_utils import read_input_with_timeout, DEFAULT_TIMEOUT_SECONDS

load_dotenv(os.path.join(os.getcwd(), '.env'), override=True)


def create_confirmation_email(interview_details):
    """Use Gemini to draft a natural confirmation email, handling missing info gracefully"""

    company = interview_details['company']
    interview_date = interview_details['interview_date']
    interview_time = interview_details['interview_time']
    location = interview_details['location']
    sender_email = interview_details['sender']
    original_subject = interview_details['subject']
    # Load name from user profile (single source of truth — no env var fallback)
    try:
        with open(os.path.join(os.getcwd(), 'user_profile.json'), 'r') as f:
            profile = json.load(f)
        your_name = profile.get('name')
    except (FileNotFoundError, json.JSONDecodeError):
        your_name = None

    if not your_name:
        print("⚠️  No 'name' found in user_profile.json — confirmation email will sign off generically.")
        print("   Run setup.py or add \"name\": \"Your Name\" to user_profile.json to fix this.")
        your_name = 'Candidate'

    prompt = f"""Write a professional, warm interview confirmation email reply.

Context:
- Company: {company}
- Interview date mentioned in their email: {interview_date}
- Interview time mentioned in their email: {interview_time}
- Location/format: {location}
- Original email subject: {original_subject}
- Your name: {your_name}

Instructions:
- If date/time/location say "Not specified", do NOT state them as facts. Instead, politely confirm your interest and ask them to share/confirm the date, time, and format.
- If date/time/location ARE specified, confirm attendance clearly referencing those details.
- Keep it concise, professional, and warm — 3 to 5 sentences.
- Do not include a subject line, just the email body.
- End with "Best regards," followed by a new line containing the name "{your_name}".
- Return ONLY the email body text, no markdown, no quotes around it."""

    try:
        response = _call_gemini(prompt)
        body = response.text.strip()
    except Exception as e:
        print(f"⚠️ AI drafting failed, using fallback template: {e}")
        body = f"""Dear Hiring Team,

Thank you for considering me for this opportunity at {company}.

I am writing to confirm my interest in the interview. Could you please confirm the date, time, and format for our discussion?

Best regards,"""

    subject = f"Re: {original_subject}"

    return {
        'to': sender_email,
        'subject': subject,
        'body': body
    }


def preview_and_send(interview_details):
    """Show email draft to user and ask for approval before sending"""

    email_draft = create_confirmation_email(interview_details)

    print("\n" + "="*60)
    print("📝 CONFIRMATION EMAIL DRAFT")
    print("="*60)
    print(f"  To      : {email_draft['to']}")
    print(f"  Subject : {email_draft['subject']}")
    print(f"\n{email_draft['body']}")
    print("="*60)

    while True:
        print("\nWhat would you like to do?")
        print("  [1] ✅ Send this email")
        print("  [2] ✏️  Edit before sending")
        print("  [3] ❌ Cancel")

        raw = read_input_with_timeout("\nEnter your choice (1/2/3): ")
        if raw is None:
            print(f"\n⌛ No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                  f"cancelling this confirmation email (will not be sent).")
            return False
        choice = raw.strip()

        if choice == '1':
            send_email(email_draft)
            return True

        elif choice == '2':
            print("\n📝 Current draft (copy/modify what you need):")
            print("-" * 50)
            print(email_draft['body'])
            print("-" * 50)
            print("\n✏️  Type your new email body below.")
            print("   (Paste/edit the text above as needed, press Enter on an empty line twice when done)\n")
            lines = []
            while True:
                line = read_input_with_timeout("")
                if line is None:
                    print(f"\n⌛ No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                          f"keeping the draft as-is and cancelling.")
                    return False
                if line == '' and lines and lines[-1] == '':
                    break
                lines.append(line)
            if lines and lines[-1] == '':
                lines = lines[:-1]
            email_draft['body'] = '\n'.join(lines)
            print("\n📝 Updated draft:")
            print("-" * 50)
            print(email_draft['body'])
            print("-" * 50)

        elif choice == '3':
            print("\n❌ Confirmation email cancelled.")
            return False

        else:
            print("❗ Invalid choice. Please enter 1, 2, or 3.")


def send_email(email_draft):
    """Actually send the email via Gmail API"""
    gmail, _ = get_service()

    message = MIMEText(email_draft['body'])
    message['to'] = email_draft['to']
    message['subject'] = email_draft['subject']

    raw = base64.urlsafe_b64encode(
        message.as_bytes()
    ).decode('utf-8')

    sent = gmail.users().messages().send(
        userId='me',
        body={'raw': raw}
    ).execute()

    print(f"\n✅ Confirmation email sent successfully!")
    print(f"   Message ID: {sent['id']}")
    return sent


if __name__ == '__main__':
    print("⚠️  This file only contains email-drafting functions.")
    print("   Run 'python main.py' to scan real emails and process interviews end-to-end.")