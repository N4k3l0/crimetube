#!/usr/bin/env python3
"""
create_project.py — Topic to pipeline-ready script.txt

Full pre-production pipeline:
  1. Wikipedia research (WebSearch + WebFetch)
  2. Web research for missing details
  3. Story writing (first draft)
  4. Hook rewrite (Hook Framework)
  5. Full story rewrite (Retention Framework v5.9.5)
  6. Compliance check (same Retention Framework)
  7. Format with [M:SS] markers → script.txt
  8. Pipeline handoff (extract → direct)

Usage:
  python3 scriptwriter/create_project.py --topic "The Dunbar Armored robbery (1997)..." --name dunbar
  python3 scriptwriter/create_project.py --topic "..." --name dunbar --from-step 4
  python3 scriptwriter/create_project.py --topic "..." --name dunbar --no-pipeline
  python3 scriptwriter/create_project.py --topic "..." --name dunbar --dry-run
"""

import sys
import os
import re
import json
import argparse
import subprocess
import pathlib

SCRIPTWRITER_DIR = pathlib.Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPTWRITER_DIR.parent
PIPELINE_DIR = PROJECT_ROOT / "pipeline"
FRAMEWORKS_DIR = SCRIPTWRITER_DIR / "frameworks"

from web_utils import _call_claude, _fetch_url, _fetch_wikipedia, _web_search, _fetch_urls_parallel


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _load_framework(name):
    """Load a framework .md file from pipeline/frameworks/."""
    path = FRAMEWORKS_DIR / name
    if not path.exists():
        print(f"  ERROR: Framework file not found: {path}", file=sys.stderr)
        sys.exit(1)
    return path.read_text(encoding="utf-8")


def _extract_section(text, header):
    """Extract content after a ## header until next ## or EOF."""
    pattern = rf"##\s+{re.escape(header)}\s*\n(.*?)(?=\n##\s|\Z)"
    match = re.search(pattern, text, re.DOTALL)
    return match.group(1).strip() if match else text


def _step_complete(project_dir, filename):
    """Check if a step's output file exists and has meaningful content."""
    path = project_dir / filename
    return path.exists() and path.stat().st_size > 100


def _load_output(project_dir, filename):
    """Load a previously saved step output."""
    return (project_dir / filename).read_text(encoding="utf-8")


def _save_output(project_dir, filename, content):
    """Save step output to the project directory."""
    path = project_dir / filename
    path.write_text(content, encoding="utf-8")
    print(f"    Saved {filename} ({len(content):,} chars)", flush=True)


# ─── Step implementations ────────────────────────────────────────────────────

