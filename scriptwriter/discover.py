#!/usr/bin/env python3
"""
discover.py — Story discovery, grading, and queue management.

Upstream of create_project.py. Discovers true crime stories from web search
and show catalogs, grades them on premise strength + visual potential,
checks YouTube competitor coverage, and queues winners for production.

Usage:
  python3 scriptwriter/discover.py --search                     # web search for new stories
  python3 scriptwriter/discover.py --search --queries "q1" "q2" # custom queries
  python3 scriptwriter/discover.py --source fbi-files           # process a show catalog
  python3 scriptwriter/discover.py --source all                 # process all catalogs
  python3 scriptwriter/discover.py --list                       # all stories by score
  python3 scriptwriter/discover.py --list --status queued        # filter by status
  python3 scriptwriter/discover.py --list --category fraud       # filter by category
  python3 scriptwriter/discover.py --queue <name>                # mark as queued
  python3 scriptwriter/discover.py --reject <name>               # mark as rejected
  python3 scriptwriter/discover.py --grade <name>                # re-grade a story
  python3 scriptwriter/discover.py --next                        # start highest-scored queued story
  python3 scriptwriter/discover.py --next --no-pipeline          # stop after script.txt
  python3 scriptwriter/discover.py --add --name <slug> --title "..." --topic "..."
"""

import sys
import os
import json
import re
import sqlite3
import argparse
import pathlib
import subprocess
import time
from datetime import datetime, date

SCRIPTWRITER_DIR = pathlib.Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPTWRITER_DIR.parent
CATALOGS_DIR = SCRIPTWRITER_DIR / "catalogs"
DB_PATH = SCRIPTWRITER_DIR / "stories.db"

sys.path.insert(0, str(SCRIPTWRITER_DIR))
from web_utils import _call_claude, _fetch_url, _web_search, _fetch_urls_parallel, _fetch_wikipedia


# ─── Database ────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT UNIQUE NOT NULL,
    title               TEXT NOT NULL,
    pitch               TEXT NOT NULL,
    grade               INTEGER NOT NULL,
    visual_potential     INTEGER,
    grade_reasoning      TEXT,
    visual_note          TEXT,
    competitor_coverage  TEXT,
    timing_type          TEXT,
    crime_year           INTEGER,
    resolution_year      INTEGER,
    category             TEXT,
    source_show          TEXT,
    source_urls          TEXT,
    wikipedia_url        TEXT,
    status               TEXT NOT NULL DEFAULT 'discovered',
    discovery_date       TEXT NOT NULL,
    topic_prompt         TEXT,
    project_dir          TEXT,
    notes                TEXT
);

CREATE TABLE IF NOT EXISTS search_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    query           TEXT NOT NULL,
    search_date     TEXT NOT NULL,
    candidates_found INTEGER DEFAULT 0,
    zero_result     BOOLEAN DEFAULT 0
);
"""


def get_db():
    """Get a database connection, creating tables if needed."""
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def slugify(text):
    """Convert text to a URL-friendly slug."""
    text = text.lower().strip()
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[-\s]+', '-', text)
    return text[:80]


# ─── Seed Queries ────────────────────────────────────────────────────────────

SEED_QUERIES = {
    "primary_sources": [
        'site:justice.gov press release indictment fraud 2024',
        'site:justice.gov press release money laundering scheme',
        'site:justice.gov "sentenced to" million fraud',
        'site:fbi.gov "most wanted" apprehended',
        'site:sec.gov litigation releases fraud',
    ],
    "local_news": [
        '"million dollar heist" site:dallasnews.com',
        '"million dollar heist" site:chicagotribune.com',
        '"million dollar fraud" site:miamiherald.com',
        '"armed robbery" "million" site:latimes.com',
        '"sentenced" "scheme" "million" site:ajc.com',
    ],
    "reddit_underrated": [
        'site:reddit.com/r/TrueCrime "lesser known" OR "underrated"',
        'site:reddit.com/r/UnresolvedMysteries "deserves more attention"',
        'site:reddit.com "underrated" heist OR fraud OR crime',
        'site:reddit.com "nobody talks about" true crime',
    ],
    "foreign_cases": [
        '"biggest heist" Brazil OR India OR South Africa OR Nigeria',
        '"famous fraud" Germany OR Japan OR South Korea',
        '"bank robbery" "million" Australia OR Mexico OR Colombia',
        '"cargo theft" OR "art theft" Europe',
    ],
    "books": [
        'true crime book 2025 heist OR fraud OR robbery',
        'true crime book 2024 "based on" case',
        'new true crime nonfiction 2025',
    ],
    "resolved_historical": [
        '"extradited" 2025 OR 2026 fraud OR heist OR robbery',
        '"sentenced" 2025 OR 2026 million scheme',
        '"cold case solved" 2025 OR 2026',
        '"convicted" 2025 OR 2026 money laundering OR fraud',
        '"arrested" 2025 OR 2026 fugitive years',
    ],
}


# ─── Grading ─────────────────────────────────────────────────────────────────

GRADING_SYSTEM = """You are a story selector for a true crime YouTube documentary channel producing cinematic 22-28 minute documentaries with 3D animated visuals.

