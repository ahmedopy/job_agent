import os
import json
import re
import time
from google import genai
from google.genai import errors as genai_errors
from dotenv import load_dotenv

load_dotenv()
client = genai.Client(api_key=os.getenv('GEMINI_API_KEY'))

PROFILE_FILE = 'user_profile.json'

MAX_RESULTS_PER_SEARCH = 25
MAX_SEARCHES_PER_SESSION = 4

_MIN_SECONDS_BETWEEN_CALLS = 4.5
_last_call_at = 0.0

# ── Batch match queue ──────────────────────────────────────────────────────
# Structure: {"title|company": {'result': bool|None, 'has_signal': bool, 'title': str, 'company': str, 'location': str}}
# Keyed by "title|company" so two postings with the same title at different
# companies each get their own Gemini verdict instead of sharing the first one.
_match_queue: dict = {}


def queue_for_match(job_title: str, has_signal: bool, company: str = '', location: str = ''):
    """Add a borderline posting to the batch queue. Called by is_good_match().
    Keyed by 'title|company' so two postings with the same title at different
    companies each receive their own independent Gemini verdict."""
    match_key = f"{job_title}|{company or ''}"
    if match_key not in _match_queue:
        _match_queue[match_key] = {
            'result': None,
            'has_signal': has_signal,
            'title': job_title,
            'company': company or '',
            'location': location or '',
        }


def flush_match_queue(strategy) -> dict:
    """Judge all queued borderline postings in ONE Gemini call.
    Returns {'title|company': bool} and clears the queue.
    Callers look up verdicts using the same 'title|company' match key."""
    pending = {k: d for k, d in _match_queue.items() if d['result'] is None}
    if not pending:
        return {}

    profile = load_user_profile()
    analysis = profile.get('ai_analysis', {})
    primary_roles = strategy.get('primary_roles', []) if strategy else []
    secondary_roles = strategy.get('secondary_roles', []) if strategy else []

    # Build jobs block — include company and location when available so
    # Gemini can distinguish "ML Engineer at a garment factory" (mislabelled)
    # from "ML Engineer at a fintech startup" (worth applying to).
    # We label each line with its match_key so the JSON response maps back
    # unambiguously even when two postings share the same title.
    jobs_lines = []
    for match_key, d in pending.items():
        company = d.get('company', '').strip()
        location = d.get('location', '').strip()
        title = d.get('title', match_key)
        context_parts = []
        if company:
            context_parts.append(f"company: {company}")
        if location:
            context_parts.append(f"location: {location}")
        context_str = f" ({', '.join(context_parts)})" if context_parts else ''
        jobs_lines.append(f'- key: "{match_key}" | title: "{title}"{context_str}')
    titles_block = '\n'.join(jobs_lines)

    prompt = f"""You are a strict recruiter filtering job listings for a specific candidate.

Candidate Profile:
- Experience: {analysis.get('experience_level', 'junior')}
- Stack: {', '.join(analysis.get('primary_stack', []))}
- Skills: {', '.join(analysis.get('skills', [])[:10])}
- Avoid: {profile.get('avoid_roles', 'None')}

Target roles: {', '.join(primary_roles + secondary_roles)}

For each job listing below, reply "yes" if it clearly matches the candidate, "no" if not.
Rules — say "no" if ANY apply:
- Role requires unrelated domain
- Role requires 3+ years experience and candidate is {analysis.get('experience_level', 'junior')}
- Role is clearly outside candidate's technical stack
- The company's industry makes it very unlikely this is a genuine tech role
  (e.g. "ML Engineer" at a garment/textile/construction company is almost
  certainly a data-entry mislabel — say "no")

Job listings to evaluate (each has a unique key, plus title and company/location when available):
{titles_block}

Return ONLY valid JSON — a single object mapping each key EXACTLY as given to "yes" or "no":
{{"key1": "yes", "key2": "no", ...}}"""

    results = {}
    try:
        response = _call_gemini(prompt, max_retries=1)
        text = re.sub(r'^```json\s*|\s*```$', '', response.text.strip())
        parsed = json.loads(text)
        for match_key, verdict in parsed.items():
            results[match_key] = str(verdict).strip().lower().startswith('yes')
    except Exception:
        for match_key, data in pending.items():
            results[match_key] = data['has_signal']

    for match_key, verdict in results.items():
        if match_key in _match_queue:
            _match_queue[match_key]['result'] = verdict
            if not verdict:
                title = _match_queue[match_key].get('title', match_key)
                company = _match_queue[match_key].get('company', '')
                label = f"{title} @ {company}" if company else title
                print(f"   ⛔ Rejected by AI: {label}")

    for match_key in list(pending.keys()):
        _match_queue.pop(match_key, None)

    return results