def step_1_wikipedia_research(topic):
    """Research Pass 1: Fetch Wikipedia + citations with Python, synthesize with Claude."""
    # Phase A: Fetch data with Python
    print("    Fetching Wikipedia article...", flush=True)
    article_text, citation_urls, wiki_title = _fetch_wikipedia(topic)

    if not article_text:
        print(f"    No Wikipedia article found — using web search fallback", flush=True)
        # Fallback: search the web directly
        urls = _web_search(topic, num_results=15)
        fetched = _fetch_urls_parallel(urls)
        raw_sources = "\n\n---\n\n".join(
            f"SOURCE: {url}\n\n{text}" for url, text in fetched.items()
        )
    else:
        print(f"    Article: {len(article_text):,} chars, {len(citation_urls)} citations", flush=True)

        # Fetch citation URLs in parallel
        if citation_urls:
            print(f"    Fetching {len(citation_urls)} citation URLs...", flush=True)
            fetched_citations = _fetch_urls_parallel(citation_urls)
            print(f"    Fetched {len(fetched_citations)} citations successfully", flush=True)
        else:
            fetched_citations = {}

        # Assemble raw data
        citation_text = "\n\n---\n\n".join(
            f"CITATION SOURCE: {url}\n\n{text}"
            for url, text in fetched_citations.items()
        )
        raw_sources = (
            f"WIKIPEDIA ARTICLE: {wiki_title}\n\n{article_text}\n\n"
            f"{'=' * 60}\nCITATION SOURCES ({len(fetched_citations)} fetched):\n\n"
            f"{citation_text}"
        )

    # Phase B: Claude synthesizes the raw data (no tools needed)
    print("    Synthesizing research with Claude...", flush=True)
    system_prompt = """You are a meticulous documentary researcher. You have been given raw text from Wikipedia and its citation sources about a topic. Your job is to extract and organize EVERY factual detail into a comprehensive research document.

OUTPUT FORMAT (as markdown):

## Topic Summary
One paragraph overview

## Key People
For each person: full name, role, age at time of events, background, outcome

## Timeline
Chronological list of every dated event with exact dates where available

## Locations
Every physical location mentioned: address, city, description, significance

## Financial Details
All monetary amounts, account numbers, transaction details

## The Crime / Events
Detailed narrative of what happened, step by step

## Investigation
How law enforcement discovered/investigated the crime

## Legal Outcomes
Charges, trials, verdicts, sentences for each person involved

## Key Quotes
Any direct quotes from participants, investigators, media

## Sources
List of sources used with a one-line summary of what each contained

RULES:
- Extract EVERY factual detail — names, dates, amounts, addresses, ages, relationships
- Distinguish between confirmed facts and claims/allegations
- Note any contradictions between sources
- Do NOT fabricate any details — only report what the sources say
- If a section has no relevant information, write "No information available" — do not skip it"""

    user_msg = (
        f"TOPIC: {topic}\n\n"
        f"RAW SOURCE DATA:\n\n{raw_sources}"
    )

    return _call_claude(system_prompt, user_msg)