THE TEST: Can you describe this crime in ONE SENTENCE that makes someone stop scrolling?

Stories that pass (grade 8-10):
- "A man spent 18 months secretly building a 60-ton armored bulldozer, then drove it through every building in the town that wronged him." (Killdozer)
- "He ordered the paper legally. He printed $250 million. He got caught and negotiated his sentence down to six weeks and a $1,350 cannabis fine." (Barasa)
- "He traced the governor's signature off a banknote, chain-validated a fake contract through four embassies, and got the British Crown's own printers to manufacture Portugal's money." (Reis)

What makes these work: extraordinary scale, a detail that breaks expectations, built-in irony, the listener immediately asks "HOW?" or "WAIT, WHAT?"

What FAILS (grade 1-4): generic murder without extraordinary angle, crime is ordinary even if criminal is famous, requires context before it's interesting, sad without a hook.

VISUAL POTENTIAL: This channel produces cinematic 3D animated documentaries. The story needs physical locations, physical actions, confrontations, movement. A heist with tunnels, vaults, disguises, and a chase is inherently more visual than a financial fraud conducted entirely over email. A story with a great pitch but no visual scenes is a podcast episode, not a documentary.

TIMING CLASSIFICATION:
- "recent" — crime occurred in last 1-2 years. Thin research but high search traffic. Good as traffic drivers (30% of output).
- "historical" — crime 10+ years old. Deep research, rich material. Core catalog (70%).
- "resolved_historical" — THE SWEET SPOT. Crime is old (deep material exists) but recently resolved (arrest, sentencing, extradition in last 1-2 years). Gets both search traffic AND research depth.