def get_queued_result(job_title: str, company: str = '') -> bool | None:
    match_key = f"{job_title}|{company or ''}"
    entry = _match_queue.get(match_key)
    return entry['result'] if entry else None


def _call_gemini(prompt, model='gemini-flash-lite-latest', max_retries=3):
    global _last_call_at

    for attempt in range(max_retries + 1):
        wait = _MIN_SECONDS_BETWEEN_CALLS - (time.monotonic() - _last_call_at)
        if wait > 0:
            time.sleep(wait)

        try:
            response = client.models.generate_content(model=model, contents=prompt)
            _last_call_at = time.monotonic()
            return response
        except genai_errors.ClientError as e:
            _last_call_at = time.monotonic()
            if getattr(e, 'code', None) != 429 or attempt == max_retries:
                raise

            try:
                print(f"   ℹ️  {str(e)[:200]}")
            except Exception:
                pass

            retry_delay = None
            try:
                details = e.details if isinstance(e.details, dict) else {}
                for item in details.get('error', {}).get('details', []):
                    if item.get('@type', '').endswith('RetryInfo'):
                        delay_str = item.get('retryDelay', '')
                        match = re.match(r'(\d+(?:\.\d+)?)s', delay_str)
                        if match:
                            retry_delay = float(match.group(1))
                        break
            except Exception:
                pass

            sleep_for = retry_delay if retry_delay is not None else (2 ** attempt) * 5
            print(f"   ⏳ Rate limited, waiting {sleep_for:.0f}s before retry {attempt + 1}/{max_retries}...")
            time.sleep(sleep_for)

    raise RuntimeError("Unreachable")


def load_user_profile():
    if not os.path.exists(PROFILE_FILE):
        print("⚠️  No user profile found. Please run setup.py first.")
        exit(1)
    with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)