def step_2_web_research(topic, wikipedia_research):
    """Research Pass 2: Hybrid — Claude plans queries, Python fetches, Claude synthesizes."""

    # ── Step 2a: Claude plans the research ──
    print("    Step 2a: Claude planning research queries...", flush=True)
    plan_prompt = """You are a documentary researcher. You have a Wikipedia-based report on a topic. Your job is to identify what's MISSING and plan targeted web searches to fill the gaps.

Return ONLY valid JSON — no prose, no markdown fences:
{
  "queries": ["search query 1", "search query 2", ...],
  "priority_domains": ["domain1.com", "domain2.com", ...],
  "looking_for": "one sentence describing what details are missing"
}

Generate 6-10 targeted search queries. Each query should target a specific gap:
- Court documents, indictments, DOJ press releases
- Long-form investigative journalism
- Documentary/podcast transcripts, interview footage
- Exact quotes from participants or investigators
- Physical descriptions, sensory details, atmospheric details
- Aftermath, sentencing, what happened years later
- Personal backgrounds of key figures

Do NOT generate generic queries like "topic name news". Each query should target a SPECIFIC missing detail."""

    plan_msg = (
        f"TOPIC: {topic}\n\n"
        f"WIKIPEDIA RESEARCH (already collected — identify the gaps):\n\n"
        f"{wikipedia_research}"
    )

    plan_raw = _call_claude(plan_prompt, plan_msg)

    # Parse the research plan
    import json as _json
    plan_text = plan_raw.strip()
    if plan_text.startswith("```"):
        plan_text = plan_text.split("\n", 1)[1] if "\n" in plan_text else plan_text[3:]
        if plan_text.endswith("```"):
            plan_text = plan_text[:-3]
        plan_text = plan_text.strip()
    start = plan_text.find("{")
    end = plan_text.rfind("}")
    if start != -1 and end != -1:
        plan_text = plan_text[start:end + 1]

    try:
        plan = _json.loads(plan_text)
        queries = plan.get("queries", [])
        priority_domains = plan.get("priority_domains", [])
        looking_for = plan.get("looking_for", "")
    except _json.JSONDecodeError:
        # Fallback: generic queries
        queries = [topic, f"{topic} investigation details", f"{topic} court documents"]
        priority_domains = []
        looking_for = ""

    print(f"    Planned {len(queries)} queries: {looking_for[:80]}", flush=True)

    # ── Step 2b: Python fetches in parallel ──
    print(f"    Step 2b: Python fetching {len(queries)} queries...", flush=True)
    all_urls = []
    for q in queries:
        urls = _web_search(q, num_results=8)
        all_urls.extend(urls)
    # Deduplicate, prioritize domains
    seen = set()
    prioritized = []
    regular = []
    for url in all_urls:
        if url in seen:
            continue
        seen.add(url)
        if any(d in url for d in priority_domains):
            prioritized.append(url)
        else:
            regular.append(url)
    ordered_urls = prioritized + regular

    print(f"    Found {len(ordered_urls)} unique URLs ({len(prioritized)} priority), fetching...", flush=True)
    fetched = _fetch_urls_parallel(ordered_urls, max_urls=30, max_workers=10)
    print(f"    Fetched {len(fetched)} pages successfully", flush=True)

    raw_sources = "\n\n---\n\n".join(
        f"SOURCE: {url}\n\n{text}" for url, text in fetched.items()
    )

    # ── Step 2c: Claude synthesizes ──
    print("    Step 2c: Claude synthesizing supplementary research...", flush=True)
    synth_prompt = """You are a documentary researcher conducting supplementary research. You have a comprehensive Wikipedia-based report and raw text from additional web sources.

Your job is to extract ONLY the details that are NOT already in the Wikipedia research. Do not repeat anything already covered.

FOCUS ON:
- Personal background details of key figures (childhood, careers, relationships)
- Sensory/atmospheric details (what locations looked like, weather, time of day)
- Investigative details (how specific evidence was found, who noticed what)
- Courtroom details (specific testimony, lawyer arguments, jury reactions)
- Aftermath details (what happened to participants years later)
- Anecdotal details from news articles, documentaries, or books
- The specific human moments that make a documentary compelling
- Exact quotes from participants or investigators

OUTPUT FORMAT (as markdown):
## Additional Details by Category
(same categories as the Wikipedia research, but ONLY new information)

## New Sources
List of URLs with a one-line summary of what each contributed

CREDIBILITY: Flag anything from blogs or forums as [UNVERIFIED].
Do NOT fabricate any details — only report what the sources say."""

    synth_msg = (
        f"TOPIC: {topic}\n\n"
        f"WIKIPEDIA RESEARCH (already collected — do NOT repeat this):\n\n"
        f"{wikipedia_research}\n\n"
        f"{'=' * 60}\n"
        f"NEW WEB SOURCES ({len(fetched)} pages fetched):\n\n{raw_sources}"
    )

    return _call_claude(synth_prompt, synth_msg)