Return ONLY valid JSON:
{
    "pitch": "The one-sentence scroll-stopper",
    "grade": <1-10>,
    "reasoning": "Why this grade",
    "visual_potential": <1-10>,
    "visual_note": "Key visual scenes — physical action, distinct locations, confrontations, or conversations and computer screens?",
    "timing_type": "recent | historical | resolved_historical",
    "crime_year": <year or null>,
    "resolution_year": <year or null>,
    "category": "heist | fraud | money_laundering | undercover | counterfeiting | escape | cartel | other",
    "has_enough_material": true,
    "material_note": "Can this sustain 25 minutes?",
    "topic_prompt": "Rich paragraph describing the crime for the scriptwriter pipeline — include key names, dates, amounts, locations, and what makes it extraordinary"
}"""


def grade_story(title, summary):
    """Grade a story candidate. Returns parsed JSON dict or None."""
    user_msg = f"Grade this story:\n\nTitle: {title}\n\nSummary:\n{summary}"
    raw = _call_claude(GRADING_SYSTEM, user_msg)
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


# ─── Competitor Coverage ─────────────────────────────────────────────────────

COMPETITORS_PATH = SCRIPTWRITER_DIR / "competitors.json"


def _load_competitors():
    """Load competitor config."""
    if COMPETITORS_PATH.exists():
        return json.loads(COMPETITORS_PATH.read_text(encoding="utf-8"))
    return {"competitors": [], "format_keywords": ["documentary"], "min_documentary_minutes": 15}


def _extract_youtube_metadata(html):
    """Extract view count, upload date, channel name, and duration from a YouTube page."""
    import re as _re

    info = {}

    # Video title
    m = _re.search(r'<title>(.*?)</title>', html)
    if m:
        info["title"] = m.group(1).replace(" - YouTube", "").strip()

    # View count — look for patterns like "1,234,567 views" or viewCount in JSON
    m = _re.search(r'"viewCount"\s*:\s*"(\d+)"', html)
    if m:
        info["views"] = int(m.group(1))
    else:
        m = _re.search(r'([\d,]+)\s+views', html)
        if m:
            info["views"] = int(m.group(1).replace(",", ""))

    # Upload date — look for publishDate or datePublished in JSON-LD
    m = _re.search(r'"publishDate"\s*:\s*"(\d{4}-\d{2}-\d{2})"', html)
    if not m:
        m = _re.search(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})"', html)
    if not m:
        m = _re.search(r'"uploadDate"\s*:\s*"(\d{4}-\d{2}-\d{2})"', html)
    if m:
        info["uploaded"] = m.group(1)

    # Channel name
    m = _re.search(r'"ownerChannelName"\s*:\s*"([^"]+)"', html)
    if not m:
        m = _re.search(r'"author"\s*:\s*"([^"]+)"', html)
    if m:
        info["channel"] = m.group(1)

    # Duration in seconds — "lengthSeconds":"1234"
    m = _re.search(r'"lengthSeconds"\s*:\s*"(\d+)"', html)
    if m:
        info["duration_minutes"] = int(m.group(1)) / 60.0

    return info if info.get("views") is not None else None


def _fetch_youtube_page(url):
    """Fetch a YouTube page with appropriate headers."""
    import requests as req
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        r = req.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        return r.text
    except Exception:
        return ""


def check_youtube_coverage(title, name):
    """Check YouTube for existing documentary coverage. Returns coverage dict."""
    config = _load_competitors()
    competitors = config.get("competitors", [])
    min_minutes = config.get("min_documentary_minutes", 15)

    # 1. Direct competitor check — single query with all channel names
    competitor_hits = []
    if competitors:
        # Use short title, not full case description
        short_title = title.split("(")[0].strip()[:50]  # trim year/parens
        channel_names = [c.get("channel", "") for c in competitors if c.get("channel")]
        # Batch into 2-3 searches max instead of 11
        for i in range(0, len(channel_names), 5):
            batch = channel_names[i:i+5]
            channel_query = " OR ".join(f'"{ch}"' for ch in batch)
            urls = _web_search(f'{short_title} ({channel_query}) site:youtube.com', num_results=5)
            for url in urls:
                if "youtube.com" not in url:
                    continue
                # Check which competitor channel this matches
                html = _fetch_youtube_page(url)
                if not html:
                    continue
                for ch in batch:
                    if ch.lower() in html.lower():
                        competitor_hits.append(ch)
            time.sleep(1)

    # 2. General documentary coverage search
    short_title = title.split("(")[0].strip()[:50]
    queries = [
        f'"{short_title}" true crime documentary site:youtube.com',
        f'{name.replace("-", " ")} documentary site:youtube.com',
    ]
    all_urls = []
    for q in queries:
        urls = _web_search(q, num_results=5)
        all_urls.extend([u for u in urls if "youtube.com/watch" in u])
        time.sleep(1)

    # Deduplicate URLs
    all_urls = list(dict.fromkeys(all_urls))[:5]  # top 5 unique

    # 3. Scrape each YouTube page for metadata
    documentary_coverage = []
    for url in all_urls:
        html = _fetch_youtube_page(url)
        if not html:
            continue
        info = _extract_youtube_metadata(html)
        if not info:
            continue
        # Filter: only count videos longer than min_minutes (skip news clips, shorts)
        duration = info.get("duration_minutes", 0)
        if duration > 0 and duration < min_minutes:
            continue
        info["url"] = url
        documentary_coverage.append(info)
        time.sleep(0.5)

    # 4. Classify saturation
    saturation = _classify_saturation(documentary_coverage, competitor_hits)

    largest_views = max((c.get("views", 0) for c in documentary_coverage), default=0)
    most_recent = max((c.get("uploaded", "") for c in documentary_coverage), default=None)

    return {
        "competitor_covered": len(competitor_hits) > 0,
        "competitor_channels": competitor_hits,
        "documentary_results": len(documentary_coverage),
        "largest_views": largest_views,
        "most_recent": most_recent or None,
        "saturation": saturation,
        "details": [
            {
                "title": c.get("title", ""),
                "views": c.get("views", 0),
                "uploaded": c.get("uploaded", ""),
                "channel": c.get("channel", ""),
                "duration_min": round(c.get("duration_minutes", 0), 1),
            }
            for c in documentary_coverage
        ],
    }


def _classify_saturation(documentary_coverage, competitor_hits):
    """Classify competition saturation level."""
    # Direct competitor already covered it — automatic high
    if competitor_hits:
        return "high"

    if not documentary_coverage:
        return "none"

    # Check for high-view recent coverage
    high_view_recent = any(
        c.get("views", 0) > 500_000 and c.get("uploaded", "") > "2024-01"
        for c in documentary_coverage
    )
    if high_view_recent:
        return "high"

    # High views but old — opportunity for fresh take
    high_view_stale = any(
        c.get("views", 0) > 500_000 and c.get("uploaded", "") < "2024-01"
        for c in documentary_coverage
    )
    if high_view_stale:
        return "stale"

    # Low volume, low views
    if len(documentary_coverage) <= 2 and all(c.get("views", 0) < 200_000 for c in documentary_coverage):
        return "low"

    return "medium"


# ─── Deduplication ───────────────────────────────────────────────────────────

def check_duplicate(db, candidate_name, candidate_title, candidate_summary):
    """Check if a candidate is a duplicate. Returns existing row or None."""
    # Layer 1: exact slug match
    slug = slugify(candidate_name)
    row = db.execute("SELECT * FROM stories WHERE name = ?", (slug,)).fetchone()
    if row:
        return row

    # Layer 2: keyword pre-filter
    words = set(re.findall(r'\b[a-z]{4,}\b', (candidate_title + " " + candidate_summary).lower()))
    # Remove common words
    stopwords = {"this", "that", "with", "from", "have", "were", "been", "they",
                 "their", "about", "would", "could", "which", "after", "before",
                 "million", "billion", "crime", "criminal", "case", "story"}
    keywords = words - stopwords

    if not keywords:
        return None

    # Build query to find stories matching any keyword
    existing = db.execute("SELECT * FROM stories").fetchall()
    if not existing:
        return None

    # Quick text match — find stories that share significant words
    potential_matches = []
    for row in existing:
        row_text = (row["title"] + " " + (row["pitch"] or "")).lower()
        overlap = sum(1 for kw in keywords if kw in row_text)
        if overlap >= 2:
            potential_matches.append(row)

    if not potential_matches:
        return None

    # Layer 3: LLM fuzzy match
    existing_list = "\n".join(
        f'{i+1}. "{r["title"]}" — {r["pitch"]}'
        for i, r in enumerate(potential_matches[:20])
    )
    prompt = (
        f'Is this story the SAME CASE as any existing story?\n\n'
        f'New candidate:\nTitle: "{candidate_title}"\nSummary: {candidate_summary[:300]}\n\n'
        f'Existing stories:\n{existing_list}\n\n'
        f'Reply with ONLY the matching story number, or "none" if no match.'
    )
    result = _call_claude("You are a deduplication checker. Be strict — only match if it's clearly the same criminal case, not just a similar type of crime.", prompt)
    result = result.strip().lower()

    if result == "none" or not result:
        return None

    # Parse the number
    match = re.search(r'\d+', result)
    if match:
        idx = int(match.group()) - 1
        if 0 <= idx < len(potential_matches):
            return potential_matches[idx]

    return None


def merge_duplicate(db, existing_id, new_source_urls, new_source_show=None):
    """Merge new source info into an existing duplicate entry."""
    row = db.execute("SELECT * FROM stories WHERE id = ?", (existing_id,)).fetchone()
    if not row:
        return

    # Merge source URLs
    old_urls = json.loads(row["source_urls"] or "[]")
    merged_urls = list(set(old_urls + (new_source_urls or [])))

    updates = {"source_urls": json.dumps(merged_urls)}
    if new_source_show and not row["source_show"]:
        updates["source_show"] = new_source_show

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    db.execute(
        f"UPDATE stories SET {set_clause} WHERE id = ?",
        list(updates.values()) + [existing_id]
    )
    db.commit()


# ─── Composite Score ─────────────────────────────────────────────────────────

def compute_score(row):
    """Compute composite score for queue ordering."""
    grade = row["grade"] or 0
    visual = row["visual_potential"] or 5
    timing_type = row["timing_type"] or "historical"
    resolution_year = row["resolution_year"]
    coverage = json.loads(row["competitor_coverage"] or "{}")

    # Timing multiplier
    timing_mult = 1.0
    if timing_type == "resolved_historical" and resolution_year:
        years_ago = date.today().year - resolution_year
        if years_ago <= 1:
            timing_mult = 1.2
        elif years_ago <= 2:
            timing_mult = 1.1

    # Saturation penalty
    saturation = coverage.get("saturation", coverage.get("coverage_age", "none"))
    if saturation == "none":
        sat_penalty = 0.0
    elif saturation in ("low", "stale"):
        sat_penalty = 0.2
    elif saturation == "medium":
        sat_penalty = 0.35
    else:  # high
        sat_penalty = 0.5

    return grade * visual * timing_mult * (1 - sat_penalty)


# ─── Queue Decision ──────────────────────────────────────────────────────────

def decide_status(grade_result, coverage):
    """Decide initial status based on grade, visual potential, and coverage."""
    grade = grade_result.get("grade", 0)
    visual = grade_result.get("visual_potential", 5)
    saturation = coverage.get("saturation", "none")

    # Visual potential filter — podcast, not documentary
    if visual <= 3:
        return "rejected"

    # Grade filter
    if grade <= 3:
        return "rejected"

    # High saturation check — direct competitor or recent high-view coverage
    high_sat = saturation == "high"

    if grade >= 8 and not high_sat and visual >= 6:
        return "queued"
    if grade >= 7 and not high_sat and visual >= 6:
        return "queued"
    if grade >= 4:
        return "discovered"

    return "rejected"


# ─── Search Command ──────────────────────────────────────────────────────────

EXTRACT_SYSTEM = """You are a story extractor for a true crime documentary channel. From the raw web content below, extract any distinct true crime CASES mentioned. Only extract cases involving: heists, fraud, money laundering, undercover operations, counterfeiting, prison escapes, cartel operations, or other extraordinary crimes.

