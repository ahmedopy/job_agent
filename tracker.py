import json
import os
from datetime import datetime


TRACKER_FILE = os.path.join(os.getcwd(), 'applications.json')

def track_application(data):
    applications = []

    # Load existing data
    if os.path.exists(TRACKER_FILE):
        with open(TRACKER_FILE, 'r') as f:
            applications = json.load(f)

    # Add timestamp
    data['tracked_at'] = datetime.now().strftime('%d/%m/%Y %H:%M')

    # Append new entry
    applications.append(data)

    # Save back
    with open(TRACKER_FILE, 'w') as f:
        json.dump(applications, f, indent=4)

    print(f"\n📊 Tracked: {data['company']} → {data['status']}")


def view_applications():
    if not os.path.exists(TRACKER_FILE):
        print("No applications tracked yet.")
        return

    with open(TRACKER_FILE, 'r') as f:
        applications = json.load(f)

    print("\n" + "="*60)
    print("📊 APPLICATION TRACKER")
    print("="*60)
    for i, app in enumerate(applications, 1):
        print(f"\n  [{i}] {app.get('company', 'Unknown')}")
        print(f"      Status   : {app.get('status', 'Unknown')}")
        print(f"      Date     : {app.get('date', 'Unknown')}")
        print(f"      Time     : {app.get('time', 'Unknown')}")
        print(f"      Location : {app.get('location', 'Unknown')}")
        print(f"      Tracked  : {app.get('tracked_at', 'Unknown')}")
    print("="*60)
    print(f"\nTotal: {len(applications)} application(s) tracked")


if __name__ == '__main__':
    view_applications()