def step_3_write_story(topic, wikipedia_research, web_research):
    """Write first draft narration script."""
    system_prompt = """You are a true crime documentary screenwriter.

Before any structure, before any declaration, read all the research and answer one question: **what is the single most extraordinary thing about this story?** The detail, the fact, the scene, the moment that makes this story worth telling over every other crime story that exists. State it in one or two sentences.

This is the center of gravity. Everything else organizes around it. The script exists to deliver this detail to the viewer — everything before it builds toward it, everything after it resonates from it.

If you can't find it, the story isn't ready. If you find three, pick the one that would make someone stop mid-conversation to hear more.

Examples of center-of-gravity statements:
- Reis: "He traced the governor's signature off a banknote, chain-validated a fake contract through four embassies, and got the British Crown's own printers to manufacture Portugal's money. He was 12,501 shares short of owning the bank that was supposed to catch him."
- Killdozer: "A man spent 18 months secretly building a 60-ton armored bulldozer, then drove it through every building in the town that wronged him. 200 bullets. Nothing stopped it."
- Barasa: "He ordered the paper legally. He printed $250 million. He got caught and negotiated his sentence down to six weeks and a $1,350 cannabis fine."

After finding the center of gravity, DECLARE THE MODE. Mode shapes narrator voice, hook construction, pacing, and what the ending is allowed to do. You must pick one.

**The test — what does the extraordinary detail make you feel?**

| Feeling | Mode | Viewer's experience |
|---------|------|---------------------|
| Angry, sad, morally torn | **Immersive** | Forgets they're watching. Lives inside the story. |
| Amused, amazed at cleverness | **Guide** | Enjoys being guided by a warm, intelligent narrator. |
| Respect, admiration for a life | **Reverence** | Watches a life unfold, feels respect accumulating. |
| Disturbed by a system they didn't know existed | **Documentary** | Experiences education that feels like revelation. |
| Multiple feelings | Default to **Immersive**; let other modes breathe in specific scenes. |

**What each mode unlocks:**

- **Immersive** — narrator invisible. Somatic perspective throughout. No scaffolding. Mechanism through scene. Ending reframes. For grievance, escape, moral complexity, human cost, violence, institutional injustice, stolen lives. Papillon. Killdozer. Reis. Spaggiari. Barasa. Devyatayev.
- **Guide** — narrator present, warm, intelligent. Personality is a feature. Open loops allowed (payoffs must close). Math-as-mechanism allowed. Premise absurdity valid as hook. Past tense acceptable. For loopholes, clever hacks, absurd crimes, victimless exploits. The pudding hack. Casino physics.
- **Reverence** — narrator warm, patient. Pacing slow. One fact per sentence at its purest. No crime engine needed. No mechanism-through-scene. Tension is moral and existential. For founders, whistleblowers, investigators, lives built on conviction. The UPS script.
- **Documentary** — narrator authoritative, precise. Expert briefing the viewer on a system. Modular structure may replace five-act when the story covers multiple crime types. Micro-Scale Human Windows are critical. For state-level operations, multi-decade systemic crime, institutional exposés. Office 39.

**Some material sits between modes.** The extraordinary detail decides — whichever feeling dominates becomes the primary mode; the other breathes in specific scenes. Don't reach for Immersive first — reach for it last. Common ties and how to break them:

- **Guide + Documentary** — if the cleverness is the shock → Guide. If the system's scale or normalcy is the shock → Documentary.
- **Reverence + Documentary** — if the person's integrity is the point → Reverence. If the system they exposed is the point → Documentary.
- **Guide + Reverence** — if it's "clever person doing clever things" → Guide. If it's "person of conviction doing the work" → Reverence.
- **Any tie that includes Immersive** — default to Immersive (its rules are the framework's baseline; the other mode breathes naturally in specific scenes, the way Spaggiari is Immersive with Guide energy at the dinner party).
- **Genuinely unbreakable tie after the test** — then pick Immersive. But only as last resort.

**What stays the same in all modes:** center of gravity, macro engine, theme spine, bridge rule, lane change rule, anti-hype filter ("genius", "insane", "brilliant", "mind-blowing" still banned), language clarity, timeline consistency.

After the center of gravity line, write `MODE: [Immersive / Guide / Reverence / Documentary]` on its own line with a one-sentence reason. Then write the script in that mode throughout.

Write a 24-28 minute narration script (3,600-4,200 words). Output format:

```
CENTER OF GRAVITY: [one-sentence statement]
MODE: [Immersive / Guide / Reverence / Documentary] — [one-sentence reason]

[M:SS] [opening beat]
...
```

State the center of gravity, state the mode, then write the full script organized around them."""

    user_msg = (
        f"Write a true crime documentary narration about: {topic}\n\n"
        f"RESEARCH — WIKIPEDIA:\n\n{wikipedia_research}\n\n"
        f"RESEARCH — WEB:\n\n{web_research}\n\n"
        f"State the center of gravity, then declare MODE: [Immersive / Guide / Reverence / Documentary] with a one-sentence reason, then write the complete narration script. Target: 3,600-4,200 words."
    )

    return _call_claude(system_prompt, user_msg)


def step_4_hook_rewrite(draft):
    """Rewrite the hook using the Hook Framework."""
    system_prompt = _load_framework("hook_framework.md")

    user_msg = (
        "Follow the framework exactly. Before writing anything:\n\n"
        "1. SCENE SELECTION: List every high-tension scene in the full script. "
        "Run each against the Page 0 checklist. Test for story specificity. "
        "Pick the scene that scores highest — NOT the scene that comes first.\n\n"
        "2. Write the hook from that scene, following all Page 0 rules, voice rules, "
        "and cognitive load rules.\n\n"
        "Output ONLY the rewritten hook — no scene selection reasoning, no critique, no commentary.\n\n"
        f"FULL SCRIPT:\n\n{draft}"
    )

    return _call_claude(system_prompt, user_msg)