Do NOT extract: generic murder cases, serial killers, missing persons, or cases without an extraordinary angle.

For each case found, output JSON:
[
  {"name": "slug-name", "title": "Full Case Title (Year)", "summary": "2-3 sentence description of the crime and what makes it extraordinary", "source_url": "URL where you found it"}
]

If no qualifying cases found, return: []"""


def cmd_search(args, db):
    """Discover stories from web search."""
    if args.queries:
        queries = args.queries
    else:
        # Pick 8-10 queries across categories
        import random
        all_queries = []
        for category, qs in SEED_QUERIES.items():
            all_queries.extend(qs)

        # Check which queries were recently used
        recent = db.execute(
            "SELECT query FROM search_log WHERE search_date > date('now', '-7 days')"
        ).fetchall()
        recent_queries = {r["query"] for r in recent}
        available = [q for q in all_queries if q not in recent_queries]

        if len(available) < 8:
            available = all_queries  # Reset if most have been used

        queries = random.sample(available, min(10, len(available)))

    print(f"Running {len(queries)} search queries...\n", flush=True)
    all_candidates = []

    for i, query in enumerate(queries):
        print(f"  [{i+1}/{len(queries)}] {query[:60]}...", flush=True)

        # Search and fetch
        urls = _web_search(query, num_results=8)
        if not urls:
            db.execute(
                "INSERT INTO search_log (query, search_date, candidates_found, zero_result) VALUES (?, ?, 0, 1)",
                (query, datetime.now().isoformat())
            )
            db.commit()
            print(f"    No results", flush=True)
            time.sleep(1)
            continue

        pages = _fetch_urls_parallel(urls, max_workers=6, max_urls=10)
        if not pages:
            db.execute(
                "INSERT INTO search_log (query, search_date, candidates_found, zero_result) VALUES (?, ?, 0, 1)",
                (query, datetime.now().isoformat())
            )
            db.commit()
            time.sleep(1)
            continue

        # Extract candidates from fetched pages
        combined_text = "\n\n---\n\n".join(
            f"SOURCE: {url}\n{text[:5000]}" for url, text in list(pages.items())[:5]
        )

        raw = _call_claude(EXTRACT_SYSTEM, f"Extract true crime cases from this content:\n\n{combined_text}")
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]

        start = text.find("[")
        end = text.rfind("]")
        candidates = []
        if start != -1 and end != -1:
            try:
                candidates = json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass

        db.execute(
            "INSERT INTO search_log (query, search_date, candidates_found, zero_result) VALUES (?, ?, ?, 0)",
            (query, datetime.now().isoformat(), len(candidates))
        )
        db.commit()

        print(f"    Found {len(candidates)} candidates", flush=True)
        all_candidates.extend(candidates)
        time.sleep(1)

    if not all_candidates:
        print("\nNo candidates found.", flush=True)
        return

    # Dedup, grade, and insert
    print(f"\nProcessing {len(all_candidates)} candidates...\n", flush=True)
    added = 0
    dupes = 0
    rejected = 0

    for candidate in all_candidates:
        name = slugify(candidate.get("name", candidate.get("title", "")))
        title = candidate.get("title", "")
        summary = candidate.get("summary", "")
        source_url = candidate.get("source_url", "")

        if not name or not title:
            continue

        # Dedup check
        existing = check_duplicate(db, name, title, summary)
        if existing:
            merge_duplicate(db, existing["id"], [source_url])
            print(f"  DUPE: {title[:50]} → merged into '{existing['name']}'", flush=True)
            dupes += 1
            continue

        # Grade
        print(f"  Grading: {title[:50]}...", flush=True)
        grade_result = grade_story(title, summary)
        if not grade_result:
            print(f"    Grading failed — skipping", flush=True)
            continue

        # Competitor coverage check
        coverage = check_youtube_coverage(title, name)

        # Decide status
        status = decide_status(grade_result, coverage)

        # Insert
        db.execute("""
            INSERT OR IGNORE INTO stories
            (name, title, pitch, grade, visual_potential, grade_reasoning, visual_note,
             competitor_coverage, timing_type, crime_year, resolution_year, category,
             source_show, source_urls, status, discovery_date, topic_prompt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            name, title,
            grade_result.get("pitch", ""),
            grade_result.get("grade", 0),
            grade_result.get("visual_potential", 5),
            grade_result.get("reasoning", ""),
            grade_result.get("visual_note", ""),
            json.dumps(coverage),
            grade_result.get("timing_type", "historical"),
            grade_result.get("crime_year"),
            grade_result.get("resolution_year"),
            grade_result.get("category", "other"),
            None,  # source_show (web search, not catalog)
            json.dumps([source_url] if source_url else []),
            status,
            datetime.now().isoformat(),
            grade_result.get("topic_prompt", ""),
        ))
        db.commit()

        grade = grade_result.get("grade", 0)
        visual = grade_result.get("visual_potential", 0)
        print(f"    Grade: {grade}/10 | Visual: {visual}/10 | Status: {status}", flush=True)
        print(f"    Pitch: {grade_result.get('pitch', '')[:80]}", flush=True)

        if status == "rejected":
            rejected += 1
        else:
            added += 1

    print(f"\nDone: {added} added, {dupes} duplicates merged, {rejected} rejected", flush=True)


