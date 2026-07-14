import json
import os
from datetime import datetime

SEARCH_MEMORY_FILE = os.path.join(os.getcwd(), 'search_memory.json')


def load_search_memory():
    """Load historical search performance data"""
    if os.path.exists(SEARCH_MEMORY_FILE):
        with open(SEARCH_MEMORY_FILE, 'r') as f:
            return json.load(f)
    return {}


def save_search_result(job_title, location, results_count, relevant_count, source):
    """Record how well a search combination performed for a specific source
    (e.g. 'linkedin' or 'bdjobs'). Keyed by role|location|source so the two
    platforms never overwrite each other's history for the same role/location."""
    memory = load_search_memory()

    key = f"{job_title}|{location}|{source}"

    if key not in memory:
        memory[key] = {
            'job_title': job_title,
            'location': location,
            'source': source,
            'history': []
        }

    memory[key]['history'].append({
        'date': datetime.now().strftime('%d/%m/%Y'),
        'results_count': results_count,
        'relevant_count': relevant_count
    })

    # Keep only last 10 runs per combination
    memory[key]['history'] = memory[key]['history'][-10:]

    # Calculate performance stats
    history = memory[key]['history']
    avg_results = sum(h['results_count'] for h in history) / len(history)
    avg_relevant = sum(h['relevant_count'] for h in history) / len(history)
    zero_runs = sum(1 for h in history if h['results_count'] == 0)

    memory[key]['avg_results'] = round(avg_results, 1)
    memory[key]['avg_relevant'] = round(avg_relevant, 1)
    memory[key]['zero_runs'] = zero_runs
    memory[key]['total_runs'] = len(history)
    memory[key]['performance'] = classify_performance(avg_relevant, zero_runs, len(history))

    with open(SEARCH_MEMORY_FILE, 'w') as f:
        json.dump(memory, f, indent=4)

    return memory[key]


def classify_performance(avg_relevant, zero_runs, total_runs):
    """Classify how well a search combination performs"""
    if total_runs < 2:
        return 'insufficient_data'
    zero_rate = zero_runs / total_runs
    if zero_rate >= 0.8:
        return 'poor'       # 80%+ of runs return nothing
    elif zero_rate >= 0.5:
        return 'weak'       # 50-80% of runs return nothing
    elif avg_relevant >= 3:
        return 'good'       # Consistently returns relevant results
    elif avg_relevant == 0:
        return 'poor'       # Results exist every run, but never anything relevant
    else:
        return 'moderate'   # Returns some results but not many


def get_search_performance_summary(source=None):
    """Generate a summary of search performance for Gemini to read.
    If source is given, only that platform's history is included; otherwise
    both LinkedIn and bdjobs history are shown together (each entry labelled
    with its source) so filter_smart_queries() can reason about both at once."""
    memory = load_search_memory()

    if not memory:
        return "No search history available yet."

    lines = ["Search Performance History (from real searches):"]
    included_any = False

    for key, data in memory.items():
        if data['total_runs'] < 2:
            continue
        if source and data.get('source') != source:
            continue
        included_any = True
        perf = data['performance']
        lines.append(
            f"- '{data['job_title']}' in '{data['location']}' [{data.get('source', 'unknown')}]: "
            f"{perf.upper()} — avg {data['avg_results']} results, "
            f"{data['avg_relevant']} relevant, "
            f"zero results {data['zero_runs']}/{data['total_runs']} runs"
        )

    if not included_any:
        return "No search history available yet."

    return '\n'.join(lines)


def view_search_memory():
    """Print full search memory for inspection"""
    memory = load_search_memory()

    if not memory:
        print("No search history yet.")
        return

    print("\n" + "="*70)
    print("SEARCH PERFORMANCE MEMORY")
    print("="*70)

    for key, data in memory.items():
        perf = data.get('performance', 'unknown')
        emoji = {'good': '✅', 'moderate': '🟡', 'weak': '🟠', 'poor': '❌', 'insufficient_data': '⏳'}.get(perf, '❓')
        source = data.get('source', 'unknown')
        print(f"\n{emoji} '{data['job_title']}' in '{data['location']}' [{source}]")
        print(f"   Performance : {perf.upper()}")
        print(f"   Avg results : {data.get('avg_results', 0)}")
        print(f"   Avg relevant: {data.get('avg_relevant', 0)}")
        print(f"   Zero runs   : {data.get('zero_runs', 0)}/{data.get('total_runs', 0)}")
        print(f"   History     :")
        for h in data['history'][-5:]:
            print(f"      {h['date']} — {h['results_count']} results, {h['relevant_count']} relevant")

    print("="*70)


def backfill_classifications():
    """Re-run classify_performance() against every existing memory entry
    using the current (fixed) logic. Entries scored under the old,
    relevance-blind version — e.g. MODERATE for a role that always
    returned results but never a relevant one — would otherwise keep that
    stale label until they happen to get another run. Safe to call
    repeatedly: it only ever recomputes 'performance' from the stored
    avg_relevant/zero_runs/total_runs, it doesn't touch history."""
    memory = load_search_memory()
    if not memory:
        print("No search history to backfill.")
        return

    changed = []
    for key, data in memory.items():
        old_perf = data.get('performance')
        new_perf = classify_performance(
            data.get('avg_relevant', 0),
            data.get('zero_runs', 0),
            data.get('total_runs', 0),
        )
        if new_perf != old_perf:
            data['performance'] = new_perf
            changed.append((data['job_title'], data['location'], data.get('source', 'unknown'), old_perf, new_perf))

    if changed:
        with open(SEARCH_MEMORY_FILE, 'w') as f:
            json.dump(memory, f, indent=4)
        print(f"🔄 Backfilled {len(changed)} entr{'y' if len(changed) == 1 else 'ies'}:")
        for job_title, location, source, old_perf, new_perf in changed:
            print(f"   '{job_title}' in '{location}' [{source}]: {old_perf} -> {new_perf}")
    else:
        print("No entries needed reclassification.")


if __name__ == '__main__':
    backfill_classifications()
    view_search_memory()