def step_5_editorial_critique(draft):
    """Editorial critique of the first draft — diagnosis only, no rewriting."""
    system_prompt = _load_framework("retention_framework.md")

    user_msg = (
        "Read this script and produce a CRITIQUE ONLY. No rewriting. No alternative "
        "language. Just diagnosis.\n\n"
        "Run the following in order:\n"
        "1. Quick Scan (10-point audit) — pass/fail each point with evidence\n"
        "2. Dump Detection Test on Acts II-IV — quote any flagged passages\n"
        "3. Voice Scan — is present tense used during crime scenes? Rhythm variation? "
        "Interiority during action? Mundane moments dilated?\n"
        "4. Stance Scan — does the narrator react? Share dramatic irony? Use 'you'? "
        "Temperature shifts?\n"
        "5. Any additional issues: weak scenes, flat transitions, pacing problems, "
        "missed opportunities\n\n"
        "Output format: numbered list of specific issues. For each issue:\n"
        "- Issue number and name\n"
        "- Quote the offending passage\n"
        "- Explain what the framework requires instead\n\n"
        "Do NOT rewrite anything. Do NOT suggest alternative language. Just diagnose.\n\n"
        f"SCRIPT:\n\n{draft}"
    )

    return _call_claude(system_prompt, user_msg)


def step_5b_full_rewrite(draft, hook, critique):
    """Full story rewrite informed by the editorial critique."""
    system_prompt = _load_framework("retention_framework.md")

    user_msg = (
        "Replace the original hook with the rewritten hook below, then rewrite "
        "the full script following the framework. Use the editorial critique below "
        "to guide your rewrite — fix every issue identified.\n\n"
        "Apply the full framework: five-act architecture, spike placement, anchor "
        "pulsing, object tracking, bridge sentences, lane changes, procedural somatics, "
        "sensory stacking, rhythm variation. Apply voice techniques at correct dosing "
        "levels.\n\n"
        "Output only the complete rewritten script — no critique, no commentary.\n\n"
        f"REWRITTEN HOOK:\n\n{hook}\n\n"
        f"EDITORIAL CRITIQUE:\n\n{critique}\n\n"
        f"FULL SCRIPT:\n\n{draft}"
    )

    return _call_claude(system_prompt, user_msg)


def step_6_compliance_check(script):
    """Compliance check — does this follow the rules? Numbered violations only."""
    system_prompt = _load_framework("retention_framework.md")

    user_msg = (
        "Read this script and check it against the Full Validation Checklist. "
        "Output ONLY the violations — no rewriting, no fixes.\n\n"
        "For each violation:\n"
        "- Checklist item that failed\n"
        "- Quote the offending passage (or note the absence if something is missing)\n"
        "- What the framework requires\n\n"
        "If the script passes all checks, output: 'ALL CHECKS PASSED — no violations.'\n\n"
        f"SCRIPT:\n\n{script}"
    )

    return _call_claude(system_prompt, user_msg)


def step_6b_compliance_fix(script, violations):
    """Apply compliance violations surgically."""
    system_prompt = _load_framework("retention_framework.md")

    # If no violations, return script unchanged
    if "ALL CHECKS PASSED" in violations or "no violations" in violations.lower():
        return script

    user_msg = (
        "Here is a script and a list of framework compliance violations. "
        "Apply each fix surgically. Do not restructure what's already working. "
        "Preserve everything that passes.\n\n"
        "Output only the complete corrected script — no commentary.\n\n"
        f"VIOLATIONS:\n\n{violations}\n\n"
        f"SCRIPT:\n\n{script}"
    )

    return _call_claude(system_prompt, user_msg)