# ─── Source (Catalog) Command ────────────────────────────────────────────────

def cmd_source(args, db):
    """Process a show catalog."""
    if args.source == "all":
        if not CATALOGS_DIR.exists():
            print(f"No catalogs directory at {CATALOGS_DIR}", file=sys.stderr)
            return
        catalogs = sorted(CATALOGS_DIR.glob("*.json"))
        if not catalogs:
            print(f"No catalog files in {CATALOGS_DIR}", file=sys.stderr)
            return
        for catalog in catalogs:
            print(f"\n=== Processing catalog: {catalog.stem} ===\n", flush=True)
            _process_catalog(catalog, db)
    else:
        catalog_name = args.source.replace("-", "_")
        catalog_path = CATALOGS_DIR / f"{catalog_name}.json"
        if not catalog_path.exists():
            print(f"Catalog not found: {catalog_path}", file=sys.stderr)
            print(f"Available catalogs: {', '.join(p.stem for p in CATALOGS_DIR.glob('*.json'))}")
            return
        _process_catalog(catalog_path, db)


def _process_catalog(catalog_path, db):
    """Process a single show catalog file."""
    episodes = json.loads(catalog_path.read_text(encoding="utf-8"))
    show_name = catalog_path.stem
    print(f"  {len(episodes)} episodes in catalog", flush=True)

    added = 0
    dupes = 0

    for ep in episodes:
        case = ep.get("case", "")
        title = ep.get("title", case)
        category = ep.get("category", "other")

        if not case:
            continue

        name = slugify(case)

        # Dedup check
        existing = check_duplicate(db, name, case, case)
        if existing:
            merge_duplicate(db, existing["id"], [], new_source_show=show_name)
            dupes += 1
            continue

        # Quick web search for case summary
        print(f"  Researching: {case[:50]}...", flush=True)
        urls = _web_search(case, num_results=5)
        summary = ""
        if urls:
            pages = _fetch_urls_parallel(urls, max_workers=4, max_urls=3)
            summary = "\n\n".join(list(pages.values())[:2])[:5000]

        if not summary:
            summary = case

        # Grade
        grade_result = grade_story(case, summary)
        if not grade_result:
            print(f"    Grading failed — skipping", flush=True)
            continue

        # Override category from catalog if available
        if category and category != "other":
            grade_result["category"] = category

        # Competitor coverage
        coverage = check_youtube_coverage(case, name)
        status = decide_status(grade_result, coverage)

        db.execute("""
            INSERT OR IGNORE INTO stories
            (name, title, pitch, grade, visual_potential, grade_reasoning, visual_note,
             competitor_coverage, timing_type, crime_year, resolution_year, category,
             source_show, source_urls, status, discovery_date, topic_prompt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            name, case,
            grade_result.get("pitch", ""),
            grade_result.get("grade", 0),
            grade_result.get("visual_potential", 5),
            grade_result.get("reasoning", ""),
            grade_result.get("visual_note", ""),
            json.dumps(coverage),
            grade_result.get("timing_type", "historical"),
            grade_result.get("crime_year"),
            grade_result.get("resolution_year"),
            grade_result.get("category", category),
            show_name,
            json.dumps([]),
            status,
            datetime.now().isoformat(),
            grade_result.get("topic_prompt", ""),
        ))
        db.commit()

        grade = grade_result.get("grade", 0)
        visual = grade_result.get("visual_potential", 0)
        print(f"    Grade: {grade}/10 | Visual: {visual}/10 | Status: {status}", flush=True)
        added += 1
        time.sleep(1)

    print(f"\n  Done: {added} added, {dupes} duplicates merged", flush=True)


# ─── List Command ────────────────────────────────────────────────────────────

def cmd_list(args, db):
    """List stories from the database."""
    query = "SELECT * FROM stories WHERE 1=1"
    params = []

    if args.status:
        query += " AND status = ?"
        params.append(args.status)

    if args.category:
        query += " AND category = ?"
        params.append(args.category)

    rows = db.execute(query, params).fetchall()

    if not rows:
        print("No stories found.", flush=True)
        return

    # Sort by composite score
    scored = [(row, compute_score(row)) for row in rows]
    scored.sort(key=lambda x: x[1], reverse=True)

    print(f"\n{'#':<4} {'Score':>6} {'G':>2} {'V':>2} {'Status':<12} {'Category':<16} {'Title'}", flush=True)
    print("-" * 90, flush=True)

    for i, (row, score) in enumerate(scored):
        timing_flag = ""
        if row["timing_type"] == "resolved_historical":
            timing_flag = " *"
        elif row["timing_type"] == "recent":
            timing_flag = " !"

        print(
            f"{i+1:<4} {score:>6.1f} {row['grade']:>2} {row['visual_potential'] or 0:>2} "
            f"{row['status']:<12} {(row['category'] or 'other'):<16} "
            f"{row['title'][:40]}{timing_flag}",
            flush=True
        )

    print(f"\n{len(scored)} stories (* = resolved historical, ! = recent)", flush=True)

    # Show pitch for top 5
    if len(scored) > 0:
        print(f"\nTop pitches:", flush=True)
        for row, score in scored[:5]:
            print(f"  [{row['name']}] {row['pitch'][:100]}", flush=True)


# ─── Queue / Reject Commands ────────────────────────────────────────────────

def cmd_queue(args, db):
    """Mark a story as queued."""
    result = db.execute("UPDATE stories SET status = 'queued' WHERE name = ?", (args.queue,))
    db.commit()
    if result.rowcount:
        print(f"Queued: {args.queue}", flush=True)
    else:
        print(f"Story not found: {args.queue}", file=sys.stderr)


def cmd_reject(args, db):
    """Mark a story as rejected."""
    result = db.execute("UPDATE stories SET status = 'rejected' WHERE name = ?", (args.reject,))
    db.commit()
    if result.rowcount:
        print(f"Rejected: {args.reject}", flush=True)
    else:
        print(f"Story not found: {args.reject}", file=sys.stderr)


# ─── Grade Command ───────────────────────────────────────────────────────────

def cmd_grade(args, db):
    """Re-grade a specific story."""
    row = db.execute("SELECT * FROM stories WHERE name = ?", (args.grade_name,)).fetchone()
    if not row:
        print(f"Story not found: {args.grade_name}", file=sys.stderr)
        return

    print(f"Re-grading: {row['title']}...", flush=True)

    # Fetch fresh summary
    urls = _web_search(row["title"], num_results=5)
    summary = ""
    if urls:
        pages = _fetch_urls_parallel(urls, max_workers=4, max_urls=3)
        summary = "\n\n".join(list(pages.values())[:2])[:5000]

    if not summary:
        summary = row["title"] + " " + (row["pitch"] or "")

    grade_result = grade_story(row["title"], summary)
    if not grade_result:
        print("  Grading failed", flush=True)
        return

    coverage = check_youtube_coverage(row["title"], row["name"])
    status = decide_status(grade_result, coverage)

    db.execute("""
        UPDATE stories SET
            pitch = ?, grade = ?, visual_potential = ?, grade_reasoning = ?,
            visual_note = ?, competitor_coverage = ?, timing_type = ?,
            crime_year = ?, resolution_year = ?, category = ?, status = ?,
            topic_prompt = ?
        WHERE id = ?
    """, (
        grade_result.get("pitch", ""),
        grade_result.get("grade", 0),
        grade_result.get("visual_potential", 5),
        grade_result.get("reasoning", ""),
        grade_result.get("visual_note", ""),
        json.dumps(coverage),
        grade_result.get("timing_type", "historical"),
        grade_result.get("crime_year"),
        grade_result.get("resolution_year"),
        grade_result.get("category", "other"),
        status,
        grade_result.get("topic_prompt", ""),
        row["id"],
    ))
    db.commit()

    print(f"  Grade: {grade_result.get('grade', 0)}/10 | Visual: {grade_result.get('visual_potential', 0)}/10 | Status: {status}", flush=True)
    print(f"  Pitch: {grade_result.get('pitch', '')[:100]}", flush=True)


# ─── Add Command ─────────────────────────────────────────────────────────────

def cmd_add(args, db):
    """Manually add a story."""
    name = slugify(args.name)
    db.execute("""
        INSERT OR IGNORE INTO stories
        (name, title, pitch, grade, visual_potential, status, discovery_date, topic_prompt, category)
        VALUES (?, ?, ?, ?, ?, 'discovered', ?, ?, 'other')
    """, (
        name,
        args.title or name,
        args.topic or "",
        5,  # default grade — re-grade later
        5,  # default visual
        datetime.now().isoformat(),
        args.topic or "",
    ))
    db.commit()
    print(f"Added: {name} (run --grade {name} to evaluate)", flush=True)


# ─── Next Command ────────────────────────────────────────────────────────────

def cmd_next(args, db):
    """Start the highest-scored queued story."""
    rows = db.execute("SELECT * FROM stories WHERE status = 'queued'").fetchall()
    if not rows:
        print("No queued stories. Run --search or --source first.", flush=True)
        return

    # Sort by composite score
    scored = [(row, compute_score(row)) for row in rows]
    scored.sort(key=lambda x: x[1], reverse=True)
    story, score = scored[0]

    print(f"Starting: {story['title']}", flush=True)
    print(f"  Score: {score:.1f} | Grade: {story['grade']} | Visual: {story['visual_potential']}", flush=True)
    print(f"  Pitch: {story['pitch']}", flush=True)

    # Update status
    db.execute("UPDATE stories SET status = 'in-progress' WHERE id = ?", (story["id"],))
    db.commit()

    # Build command
    topic = story["topic_prompt"] or story["title"]
    name = story["name"]
    project_dir = PROJECT_ROOT / f"{name}_project"

    cmd = [
        sys.executable, str(SCRIPTWRITER_DIR / "create_project.py"),
        "--topic", topic,
        "--name", name,
    ]
    if args.no_pipeline:
        cmd.append("--no-pipeline")

    print(f"\n  Running: python3 scriptwriter/create_project.py --name {name}\n", flush=True)
    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT))

    # Check completion
    script_path = project_dir / "script.txt"
    if script_path.exists() and script_path.stat().st_size > 100:
        db.execute(
            "UPDATE stories SET status = 'completed', project_dir = ? WHERE id = ?",
            (str(project_dir), story["id"])
        )
        db.commit()
        print(f"\n  Completed: {name} → {project_dir}", flush=True)
    elif result.returncode != 0:
        db.execute("UPDATE stories SET status = 'queued' WHERE id = ?", (story["id"],))
        db.commit()
        print(f"\n  Failed — returned to queue", flush=True)


# ─── Main ────────────────────────────────────────────────────────────────────

def main():

    parser = argparse.ArgumentParser(description="Story discovery and queue management")

    # Discovery
    parser.add_argument("--search", action="store_true", help="Web search for new stories")
    parser.add_argument("--queries", nargs="+", help="Custom search queries")
    parser.add_argument("--source", type=str, help="Process a show catalog (name or 'all')")

    # Queue management
    parser.add_argument("--list", action="store_true", help="List stories")
    parser.add_argument("--status", type=str, help="Filter by status")
    parser.add_argument("--category", type=str, help="Filter by category")
    parser.add_argument("--queue", type=str, metavar="NAME", help="Mark story as queued")
    parser.add_argument("--reject", type=str, metavar="NAME", help="Mark story as rejected")
    parser.add_argument("--grade", type=str, metavar="NAME", dest="grade_name", help="Re-grade a story")

    # Manual add
    parser.add_argument("--add", action="store_true", help="Manually add a story")
    parser.add_argument("--name", type=str, help="Story slug name")
    parser.add_argument("--title", type=str, help="Story title")
    parser.add_argument("--topic", type=str, help="Topic description")

    # Pipeline
    parser.add_argument("--next", action="store_true", help="Start highest-scored queued story")
    parser.add_argument("--no-pipeline", action="store_true", help="Stop after script.txt")

    args = parser.parse_args()

    db = get_db()

    if args.search:
        cmd_search(args, db)
    elif args.source:
        cmd_source(args, db)
    elif args.list:
        cmd_list(args, db)
    elif args.queue:
        cmd_queue(args, db)
    elif args.reject:
        cmd_reject(args, db)
    elif args.grade_name:
        cmd_grade(args, db)
    elif args.add:
        if not args.name:
            print("--add requires --name", file=sys.stderr)
            sys.exit(1)
        cmd_add(args, db)
    elif args.next:
        cmd_next(args, db)
    else:
        parser.print_help()

    db.close()


if __name__ == "__main__":
    main()