def load_market_intelligence():
    profile = load_user_profile()
    intel_file = profile.get('market_intel_file')
    if intel_file:
        intel_file = intel_file.replace('\\', os.sep).replace('/', os.sep)

    if not intel_file or not os.path.exists(intel_file):
        country = profile.get('country', 'Unknown')
        return f"No pre-built market intelligence available for {country}. Use your own knowledge about the job market there."

    with open(intel_file, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    return '\n'.join(
        line.strip() for line in lines
        if line.strip() and not line.strip().startswith('#')
    )


def generate_job_search_strategy():
    profile = load_user_profile()
    analysis = profile.get('ai_analysis', {})

    cv_summary = f"""
Name: {profile['name']}
Location: {profile['city']}, {profile['country']}
Experience Level: {analysis.get('experience_level', 'junior')}
Education: {analysis.get('education', 'Not specified')}
Primary Stack: {', '.join(analysis.get('primary_stack', []))}
Skills: {', '.join(analysis.get('skills', []))}
Interests: {profile.get('interests', 'Not specified')}
Avoid: {profile.get('avoid_roles', 'None')}
Professional Summary: {analysis.get('summary', '')}
"""

    prompt = f"""You are a career advisor helping a job seeker find relevant jobs on LinkedIn.

Here is the candidate's profile:
{cv_summary}

Based on this profile, generate a smart job search strategy. Return ONLY valid JSON, no markdown:

{{
  "primary_roles": ["list of 4-6 most relevant job titles matching skills closely"],
  "secondary_roles": ["list of 3-4 exploratory roles based on interests"],
  "keywords_to_include": ["5-8 technical keywords that should appear in good job listings"],
  "keywords_to_avoid": ["3-5 keywords indicating poor match"],
  "ideal_company_types": ["types of companies that would suit this candidate"],
  "reasoning": "2-3 sentence explanation of the strategy"
}}

Important: if the candidate is a fresh graduate, student, or has limited experience,
include internship or trainee variants for their core roles in primary_roles or
secondary_roles (e.g. "Machine Learning Intern", "Software Engineering Internship",
"Data Science Trainee"). These should be driven by the candidate's actual stack and
interests — do not hardcode generic titles. Omit internship variants entirely if the
candidate already has significant professional experience."""

    try:
        response = _call_gemini(prompt)
        text = response.text.strip()
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        strategy = json.loads(text)
        _sync_relevant_signals(profile, strategy)
        return strategy
    except Exception as e:
        print(f"⚠️ CV brain failed: {e}")
        return None


def _sync_relevant_signals(profile, strategy):
    """Keep ai_analysis.relevant_signals in step with whatever roles the
    strategy is actually targeting this run, so is_good_match() never rejects
    a job for being exactly the role it was searched for.

    Fully dynamic and per-user: it only ever adds role names that THIS
    user's own strategy generated for THEIR profile. Nothing here is
    hardcoded to any particular job title, stack, or user.
    """
    new_roles = strategy.get('primary_roles', []) + strategy.get('secondary_roles', [])
    if not new_roles:
        return

    analysis = profile.setdefault('ai_analysis', {})
    existing = analysis.setdefault('relevant_signals', [])
    existing_lower = {s.lower() for s in existing}

    added = [r for r in new_roles if r and r.lower() not in existing_lower]
    if not added:
        return

    existing.extend(added)
    save_user_profile(profile)

    # Update the stored profile hash immediately after writing, so the next
    # run's profile_has_changed() check doesn't see this agent-internal write
    # as a user-initiated change and incorrectly reset to discovery.
    try:
        from discovery import load_agent_state, save_agent_state, get_profile_hash
        state = load_agent_state()
        state['last_profile_hash'] = get_profile_hash()
        save_agent_state(state)
    except Exception:
        pass  # discovery not available in all contexts (e.g. setup.py) — safe to skip


def save_user_profile(profile):
    with open(PROFILE_FILE, 'w', encoding='utf-8') as f:
        json.dump(profile, f, indent=4)


# Words that mark a role as an internship/trainee position. Used to make the
# bdjobs rewrite step robust for ANY candidate profile — this is a structural
# check on the word itself, not on any specific role name, so it applies
# equally whether the candidate is a CS fresh-grad, a marketing intern
# candidate, a finance trainee, etc.
_INTERNSHIP_MARKERS = ('intern', 'internship', 'trainee', 'traineeship')


def _is_internship_role(role: str) -> bool:
    role_lower = (role or '').lower()
    return any(marker in role_lower for marker in _INTERNSHIP_MARKERS)


def _ensure_internship_marker(role: str, rewritten_term: str) -> str:
    """Safety net for rewrite_queries_for_bdjobs(): if the ORIGINAL role was
    an internship/trainee role but Gemini's rewritten bdjobs term dropped
    that word, force it back in rather than trusting the prompt alone.

    This is deliberately generic — it only looks at whether internship
    marker words are present, never at specific role names — so it works
    the same way for every user's profile, not just one candidate's stack.
    """
    if not rewritten_term:
        return rewritten_term

    if not _is_internship_role(role):
        return rewritten_term

    if _is_internship_role(rewritten_term):
        return rewritten_term  # Gemini already preserved it — nothing to do

    # Pick whichever marker word the original role actually used, so we
    # don't invent terminology the candidate/market wouldn't recognize
    # (prefer "Internship" if that's what was in the source role, else "Intern",
    # else "Trainee").
    role_lower = role.lower()
    if 'internship' in role_lower:
        marker = 'Internship'
    elif 'intern' in role_lower:
        marker = 'Intern'
    elif 'traineeship' in role_lower:
        marker = 'Traineeship'
    else:
        marker = 'Trainee'

    return f"{rewritten_term} {marker}".strip()


def rewrite_queries_for_bdjobs(queries):
    """Rewrite role names into bdjobs-friendly search terms."""
    if not queries:
        return queries

    profile = load_user_profile()
    country = profile.get("country", "Bangladesh")
    role_list = list({role for role, _ in queries})

    prompt = f"""You are a job search expert for the {country} job market, specifically for bdjobs.com.

bdjobs.com uses a SIMPLE keyword search — it matches individual words in your
query against individual words in job titles. This causes serious problems:
- "Machine Learning Engineer" -> matches "Machine Operator", "Sewing Machine Operator"
- "MLOps Engineer" -> matches "Civil Engineer", "Site Engineer"
- "Junior AI Engineer" -> matches "Junior Civil Engineer", "Junior Architect"

Your job: rewrite each role below into the SHORTEST, most UNAMBIGUOUS search
term that will actually surface relevant tech jobs on bdjobs in {country}.

Rules:
- Prefer terms that {country} companies actually use in job titles
- Avoid generic words like "Engineer", "Executive", "Officer" unless paired with a specific tech term
- 1-3 words maximum per query — shorter is better on bdjobs
- If a role has NO realistic equivalent on bdjobs (e.g. MLOps, AI Security Researcher),
  mark it as null — it is better to skip it than get 50 irrelevant results
- You can map multiple roles to the same bdjobs term if they overlap
- CRITICAL: if the ORIGINAL role contains the word "Intern", "Internship", "Trainee",
  or "Traineeship", the rewritten term MUST also contain that word (or "Intern"/"Internship"
  as the natural equivalent). NEVER strip it as a "generic" word, even though it looks like
  filler the same way "Engineer" or "Executive" does — for these roles it is the single most
  important word in the query, since it is what distinguishes an internship posting from a
  full-time posting with an otherwise identical title. Losing it means the candidate applies
  to full-time jobs by mistake.

Roles to rewrite:
{chr(10).join(f"- {r}" for r in role_list)}

Return ONLY valid JSON, no markdown:
{{
  "rewrites": {{
    "Original Role": "bdjobs search term",
    "Another Role": "bdjobs search term",
    "Unmatchable Role": null
  }}
}}"""

    try:
        response = _call_gemini(prompt)
        text = re.sub(r'^```json\s*|\s*```$', '', response.text.strip())
        result = json.loads(text)
        rewrites = result.get("rewrites", {})

        # Safety net — enforce the internship-marker rule in code too, in
        # case Gemini ignores or forgets the prompt instruction. This is what
        # makes the fix robust regardless of which candidate's roles are
        # being rewritten: it never inspects the role name itself beyond
        # checking for these marker words.
        for role in role_list:
            if role in rewrites and rewrites[role]:
                fixed = _ensure_internship_marker(role, rewrites[role])
                if fixed != rewrites[role]:
                    print(f"   🛡️  Restored internship marker: '{role}' -> '{rewrites[role]}' became '{fixed}'")
                rewrites[role] = fixed

        seen = set()
        new_queries = []
        skipped = []

        for role, loc in queries:
            bdjobs_term = rewrites.get(role)
            if not bdjobs_term:
                skipped.append(role)
                continue
            key = (bdjobs_term.lower(), loc)
            if key not in seen:
                seen.add(key)
                new_queries.append((bdjobs_term, loc))

        print("\n🔄 bdjobs query rewrite:")
        printed_rewrites = {}
        for role, loc in queries:
            term = rewrites.get(role)
            if term and term not in printed_rewrites:
                original_roles = [r for r, _ in queries if rewrites.get(r) == term]
                if len(original_roles) > 1:
                    print(f"   {' + '.join(original_roles)} -> '{term}'")
                else:
                    print(f"   '{role}' -> '{term}'")
                printed_rewrites[term] = True

        if skipped:
            unique_skipped = list(dict.fromkeys(skipped))
            print(f"   ⏭️  Skipped (no bdjobs equivalent): {', '.join(unique_skipped)}")

        print(f"   → {len(new_queries)} unique bdjobs search(es) after rewrite\n")
        return new_queries

    except Exception as e:
        print(f"⚠️  bdjobs query rewrite failed: {e} — using original queries.")
        return queries


def get_search_queries(explore=False):
    """Generate final list of (job_title, location) pairs to search."""
    profile = load_user_profile()
    locations = profile.get('locations', ['Remote'])

    print("🧠 Analyzing your profile to generate search strategy...\n")
    strategy = generate_job_search_strategy()

    if explore:
        print("🔭 EXPLORE MODE — smart filtering is bypassed; every proposed role/location will be searched.")

    if not strategy:
        print("⚠️ Falling back to default roles from profile.")
        analysis = profile.get('ai_analysis', {})
        fallback_roles = analysis.get('suggested_roles', ['Software Engineer', 'Developer'])
        queries = [(role, loc) for role in fallback_roles for loc in locations]
        if not explore:
            queries = filter_smart_queries(queries)
        return queries, None

    print("📋 SEARCH STRATEGY GENERATED")
    print("="*60)
    print(f"\n🎯 Primary Roles:")
    for r in strategy['primary_roles']:
        print(f"   - {r}")
    print(f"\n🔭 Exploratory Roles:")
    for r in strategy['secondary_roles']:
        print(f"   - {r}")
    print(f"\n💡 Strategy: {strategy['reasoning']}")
    print("="*60)

    all_roles = strategy['primary_roles'] + strategy['secondary_roles']
    queries = [(role, loc) for role in all_roles for loc in locations]
    if not explore:
        queries = filter_smart_queries(queries)

    return queries, strategy


def filter_smart_queries(queries):
    """Use Gemini to filter out unrealistic role/location combinations."""
    if not queries:
        return queries

    profile = load_user_profile()
    market_intel = load_market_intelligence()

    from search_memory import get_search_performance_summary
    search_history = get_search_performance_summary()

    query_list = "\n".join([f"- '{role}' in '{loc}'" for role, loc in queries])

    prompt = f"""You are a job market expert helping a job seeker filter realistic search combinations across two job platforms (LinkedIn and bdjobs).

Candidate is based in {profile['city']}, {profile['country']}. 
Open to remote: {profile['open_to_remote']}
Open to local: {profile['open_to_local']}

Market Intelligence:
{market_intel}

Real Search Performance History (each entry tagged with which platform it came from):
{search_history}

Planned search combinations:
{query_list}

Based on market intelligence AND real search history, decide which combinations are worth searching.
- Skip combinations with consistently POOR/WEAK history on both platforms
- Skip combinations that make no sense for this candidate's location
- Keep combinations with GOOD history always
- A combination that's POOR on one platform but untested on the other should still be kept

Return ONLY valid JSON, no markdown:
{{
  "keep": [["role", "location"], ...],
  "skip": [["role", "location", "reason"], ...]
}}"""

    try:
        response = _call_gemini(prompt)
        text = response.text.strip()
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        result = json.loads(text)

        keep = [tuple(q) for q in result.get('keep', [])]
        skip = result.get('skip', [])

        if skip:
            print("\n🧠 Smart filtering — skipping unrealistic combinations:")
            for s in skip:
                print(f"   ⏭️  '{s[0]}' in '{s[1]}' — {s[2]}")

        return keep

    except Exception as e:
        print(f"⚠️ Smart query filtering failed: {e}")
        return queries


# ─────────────────────────────────────────────────────────────────────────────
# Stem matching system
# ─────────────────────────────────────────────────────────────────────────────

_STEM_SUFFIXES = ('ments', 'ment', 'ers', 'ing', 'er', 'ors', 'or', 'es', 's')


def _stem_word(word):
    """Iteratively strip common suffixes until stable."""
    word = word.lower()
    changed = True
    while changed:
        changed = False
        for suffix in _STEM_SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                word = word[: -len(suffix)]
                changed = True
                break
    return word


def _stem_set(text):
    """Tokenize text into words and return the set of their stems."""
    return {_stem_word(w) for w in re.findall(r"[a-zA-Z]+", text.lower())}


# Seniority words stripped from signals before matching — 'Junior AI Engineer'
# should match 'Senior AI Engineer'; the level in a signal is user context,
# not a hard filter on the title.
_SENIORITY_STEMS = frozenset({
    'juni', 'seni', 'lead', 'head', 'principal',
    'staff', 'associat', 'entri', 'mid', 'intern',
})

# Human-readable abbreviation definitions. _ABBREV_GROUPS is built
# automatically at import time — to add a new abbreviation, append one
# tuple here and nothing else.
_ABBREV_DEFINITIONS: list[tuple[str, str]] = [
    # AI / ML
    ('ai',    'artificial intelligence'),
    ('ml',    'machine learning'),
    ('dl',    'deep learning'),
    ('rl',    'reinforcement learning'),
    ('nlp',   'natural language processing'),
    ('cv',    'computer vision'),
    ('llm',   'large language model'),
    ('genai', 'generative artificial intelligence'),
    # Software quality
    ('qa',    'quality assurance'),
    ('qc',    'quality control'),
    ('sqa',   'software quality assurance'),
    ('sqe',   'software quality engineer'),
    ('sdet',  'software development engineer test'),
    # Frontend / design
    ('ui',    'user interface'),
    ('ux',    'user experience'),
    # General IT
    ('it',    'information technology'),
    ('ict',   'information communication technology'),
    ('bi',    'business intelligence'),
    ('ba',    'business analyst'),
    ('mis',   'management information system'),
    ('db',    'database'),
    ('dba',   'database administrator'),
    # Enterprise systems
    ('erp',   'enterprise resource planning'),
    ('crm',   'customer relationship management'),
    ('cms',   'content management system'),
    # Dev tooling
    ('api',   'application programming interface'),
    ('sdk',   'software development kit'),
    ('oop',   'object oriented programming'),
]

# Built once at import time from _ABBREV_DEFINITIONS
_ABBREV_GROUPS: list[tuple[set, frozenset]] = [
    (
        {_stem_word(abbrev)},
        frozenset(s for s in _stem_set(full_phrase) if len(s) >= 3),
    )
    for abbrev, full_phrase in _ABBREV_DEFINITIONS
]

# Role-word synonyms — interchangeable for matching purposes
_ROLE_SYNONYM_GROUPS: list[frozenset] = [
    frozenset({'develop', 'engine'}),                          # developer <-> engineer
    frozenset({'research', 'develop'}),                        # researcher <-> developer
    frozenset({'research', 'engine'}),                         # researcher <-> engineer
    frozenset({'analyst', 'analysi', 'analyz', 'analytic'}),  # all analyst forms
    frozenset({'scientist', 'science'}),                       # scientist <-> science
]


def _normalize_stems(stems: set) -> set:
    """Replace abbreviations with full-form equivalents and expand role
    synonyms. Applied to both signal and title so matching is symmetric."""
    expanded = set(stems)
    for short, full in _ABBREV_GROUPS:
        if short & expanded:
            expanded -= short
            expanded |= full
    for group in _ROLE_SYNONYM_GROUPS:
        if group & expanded:
            expanded |= group
    return expanded


def _phrase_matches(signal_phrase: str, title_stems: set) -> bool:
    """True when every meaningful stem in the signal is satisfied by the
    normalized title stems. Seniority words are stripped from signals,
    abbreviations and role synonyms are expanded on both sides.

    Special case: if the signal is made up *entirely* of seniority words
    (e.g. "Intern", "Internship"), stripping leaves nothing and the signal
    would silently never match anything. In that case we fall back to the
    raw (unstripped) stems so the signal is actually functional.
    """
    raw_stems = _stem_set(signal_phrase)
    sig_stems = raw_stems - _SENIORITY_STEMS
    if not sig_stems:
        # Signal is purely seniority words — use raw stems as-is so it can
        # still match titles that contain those words (e.g. "Intern" matches
        # "Marketing Intern", "IT Internship", etc.)
        sig_stems = raw_stems
    if not sig_stems:
        return False
    return _normalize_stems(sig_stems).issubset(_normalize_stems(title_stems))


def is_good_match(job_title, job_description, strategy, extra_signals=None,
                  company='', location=''):
    """Stage 1 title-based filter. company and location are passed through
    to the Gemini batch prompt so it can reason about employer context."""
    profile = load_user_profile()
    analysis = profile.get('ai_analysis', {})

    relevant_signals = [s.lower() for s in analysis.get('relevant_signals', [])]
    relevant_signals.extend(s.lower() for s in (extra_signals or []) if s)
    hard_reject = [s.lower() for s in analysis.get('hard_reject_keywords', [])]

    avoid = profile.get('avoid_roles', '')
    if avoid and avoid != 'None':
        hard_reject.extend([w.lower().strip() for w in avoid.split(',')])

    combined = job_title.lower()

    for kw in hard_reject:
        if kw and kw in combined:
            print(f"   ⛔ Hard rejected: {job_title}")
            return False

    title_stems = _stem_set(job_title)
    has_signal = any(_phrase_matches(sig, title_stems) for sig in relevant_signals if sig)
    if not has_signal:
        print(f"   ⛔ No relevant signal: {job_title}")
        return False

    if not strategy:
        return has_signal

    queue_for_match(job_title, has_signal, company=company, location=location)
    return True


def score_job_match(job_title, job_description, strategy):
    """Stage 2 deep scoring — reads full job description after fetch."""
    profile = load_user_profile()
    analysis = profile.get('ai_analysis', {})

    primary_roles = strategy.get('primary_roles', []) if strategy else []
    secondary_roles = strategy.get('secondary_roles', []) if strategy else []

    description_excerpt = (job_description or '')[:4000]

    prompt = f"""You are a strict recruiter scoring how well a job matches a specific candidate.

Candidate Profile:
- Experience: {analysis.get('experience_level', 'junior')}
- Education: {analysis.get('education', 'Not specified')}
- Stack: {', '.join(analysis.get('primary_stack', []))}
- Skills: {', '.join(analysis.get('skills', []))}
- Avoid: {profile.get('avoid_roles', 'None')}

Target roles: {', '.join(primary_roles + secondary_roles)}

Job title: "{job_title}"

Full job description:
\"\"\"
{description_excerpt}
\"\"\"

Score this job 0-100 for how well it matches the candidate, considering:
- Actual required experience/years stated in the description (not just the title)
- Required skills/stack overlap with the candidate
- Education/degree requirements, if stated
- Whether the role matches the candidate's target roles or interests
- Anything in the avoid list

Return ONLY valid JSON, no markdown:
{{
  "score": <integer 0-100>,
  "reasoning": "one sentence explaining the score"
}}"""

    try:
        response = _call_gemini(prompt)
        text = response.text.strip()
        text = re.sub(r'^```json\s*|\s*```$', '', text.strip())
        result = json.loads(text)

        score = int(result.get('score', 0))
        score = max(0, min(100, score))
        reasoning = result.get('reasoning', '').strip()
        return score, reasoning
    except Exception as e:
        print(f"⚠️ score_job_match failed for '{job_title}': {e}")
        return 0, f"Scoring failed: {e}"


if __name__ == '__main__':
    queries, strategy = get_search_queries()
    print(f"\n🔍 Will search {len(queries)} query combinations:")
    for role, loc in queries:
        print(f"   '{role}' in '{loc}'")