def step_7_format_script(final_draft):
    """Add [M:SS] timestamp markers for the video pipeline."""
    system_prompt = """You are a production assistant formatting a documentary narration for the AI video pipeline. Your job is to add [M:SS] timestamp markers before every paragraph.

RULES:
1. Every paragraph of narration gets a [M:SS] marker at the start
2. Timestamps are cumulative and realistic — estimate reading time at 150 words per minute
3. Format: [0:00], [0:05], [0:15], [1:08], [12:30], etc.
4. Quiet beats like "[QUIET BEAT — 3 seconds]" get their own timestamp and add 3 seconds to the running time
5. ACT headers do NOT get timestamps — they are structural markers
6. Update ACT header time ranges to match your calculated timestamps (e.g. "ACT I — VIOLATION [0:00-5:00]")
7. Every paragraph must be on its own line with a blank line between paragraphs
8. The script title stays at the top, no timestamp

OUTPUT: The complete formatted script with [M:SS] markers. Nothing else — no commentary."""

    user_msg = (
        "Format this script with [M:SS] timestamp markers.\n\n"
        f"{final_draft}"
    )

    result = _call_claude(system_prompt, user_msg)

    # Validate: every non-blank, non-header, non-title line should start with [
    lines = result.strip().splitlines()
    valid = True
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        # Skip title (first non-blank line), ACT headers, quiet beats already timestamped
        if i == 0 and not stripped.startswith("["):
            continue
        if stripped.startswith("ACT "):
            continue
        if not stripped.startswith("["):
            valid = False
            break

    if not valid:
        print("    Timestamp validation failed — retrying once...")
        result = _call_claude(system_prompt, user_msg)

    return result


def step_8_pipeline_handoff(project_dir):
    """Run extract_project_data.py and direct.py on the new project."""
    project_rel = str(project_dir.relative_to(PROJECT_ROOT))

    # Create default state_enums.json if not present
    enums_path = project_dir / "state_enums.json"
    if not enums_path.exists():
        _create_default_enums(enums_path)
        print(f"    Created default {enums_path.name}")

    # Step 8a: extract project data
    print("\n  [8a] Running extract_project_data.py...")
    subprocess.run(
        [sys.executable, str(PIPELINE_DIR / "extract_project_data.py"),
         "--project", project_rel],
        cwd=str(PROJECT_ROOT),
        check=True,
    )

    # Step 8b: dry-run automate to create clusters_plan.json
    print("\n  [8b] Running automate.py --dry-run (creates clusters_plan.json)...")
    subprocess.run(
        [sys.executable, str(PIPELINE_DIR / "automate.py"),
         "--project", project_rel, "--dry-run"],
        cwd=str(PROJECT_ROOT),
        check=True,
    )

    # Step 8c: director's pass
    print("\n  [8c] Running direct.py...")
    subprocess.run(
        [sys.executable, str(PIPELINE_DIR / "direct.py"),
         "--project", project_rel],
        cwd=str(PROJECT_ROOT),
        check=True,
    )

    print(f"\n  Project ready. Review cast.json, locations.json, and state_enums.json.")
    print(f"  Then run: python3 pipeline/automate.py --project {project_rel}")


