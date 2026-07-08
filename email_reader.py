import base64
import re
from html.parser import HTMLParser
from gmail_handler import get_service


class HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text_parts = []
        self.skip_tags = {'style', 'script', 'head'}
        self.current_skip = False

    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags:
            self.current_skip = True
        if tag == 'br' or tag == 'p':
            self.text_parts.append('\n')

    def handle_endtag(self, tag):
        if tag in self.skip_tags:
            self.current_skip = False

    def handle_data(self, data):
        if not self.current_skip:
            stripped = data.strip()
            if stripped:
                self.text_parts.append(stripped)

    def get_text(self):
        return ' '.join(self.text_parts)


def strip_html(html_text):
    """Convert HTML email body to clean readable text"""
    try:
        extractor = HTMLTextExtractor()
        extractor.feed(html_text)
        text = extractor.get_text()
        text = re.sub(r'\s+', ' ', text).strip()
        return text
    except Exception:
        text = re.sub(r'<[^>]+>', ' ', html_text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text


def is_html_content(text):
    """Check if text is actually HTML despite being labeled as plain text"""
    lower = text.lower()
    return '<html' in lower or '<div' in lower or '<p ' in lower or '<table' in lower


def extract_body(payload):
    """Recursively extract clean text body from email payload — handles all nesting levels"""
    mime_type = payload.get('mimeType', '')

    # Direct plain text
    if mime_type == 'text/plain':
        data = payload.get('body', {}).get('data', '')
        if data:
            try:
                decoded = base64.urlsafe_b64decode(data + '==').decode('utf-8').strip()
                # Some senders mislabel HTML as text/plain — detect and strip
                if is_html_content(decoded):
                    return strip_html(decoded)
                return decoded
            except Exception:
                return ''

    # Direct HTML — strip it
    if mime_type == 'text/html':
        data = payload.get('body', {}).get('data', '')
        if data:
            try:
                html = base64.urlsafe_b64decode(data + '==').decode('utf-8')
                return strip_html(html)
            except Exception:
                return ''

    # Multipart — search through parts
    if mime_type.startswith('multipart'):
        parts = payload.get('parts', [])
        plain_result = None
        html_result = None

        for part in parts:
            part_mime = part.get('mimeType', '')

            if part_mime == 'text/plain':
                data = part.get('body', {}).get('data', '')
                if data:
                    try:
                        decoded = base64.urlsafe_b64decode(data + '==').decode('utf-8').strip()
                        if decoded and len(decoded) > 10:
                            # Detect mislabeled HTML inside text/plain
                            if is_html_content(decoded):
                                plain_result = strip_html(decoded)
                            else:
                                plain_result = decoded
                    except Exception:
                        pass

            elif part_mime == 'text/html':
                data = part.get('body', {}).get('data', '')
                if data:
                    try:
                        html = base64.urlsafe_b64decode(data + '==').decode('utf-8')
                        html_result = strip_html(html)
                    except Exception:
                        pass

            elif part_mime.startswith('multipart'):
                nested = extract_body(part)
                if nested:
                    return nested

        if plain_result:
            return plain_result
        if html_result:
            return html_result

    return ''


def read_emails(max_results=10, q=''):
    gmail, _ = get_service()

    # Fetch latest emails — q='' means all mail; pass e.g. q='is:unread' to
    # restrict to unread messages and avoid re-classifying old emails every run.
    result = gmail.users().messages().list(
        userId='me',
        maxResults=max_results,
        q=q
    ).execute()

    messages = result.get('messages', [])

    if not messages:
        print("No emails found.")
        return []

    emails = []
    for msg in messages:
        body = ''  # Reset for each email
        msg_data = gmail.users().messages().get(
            userId='me',
            id=msg['id'],
            format='full'
        ).execute()

        headers = msg_data['payload']['headers']
        subject = next((h['value'] for h in headers if h['name'] == 'Subject'), 'No Subject')
        sender = next((h['value'] for h in headers if h['name'] == 'From'), 'Unknown')
        date = next((h['value'] for h in headers if h['name'] == 'Date'), 'Unknown')

        # Extract clean body — handles all email formats
        body = extract_body(msg_data['payload'])
        if not body:
            body = 'Could not extract email body'

        emails.append({
            'id': msg['id'],
            'subject': subject,
            'sender': sender,
            'date': date,
            'body': body
        })

        print(f"📧 From: {sender}")
        print(f"   Subject: {subject}")
        print(f"   Date: {date}")
        print(f"   Preview: {body[:100]}...")
        print("-" * 50)

    return emails


if __name__ == '__main__':
    emails = read_emails()
    print(f"\nTotal emails fetched: {len(emails)}")