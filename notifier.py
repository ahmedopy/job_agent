from interview_detector import scan_for_interviews
from input_utils import read_input_with_timeout, DEFAULT_TIMEOUT_SECONDS


def notify_and_confirm(interview_details):
    print("\n" + "="*60)
    print("🔔 NEW INTERVIEW INVITATION FOUND!")
    print("="*60)
    print(f"  Company       : {interview_details['company']}")
    print(f"  Subject       : {interview_details['subject']}")
    print(f"  From          : {interview_details['sender']}")
    print(f"  Interview Date: {interview_details['interview_date']}")
    print(f"  Interview Time: {interview_details['interview_time']}")
    print(f"  Location      : {interview_details['location']}")
    print(f"  Meeting Link  : {interview_details['meeting_link']}")
    print("="*60)

    while True:
        print("\nWhat would you like to do?")
        print("  [1] ✅ Confirm attendance & add to calendar")
        print("  [2] ❌ Reject / Skip")
        print("  [3] 👀 View full email body")

        raw = read_input_with_timeout("\nEnter your choice (1/2/3): ")
        if raw is None:
            # Nobody was at the keyboard. This is called from run_agent() on
            # the main thread, so we must not block the 30-min email check
            # or the daily phase check forever. 'deferred' tells the caller
            # to leave this message unprocessed so it's re-offered next run,
            # instead of silently discarding a real interview invite.
            print(f"\n⌛ No response within {DEFAULT_TIMEOUT_SECONDS // 60} minutes — "
                  f"deferring this invitation to the next check.")
            return 'deferred'
        choice = raw.strip()

        if choice == '1':
            print(f"\n✅ You approved! Sending confirmation to {interview_details['company']}...")
            return 'confirm'
        
        elif choice == '2':
            print(f"\n❌ Skipped. No confirmation will be sent.")
            return 'reject'
        
        elif choice == '3':
            print("\n📧 Full Email Body:")
            print("-" * 50)
            print(interview_details['body'])
            print("-" * 50)
        
        else:
            print("❗ Invalid choice. Please enter 1, 2, or 3.")


def run_notifier():
    interviews = scan_for_interviews()

    if not interviews:
        print("\n📭 No new interview invitations found.")
        return

    results = []
    for interview in interviews:
        decision = notify_and_confirm(interview)
        results.append({
            'interview': interview,
            'decision': decision
        })

    print("\n" + "="*60)
    print("📊 SUMMARY")
    print("="*60)
    for r in results:
        if r['decision'] == 'confirm':
            status = "✅ Confirmed"
        elif r['decision'] == 'deferred':
            status = "⌛ Deferred (will re-offer next check)"
        else:
            status = "❌ Skipped"
        print(f"  {r['interview']['company']} → {status}")

    return results


if __name__ == '__main__':
    run_notifier()