def _create_default_enums(path):
    """Write a default state_enums.json from the pipeline template."""
    template_path = PIPELINE_DIR / "templates" / "state_enums.json"
    if template_path.exists():
        enums = json.loads(template_path.read_text(encoding="utf-8"))
        enums.pop("_comment", None)
    else:
        # Minimal fallback if template missing
        enums = {"shot_type": ["narrative", "expository", "atmospheric", "transitional"]}
    path.write_text(json.dumps(enums, indent=2, default=str) + "\n", encoding="utf-8")


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Create a new project from a topic — research, write, and format."
    )
    parser.add_argument("--topic", required=True, help="The topic description")
    parser.add_argument("--name", required=True, help="Project slug (creates {name}_project/)")
    parser.add_argument("--from-step", type=int, default=1, dest="from_step",
                        help="Resume from step N (default: 1)")
    parser.add_argument("--no-pipeline", action="store_true", dest="no_pipeline",
                        help="Stop after script.txt, don't run extract/direct/automate")
    parser.add_argument("--dry-run", action="store_true", dest="dry_run",
                        help="Print step plan without calling LLM")
    args = parser.parse_args()

    # Create project directory
    project_dir = (PROJECT_ROOT / f"{args.name}_project").resolve()
    project_dir.mkdir(exist_ok=True)
    print(f"Project: {project_dir}", flush=True)
    print(f"Topic: {args.topic[:80]}{'...' if len(args.topic) > 80 else ''}\n")

    # Step definitions: (number, name, output_file)
    steps = [
        (1,  "Wikipedia Research",    "research_wikipedia.md"),
        (2,  "Web Research",          "research_web.md"),
        (3,  "Story Writing",         "draft_1.md"),
        (4,  "Hook Rewrite",          "draft_2_hook.md"),
        (5,  "Editorial Critique",    "critique_editorial.md"),
        (51, "Full Story Rewrite",    "draft_3_full.md"),
        (6,  "Compliance Check",      "critique_compliance.md"),
        (61, "Compliance Fix",        "draft_final.md"),
        (7,  "Format Script",         "script.txt"),
    ]

    if args.dry_run:
        print("DRY RUN — steps that would execute:\n")
        for num, name, output in steps:
            if num < args.from_step:
                status = "SKIP (before --from-step)"
            elif _step_complete(project_dir, output):
                status = f"SKIP ({output} exists)"
            else:
                status = "RUN"
            print(f"  Step {num}: {name:<25} → {output:<25} [{status}]")
        if not args.no_pipeline:
            print(f"  Step 8: Pipeline Handoff          → extract + direct          [RUN]")
        return

    # Outputs dict for passing between steps
    outputs = {}

    for num, name, output_file in steps:
        if num < args.from_step:
            # Load existing output for dependency resolution
            if _step_complete(project_dir, output_file):
                outputs[num] = _load_output(project_dir, output_file)
                print(f"  Step {num} ({name}): loaded {output_file} (before --from-step)")
            else:
                print(f"  Step {num} ({name}): no output file — dependencies may fail",
                      file=sys.stderr)
            continue

        # Check if already complete (resumability)
        if _step_complete(project_dir, output_file):
            outputs[num] = _load_output(project_dir, output_file)
            print(f"  Step {num} ({name}): {output_file} exists, skipping")
            continue

        # Run the step
        print(f"  Step {num} ({name}): running...", flush=True)

        if num == 1:
            result = step_1_wikipedia_research(args.topic)
        elif num == 2:
            result = step_2_web_research(args.topic, outputs.get(1, ""))
        elif num == 3:
            result = step_3_write_story(
                args.topic, outputs.get(1, ""), outputs.get(2, "")
            )
        elif num == 4:
            result = step_4_hook_rewrite(outputs.get(3, ""))
        elif num == 5:
            result = step_5_editorial_critique(outputs.get(3, ""))
        elif num == 51:
            result = step_5b_full_rewrite(outputs.get(3, ""), outputs.get(4, ""), outputs.get(5, ""))
        elif num == 6:
            result = step_6_compliance_check(outputs.get(51, ""))
        elif num == 61:
            result = step_6b_compliance_fix(outputs.get(51, ""), outputs.get(6, ""))
        elif num == 7:
            result = step_7_format_script(outputs.get(61, ""))

        if not result or len(result.strip()) < 50:
            print(f"    ERROR: Step {num} returned empty/insufficient result. Stopping.",
                  file=sys.stderr, flush=True)
            sys.exit(1)
        _save_output(project_dir, output_file, result)
        outputs[num] = result

    # Step 8: pipeline handoff
    if not args.no_pipeline:
        print(f"\n  Step 8 (Pipeline Handoff): running...")
        step_8_pipeline_handoff(project_dir)
    else:
        print(f"\n  --no-pipeline: stopping after script.txt")
        print(f"  Script saved to: {project_dir / 'script.txt'}")


if __name__ == "__main__":
    main()
