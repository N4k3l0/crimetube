# Dev Project Instructions

## Active Project
- **The Dunbar Heist** — `dunbar_project/`
- Scriptwriter: `scriptwriter/` (topic → research → script writing)
- Pipeline engine: `pipeline/` (shared, universal — applies to ALL future scripts)
- AI Video Factory server: `ai_video_factory/` (port 8420, managed by launchd)

---

## Full Pipeline Overview
```
topic → [scriptwriter: research → drafts → script.txt] → [pipeline: clusters → shot maps → budget trim → content prompts → manifest_v2.csv] → SQLite DB → images → videos
```

---

## Scriptwriter (scriptwriter/create_project.py)

Automates pre-production: topic input → research → script writing → formatted script.txt.

```
python3 scriptwriter/create_project.py --topic "The Dunbar Armored robbery (1997)..." --name dunbar
python3 scriptwriter/create_project.py --topic "..." --name dunbar --no-pipeline
python3 scriptwriter/create_project.py --topic "..." --name dunbar --from-step 4
python3 scriptwriter/create_project.py --topic "..." --name dunbar --dry-run
```

### 8 Steps
1. **Wikipedia Research** — Python fetches Wikipedia article + citation URLs in parallel, Claude synthesizes → `research_wikipedia.md`. Falls back to web search if no Wikipedia article exists.
2. **Web Research** — Claude plans queries, Python fetches in parallel (hybrid), Claude synthesizes NEW details only → `research_web.md`
3. **Story Writing** — Claude writes 22-28 min narration (3300-4200 words) from both research files → `draft_1.md`
4. **Hook Rewrite** — Hook Framework v6 as system prompt → `draft_2_hook.md`
5. **Editorial Critique** — Retention Framework v6; diagnosis only (Quick Scan, Dump Detection, Voice Scan, Stance Scan) — no rewriting → `critique_editorial.md`
6. **Full Story Rewrite** — Same Retention Framework; receives draft_1 + hook + critique → `draft_3_full.md`
7. **Compliance Check** — Same Retention Framework; violations only, no fixes → `critique_compliance.md`
8. **Compliance Fix** — Receives rewrite + violations, fixes surgically → `draft_final.md`
9. **Format Script** — Add `[M:SS]` timestamp markers at 150 wpm → `script.txt`
10. **Pipeline Handoff** — Runs extract_project_data.py → automate.py --dry-run → direct.py

**Flags**: `--no-pipeline` (stop after script.txt), `--from-step N` (resume from step N), `--dry-run` (preview only)

**Resumable**: each step checks if output file exists (>100 bytes), skips if present.

### Frameworks (scriptwriter/frameworks/)
- `hook_framework.md` — True Crime Hook Framework v6 (Writing Posture, Page 0 rules, scene selection, somatic perspective, cognitive load rule, forward question protection)
- `retention_framework.md` — True Crime Retention Framework v6 (Writing Posture, 5-act architecture, 7 constraints, 5 spikes, Narrator Voice System, Narrator Stance, Execution Standards, Cognitive Load Rule)

### Technical Notes
- **Web fetching done in Python** (DuckDuckGo + BeautifulSoup + Wikipedia API) — not Claude tools. Faster, cheaper, reliable.
- **claude_agent_sdk quirk**: `ResultMessage.result` often empty. Fix: capture longest `AssistantMessage` text block as fallback. `disallowed_tools` prevents file write attempts.
- **Dependencies**: `ddgs`, `beautifulsoup4`, `wikipedia-api` (installed in ai_video_factory venv)

---

## Video Pipeline Overview
```
script.txt → clusters_plan.json → directors_notes.json → [Phase 1: all shot maps] → [budget trim] → [Phase 2: content prompts] → manifest_v2.csv → SQLite DB → images → videos
```
1. `python3 pipeline/extract_project_data.py --project dunbar_project/` — extract cast/locations/props/style_bible
2. `python3 pipeline/direct.py --project dunbar_project/` — Director's Pass (Pass 0): produces directors_notes.json
3. `python3 pipeline/automate.py --project dunbar_project/` — generate all shots (two-phase: shot maps → budget trim → content generation)
4. automate.py auto-syncs DB, cleans bad rows, and restarts image worker
5. Mark shots pending in DB if needed, start workers from dashboard

**automate.py flags**: `--cluster C01` (single), `--clusters C01,C02` (multiple), `--force` (regenerate), `--replan` (regenerate clusters_plan.json), `--dry-run` (preview plan only), `--no-start` (skip starting image worker), `--no-trim` (skip global budget trim)

**direct.py flags**: `--force` (regenerate all), `--clusters C01,C02` (partial regeneration — merges into existing file)

---

## Project Setup (extract_project_data.py)

Run before direct.py and automate.py for any new project:
```
python3 pipeline/extract_project_data.py --project dunbar_project/
```
- **Two-pass location extraction**: Pass 1 scans block-by-block; Pass 2 verification catches missed locations
- **Location descriptions = physical architecture only** — what you can touch (walls, floors, fixtures, furniture). No lighting, no mood, no atmosphere. Atmosphere field removed from schema.
- **Style bible generator**: auto-generates `style_bible.txt` with color grade, clean digital clarity (no grain), contrast, aspect ratio, and Style Lock Line
- `--update` — re-run extraction only (skips style bible if already exists)
- `--style-only` — regenerate style bible only
- All locations default to `recurring: true` so the cluster planner can see them
---

## Director's Pass (direct.py — Pass 0)

Runs once per project after extract_project_data.py, before automate.py. Single LLM call that reads the **whole script** and produces `directors_notes.json`.

```
python3 pipeline/direct.py --project dunbar_project/
python3 pipeline/direct.py --project dunbar_project/ --force
python3 pipeline/direct.py --project dunbar_project/ --clusters C01,C02
```

**What it produces per cluster:**
- `cluster_mood` — one-line emotional directive ("the trap being set — cold clinical precision before the marks arrive")
- `location_overrides` — per location_tag:
  - `visual_state`: what the room contains in THIS scene (same room can differ across acts)
  - `camera_philosophy`: how to shoot it in this cluster (surveillance POV vs. business meeting angles)
  - `ambient_population`: background figures that must be present (count_range, wardrobe, placement)
- `figure_coverage` — REQUIRED for clusters with 4+ named cast or group scenes. Defines how large groups are distributed across shots:
  - `total_group`: how many figures in the scene
  - `establish_shot`: one wide showing full group (first shot only)
  - `action_shots`: 1-3 figures per action shot (only those actively described in the beat)
  - `group_presence`: how to imply remaining figures (shadows, out-of-focus shapes, extra equipment)
  - Injected per-shot: first shot gets "show all N figures", subsequent shots get "show only active figures (1-3 max)"
- `key_shots` — 2-4 mandatory specific shots with description, role, and narrative_function
- `visual_callbacks` — explicit rhymes between clusters ("Act V empty conference room must match C01 wide exactly"). **Resolved at generation time**: `_resolve_callback_references()` parses C## IDs from callback text, finds the top 2 most relevant shots (by keyword overlap) from the referenced cluster's manifest rows, and injects their actual `content_prompt` into the generation brief. The LLM copies visual language directly instead of interpreting vague references. Degrades gracefully when referenced cluster not yet generated.

**Ambient population is mandatory.** Without it, conference rooms render with 2 figures and 12 empty chairs. Every location with human activity must define background figures. Set `ambient_population: null` only when a scene is deliberately empty (e.g. "the room after everyone left").

**If directors_notes.json is absent**, automate.py runs normally with reduced brief data — no cluster mood, no ambient population, no key shots. The pipeline degrades gracefully.

---

## Two-Phase Shot Generation (automate.py — universal)

### Phase 1 — Shot Maps (all clusters first)
Run for ALL target clusters before any content is generated.
- LLM reads narration sentence by sentence and commits to shot counts
- **No word-based formula, no per-cluster cap** — Pass 1 plans exactly as many shots as the content demands
- Every sentence gets at least 1 shot; lists get 1 shot per item; complex sentences get 2+
- If any sentence gets 0 shots, auto-rejects and retries
- Sanity warnings (diagnostic only, not enforced): < 3 shots → cluster may need merging; > 35 shots → cluster may need splitting
- Output: `all_shot_maps` dict — structured plan locked before generation begins

### Pre-trim — Director's Key Shot Protection
Runs after Phase 1, before budget check.
- For each cluster, matches `directors_notes.key_shots` descriptions against Pass 1 shot map entries (keyword overlap ≥ 2)
- **Found match** → entry tagged `protected: true` — cannot be cut by budget trim
- **No match** → key shot injected into shot map as `protected: true, source: "director"` — director's vision is guaranteed regardless of what Pass 1 planned
- Director key shots are **seeded into Phase 1** (not appended at end of Phase 2) so the LLM incorporates them naturally into the shot plan. Phase 2 never appends director shots as a separate "mandatory" block.

### Budget Trim
**Interactive budget** — user sets the shot count based on script length (default 350).
- Before trim: shows script duration, word count, planned shots, and prompts for budget number
- **Distribution check always runs** — even under budget. Flags:
  - **Gaps**: sentences with 0 shots (critical — should never happen)
  - **Dumps**: sentences with 4+ shots when only 1-2 planned (uneven allocation)
- If total > budget: one LLM call with the full shot map → returns diff with cuts
  - **safe** cuts (mechanical redundancy: consecutive same-scale, second establish_wide, etc.) → applied automatically
  - **review** cuts (judgment calls: ambient shots, list compression) → interactive Y/N prompt per cut (auto-skipped if no TTY)
- Protected shots (director's key shots) are hard-excluded from trim — never touched
- Use `--no-trim` to skip for incremental single-cluster runs
- **Run all remaining clusters in one command** so the budget trim sees the full picture — batching defeats the global budget check

### Phase 2 — Content Prompts
LLM generates actual content_prompts locked to the (possibly trimmed) shot map. Each shot must include `sentence_index` matching its planned sentence. **Distribution validation inside retry loop**: counts shots per sentence_index — if any sentence got 0 shots or excess dumps, rejects output and retries with specific correction ("sentence X got 0 shots, planned N"). Same pattern as structural validation — validate, flag, retry, escalate.

Each shot receives a `[BRIEF]` block injected inline with pre-assembled locked data:
- **Scale + role + focal_mm** — inferred from shot description keywords
- **Composition note** — per scale (wide = lower-third, reaction = 60-70% fill, etc.)
- **Visual state override** — how the room looks in THIS cluster (from directors_notes)
- **Camera philosophy** — how to shoot it (from directors_notes)
- **Location anchor** — exact first sentence of locations.json description, labelled "copy verbatim"
- **Location color lock** — material_palette + light_response from locations.json `color_lock` field, matched to cluster's lighting_mood
- **Per-shot light distribution** — uses ONLY colors from the location color lock; describes where light falls in this composition
- **Wardrobe lock** — exact wardrobe string per cast member from cast.json (trimmed to first variant only, not all costume changes)
- **Build + height** — from cast.json `silhouette_anchor` for named cast members
- **Ambient population** — background figure count by shot scale (wide=full, medium=2-3, close=0-1, object/aerial=none)
- **Figure coverage** — for clusters with 4+ cast, first shot shows full group, subsequent shots show only active figures (1-3 max)
- **Prior clusters** — list of all previously shot clusters injected so LLM avoids repeating established visual territory
- **Lint warnings** — common violations from previous clusters injected as warnings to prevent repeat mistakes
- **Few-shot examples** — two high-quality examples based on actual successful shots (multi-figure interaction + specific hand actions + rich environment + narrative colour grading) included in Phase 2 schema
- **Script-to-prompt demonstrations** — 5 demonstrations injected showing how abstract narration becomes concrete physical images:
  1. Abstract-to-concrete ("mind was working" → head turning while hands keep sewing)
  2. Realization as body positioning
  3. Absence as tension (empty warehouse)
  4. Evidence of passage (boot prints)
  5. Confrontation as geometry
- Closing principle: "The voiceover is abstract. The image is physical. ALWAYS translate the script's IDEAS into BODIES IN ROOMS DOING THINGS."

**System prompt optimization**: Rules placed at TOP of system prompt (before reference data). Reference data filtered per cluster: only relevant cast members + primary location + compact location list + compact enums. Full style bible NOT injected — only Style Lock Line. System prompt reduced from ~76K to ~31K chars (~60% reduction).

**Closing checklist** appended to the end of the Phase 2 user message (in `format_shot_map_for_generation()`) — 6-line self-verification the LLM reads last before generating: head formula on every figure, top + bottom wardrobe (or full-body), light distribution with shadow depth, banned facial-feature words, `smooth white 3D` prefix on hand anatomy, uppercase cast_tags. Counteracts attention drop across large multi-shot outputs where rules from the top of the 30K-char system prompt fade from active attention.

### Pass 3.4 — Auto-fix atomic violations
Runs BEFORE lint (not an LLM call — pure regex). Deterministically corrects word-level slips:
- `cast_tags` case: `sewer_crew` → `SEWER_CREW` (only when the uppercase tag exists in cast_db)
- Bare hand anatomy: `fingers`/`thumb`/`knuckle`/`fingertip`/`palm`/`wrist` gets `smooth white 3D` prefix when not already prefixed
- Banned facial-feature words: strips `face`, `facial`, `eyes`, `mouth`, `ears`, `lip`, `chin`, `jawline`, `brow`, `cheek`, `eyelid`, `nose` and cleans up whitespace + orphan punctuation. Architectural uses (`tunnel mouth`, `cave mouth`, `mouth of the drain`) are masked and preserved.

What's NOT auto-fixed (requires LLM judgment, goes to lint retry): shadow geography missing (scene-appropriate shadow language needed), missing wardrobe, empty cast_tags when figures present, generic "man"/"guard" without the full figure block, fixture overuse (Rule 23), light distribution grounding. Shadow-geography auto-append was deliberately skipped — a generic "deep charcoal beyond the lit area" doesn't relate to the specific light geography.

Measured impact on real C15 cache: 23 violations → 17 after auto-fix (6 atomic corrections, no LLM call). If all remaining violations after lint are zero, the lint retry LLM call is skipped entirely.

### Pass 3.5 — Programmatic Lint
Deterministic code checks after Pass 2, before the LLM audit. Catches machine-verifiable violations:
- `character_reaction` with focal_length ≠ 85
- `aerial_wide` with non-null focal_length
- `object_insert` used as shot_role — banned, must use character_medium or character_reaction with figure
- Facial feature words (eyes, nose, mouth, ears, chin) in content_prompt — renders literally even in negation
- Hand anatomy words (fingers, thumb, index finger, knuckle, fingertip, palm, wrist) without `3D` prefix
- Non-empty cast_tags but missing figure count prefix — for 1-4 figures: exact count (`EXACTLY N`, `EXACTLY TWO`, `ONE`, etc.); for 5+: descriptive busy scene language accepted
- Weak head formula (`smooth blank head`, `faceless head`) — must use inline format
- Speech/facial action verbs in content_prompt (speaks, talks, laughs, smiles, frowns, nods, whispers)
- Audio references in content_prompt ("silence falls", "phone rings")
- Fictional graphics (on-screen text overlays, infographics, animated charts)
- Invented light sources (Rule 16) — sunlight/daylight in windowless rooms; light sources must match physical architecture
- Weak grading lines (Rule 17) — single light source or missing spatial terms in colour grading line
- `burns` word → renders fire. Use `visible`/`displayed`/`shown` instead
- Glow/bloom/halo language near figures → emissive head effect
- `night_fire` lighting with no fire/flame content
- Word count outside 20–180 range
- Empty environment shot: `establish_wide`/`action_wide`/`reality_wide` with "No figures visible" and empty cast_tags → inert stock photography. Add at least one figure.
- Hand action in content_prompt (`smooth white 3D right/left hand`) but NO figures exist in prompt (neither cast_tags nor anonymous figures) → assign to a named cast member or add an anonymous figure with full wardrobe
- **Rule 11**: Interaction verb (handshake, gesturing toward, seated across from, etc.) with only ONE cast member in cast_tags → add second cast member or rewrite as solo action
- **Rule 11b**: Figure count mismatch — counts figures with wardrobe described vs EXACTLY N count prefix; flags undescribed figures
- **Rule 11c**: Universal wardrobe check — any prompt with figures must have top garments; wide/medium shots must also have bottom garments. Catches all phrasing ("Multiple", "All figures", "busy", "EXACTLY N")
- **Rule 15**: Missing light distribution line — every content_prompt must end with a light distribution sentence (accepts both `Color grading:` and `Light distribution:`)
- **Rule 16**: Invented light sources — flags sunlight/daylight/natural light in artificial-light-only locations (vaults, interior corridors, windowless rooms). Light sources must match the location color lock.
- **Rule 17**: Light distribution quality — flags lines missing spatial terms (where light falls, where shadow falls). Every line needs light geography.
- **Rule 17b**: Shadow geography — flags Light distribution lines missing shadow depth language. Every line must describe BOTH where light pools AND where shadow falls. Accepts `near-black`, `deep charcoal`, `soft mid-grey`, `dense black`, `warm umber shadow`, `cool blue shadow`, `half-shadow`, etc. Prevents flat lit-everywhere renders.
- **Rule 17c**: Named light source — flags Light distribution lines with fully disembodied "warm amber glow" and no named source. A source is any of: fixture (lamp, candle, chandelier, fluorescent), natural (daylight, overcast, window, skylight), or off-frame descriptor (backlight, rim-light from off-frame). The source does NOT have to be a visible fixture in the frame — it just has to be named so the light feels grounded. **Placement guidance in the content-prompt rules: visible fixtures should be off-frame, at edges, up high, or small/subtle — NEVER a center-composition pendant competing with the subject.** Initially the rule mandated "visible physical object in frame" which over-corrected and produced dominant center-frame lamps; now relaxed to allow ambient/natural/off-frame sources.
- **Rule 18**: Figures through glass/windshield — flags shots describing figures viewed through glass or windshield (renders reflections and distortion instead of clear figures)
- **Rule 19**: Aerial followed by exterior wide — flags exterior wide shots immediately after an aerial establishing shot (redundant coverage). After aerial, next shot must go inside.
- **Rule 22**: Population anchor mismatch — when cluster narration contains a group count ≥5 ("twenty men", "50 officers", "a dozen gangsters"), `_extract_population_anchor()` captures it pre-Phase-2 and injects a POPULATION ANCHOR directive into the cluster user message. Lint Rule 22 then flags any `establish_wide`/`action_wide`/`reality_wide` shot that states `EXACTLY N` with N < anchor − 3. Root fix for the shot-079 bug where sentence 2 ("The crew came from two worlds") got 4 figures because the count appeared in a later sentence. `character_reaction` and empty-location shots are exempt. Detection handles both digit ("20 men") and word ("twenty men") forms and common group nouns (men, agents, officers, gangsters, jurors, crew, crowd, etc.).
- **Rule 23**: Fixture overuse across cluster — when more than 2 shots in a cluster name a visible light fixture (bare bulb, pendant lamp, sconce, chandelier, headlamp, flashlight, candle, lamppost, etc.) in the Light distribution line, flags shots 3+ for surgical retry rewriting to ambient wash language. Competitor frames get color from wardrobe + props + material response, not from visible fixtures. Enforces the AMBIENT-FIRST SOURCE LANGUAGE rule: at most 1–2 narratively distinctive fixture shots per cluster; everything else uses "warm interior ambient wash", "cool overcast ambient", "dim bar ambient" etc.

On violation: appends LINT CORRECTIONS block with only the violating shots (surgical retry — clean shots are untouched). Uses corrected version only if total violation count doesn't increase. Trim re-applied after lint retry so retry can't exceed Phase 1's plan.

**Lint feedback loop**: common violations from previous clusters are injected as warnings into the next cluster's Phase 2 prompt, reducing repeat mistakes.

**Lint retry batching (`LINT_RETRY_BATCH=10`)**: violating shots are split into chunks of 10 and each chunk is a separate `call_with_retry` invocation wrapped in try/except. Replaces the prior "single user message with all violating shots" pattern that hit context-window limits on big clusters (C16's 36 violating shots crashed the SDK). On batch failure: that batch's originals are kept; other batches still run. Output: `Lint retry batch N/total: K shots`.

**Parallel batches (Phase 2 and lint retry)**: `run_batches_in_parallel(jobs, worker_fn, max_workers=PARALLEL_BATCH_WORKERS)` helper uses `ThreadPoolExecutor` (cap 3 workers) to run independent LLM batch calls concurrently. Each thread runs its own `anyio.run()` subprocess. Phase 2 batches preserve sentence order via input-indexing on completion; lint retry batches don't need order (disjoint indices). Per-batch exceptions are captured in `(idx, result, exc)` tuples and don't cancel siblings. C16-class cluster speedup: 6 batches × ~60s drops from ~6 min sequential to ~2 min parallel.

### Pass 3 — Prompt Audit (LLM)
LLM reviews every generated shot for: static still-life, redundant consecutive shots, figure facing wrong direction, dead prompts, missing engagement, metaphorical shots (explicit metaphor statements must be replaced with concrete visual action). Rewrites violations in place. Audit logs each fix with before/after for tracking. Goal: if 80% of audit catches can become lint rules, eliminate audit entirely (reduces to 2 LLM calls per cluster).

**Audit + merge/resolve resilience**: both the audit `call_claude` and the `_merge_and_resolve` (video enrichment) calls are wrapped in try/except. Transient SDK exit-code-1 exceptions during audit cause the cluster to ship lint-retried shots without audit polish (logs `Audit failed: ... — skipping audit`). Failures during merge/resolve save rows to manifest with empty `video_prompt` for later `--enrich-video` repair. Before this fix, a single audit-time SDK glitch would crash the entire cluster.

### Merge + Resolve + Video Enrichment
Runs AFTER audit (not before). Video enrichment via `--enrich-video` runs once per cluster at the end, after all fixes are final. Previous approach ran enrichment before audit, then re-ran after audit fixes — wasting an LLM call.

**Per-cluster LLM call count**: Phase 2 (1) → lint retry if needed (1) → audit (1) → video enrichment (1). Maximum 4 calls, minimum 3. Sequential flow — no parallel threads.

### Post-check
Compares actual shot count vs planned. Warns if shots were dropped.

---

## Shot Generation Rules (automate.py — universal)

### Shot Scale Decision Tree
| What the sentence is about | Scale | Lens | Role |
|---|---|---|---|
| Geography / location / crowd / environment | Wide | 24mm | establish_wide / action_wide |
| 2-3 figures acting together | Medium-wide | 35mm | character_medium |
| 1 figure doing an action | Medium | 50mm | character_medium |
| Figure feeling / reacting / emotional peak | Close | **85mm** | character_reaction |
| Object / document / hand / small detail | Close | **85mm** | character_reaction (figure interacting with object) |

**`character_reaction` ALWAYS uses 85mm — never 50mm.**
**focal_length_mm in JSON must match the scale described in content_prompt.**

### Content Prompt Rules
- Min 20 words, max 180 words
- Every figure: "white faceless 3D rendered figure with smooth blank head and no facial features" — inline head description, no separate "Head:" sentence
- Hands/fingers: "smooth white 3D right/left hand", "smooth white 3D fingers" — never bare "fingers"
- Complete wardrobe head-to-toe on EVERY figure (foreground + background): top + bottom + headwear + footwear
- **Figure counts**: 1-4 figures use exact count ("EXACTLY THREE white faceless 3D rendered figures"); 5+ figures use descriptive ("busy banking floor with multiple white faceless 3D rendered figures") — let model populate naturally
- Never use character names — describe by height/build/wardrobe only
- **Build + height from cast.json** `silhouette_anchor` injected into per-cluster brief for named cast members
- Empty scenes: state "No figures visible." explicitly
- `object_insert` is BANNED — no isolated object shots. Objects must always be shown with a figure interacting with them. Use character_medium or character_reaction instead.
- Close-ups (85mm): describe ONLY what camera sees at this focal length — brief trouser mention (model may render more body than expected), but no full body description. Do NOT describe shoes in close-ups.
- **No foreground blockers** — camera observes directly; over-shoulder framing only for two-person interactions or showing documents to another person
- **Show the evidence** — over-shoulder for documents being read, phone to ear for calls, screen visible for computer work
- **Engagement** — no static talking heads; every figure must be mid-action (writing, gesturing, leaning forward, examining documents)
- **Describe visible contents** — glasses, screens, papers, folders must describe what's inside/on them (e.g. "spreadsheet with columns of numbers" not just "a computer screen")
- **Grouped figure descriptions** — 3+ figures use grouped wardrobe ("four in dark suits, white dress shirts") and a single head formula after the count line, instead of repeating wardrobe and head formula individually for each figure
- **Word limit scaling** — +10 words per figure beyond 2 (not +20); keeps prompts under 180 even for crowd shots
- **Large-scale operations** — when script describes mass operations (dozens of agents, hundreds of transactions), show busy wide shots with many figures, not 2 figures at a table
- **No speech/facial action verbs** — speaks, talks, laughs, smiles, frowns, nods, whispers are banned in content_prompt. Use posture and gesture: leaning forward, arms crossed, hand on table, turning away.
- **No audio references** — "the room falls silent", "phone ringing" — describe only what the camera sees
- **No fictional graphics** — never describe on-screen text overlays, infographics, or animated charts that don't exist as physical props
- **Screen content = static** — monitors, TVs, computer screens show a frozen frame (spreadsheet, news broadcast still). No scrolling, no animating.
- **Institutional branding** — subtle logos and realistic workplace details (name plates, branded folders) — not clean generic rooms
- **Period accuracy** — technology and props must match the era described in the script (CRT monitors for 1990s, rotary phones for 1960s)
- **Cross-prompt continuity** — shots must follow the script sentence by sentence in sequence; never repeat the same action from a different angle. Props introduced in one shot persist in subsequent shots at the same location
- **Location identity** — every shot must include at least one identifying prop or architectural detail from the location's description in locations.json
- **Prop density (mandatory)** — every surface visible in frame must carry 2–3 specific small props that tell the story of the space. Empty surfaces read as sets, not locations. Desks: folders, coffee cup with ring, pen on notepad, lamp. Tables: glasses with liquid, plates with garnish, candle in holder, cutlery at angles. Counters: tools mid-use, papers weighed down, shavings, mug. Props must match period accuracy and be objects a camera could film — not graphics.
- **Motivated light sources (mandatory)** — every light described in the Light distribution line must reference a PHYSICAL OBJECT in the frame that produces it (lamp, candle, chandelier, bulb, fluorescent panel, window, string lights, monitor, headlight). Disembodied "warm amber glow" with no named source is banned. The audience must be able to point at what is producing the light.
- **Shadow geography (mandatory)** — every Light distribution line must describe BOTH where light pools AND where shadow falls, using depth language: `near-black`, `deep charcoal`, `soft mid-grey`, `dense black`, `warm umber shadow`, `cool blue shadow`, `half-shadow`. Light without described shadow produces flat images. Shadow depth creates the contrast that makes lit areas feel bright.
- **Packed framing for wides (mandatory, competitor-style)** — `establish_wide` and `action_wide` must fill the frame vertically with the subject at 40–60% of frame height. This is achieved via NEAR-FOREGROUND PLACEMENT + wide lens, NOT by putting the camera physically close. Compose the scene with real depth: subject in the near-foreground band (front third of spatial depth); mid-ground extending behind; far background going into atmospheric depth. The 24mm lens makes the near subject proportionally dominant even when camera is 3–8m away. Camera at figure height (eye-level or below), not elevated. **CROPPING ENCOURAGED** — feet cut at bottom, heads cropped at top, elbows/hips cut at sides to keep figures large. Minimal headroom; push subject into upper third; no empty sky/ceiling dominating top of frame. Background figures stay visible and sized, never tiny specks. EXCEPTIONS: `aerial_wide` (stays elevated, small figures correct), deliberate God's-eye overheads, AND director's `camera_philosophy` that explicitly specifies distant/observational framing.
- **Self-contained prompts** — each content_prompt must be fully understandable on its own. Never reference "the previous shot" or "as seen earlier."
- **Show don't tell** — camera position carries narrative meaning. Low angle = power, high angle = vulnerability, eye level = neutrality. Composition is storytelling.
- **Colour grading line** — every content_prompt ends with a colour grading sentence following the three cinematic lighting rules (two-source minimum, light geography, color separation)
- **Structured content_prompt format** — ordered sections: framing/camera → environment → figures → props → screen content → colour grading
- **Narrative camera direction** — camera motion names WHAT it follows and WHERE (both Phase 2 and video enrichment). Not "camera pans left" but "camera follows the figure past the row of filing cabinets."
- **Time markers** — explicit clock times from script placed on physical objects (wall clocks, desk clocks, screens). Never as overlay text.
- **Evidence of passage** — aftermath shots showing evidence of departure: boot prints, open doors, displaced furniture, still-warm coffee cups. Physical traces of action, not empty rooms.
- **Empty/absence shots** — figure-free shots carry dramatic weight when script describes waiting, isolation, or aftermath. Deliberate emptiness, not lazy composition.
- **Aerial + exterior prohibition** — if cluster opens with aerial, next shot goes INSIDE immediately. No redundant exterior wide after aerial.
- **No self-censoring** — mannequins are not real people. Visualize exactly what the script describes. No euphemisms, no pulling back from difficult content.
- **Screen content from script** — exact numbers/values from the script displayed on screens and documents. Not generic placeholder text.
- **Wardrobe must include specific colors** — never "shirt and jeans", always "red polo shirt, dark blue jeans". Every garment needs a color.
- **Wardrobe SIGNATURE COLOR RULE** — every named character gets 1–2 SATURATED color accents as a visual signature (burgundy tie, oxblood jacket, rust-orange neckerchief, crimson sash, garnet necklace). Neutral base + saturated pop formula. Never all-neutral wardrobe. Competitor frames derive most of their color richness from saturated wardrobe accents on foreground figures — Crimetube cast.json entries must follow this or renders come out muted despite correct lighting. Enforced in `extract_project_data.py`'s CAST_SYSTEM_PROMPT for new projects; existing projects need cast.json audit + manual upgrade to apply.
- **Location color_lock TWO-SOURCE RULE** — every interior that is not narratively cold (prison, morgue, autopsy, sewer, windowless institutional) must define a light_response that names a PRIMARY AMBIENT source AND a WARM PRACTICAL accent source (brass lamp, candle, sconce, reading lamp, fireplace, chandelier, pendant). Single-source locks produce flat renders. Narratively-cold scenes keep single-source; that's correct.
- **Color_lock keys must match state_enums lighting_mood values EXACTLY** — `locations.json` color_lock `light_response` keys are looked up by cluster `lighting_mood`. If keys don't match, color lock doesn't fire and shot generation runs without color guidance. `extract_project_data.py` now loads `state_enums.json` and passes the lighting_mood values into the color_lock generator prompt so keys align by construction. For existing projects with mismatched keys, audit `locations.json` and rename keys to match `state_enums.lighting_mood.values`.
- **Named people in lists = distinct visual items** — when script lists named individuals, each gets their own introduction shot with distinct wardrobe and positioning.

### Head Description (anti-false-positive)
- NEVER list facial features by name (eyes, nose, mouth, ears, chin) — image models latch onto the nouns and render them
- NEVER use short variants ("smooth blank head", "faceless head")
- **Inline format**: "white faceless 3D rendered figure with smooth blank head and no facial features" — integrated into figure description, NOT a separate "Head:" sentence
- **EVERY figure gets its own head formula** — not just the first one. If 3 figures, write it 3 times. Skipping background figures causes them to render with facial features.

### Environment Consistency
- Copy EXACT architectural terms from locations.json — no paraphrasing, no synonym-swapping
- Scene state persistence: if the scene is ransacked/destroyed/littered, EVERY shot shows that state
- **No grain** — clean digital clarity. Style bible enforces this.

### Three-Layer Color System
Color consistency is enforced by separating three concerns — each layer has exactly one job:

1. **Style Lock Line** (Layer 1) — rendering quality. Universal across all shots. Controls saturation, clarity, texture. No lighting direction, no contrast instruction. "Saturated vivid color — never muted, never desaturated, never washed out."
2. **Location Color Lock** (Layer 2) — color identity per location. Stored in `locations.json` as `color_lock` field. Two parts:
   - `material_palette` — absolute material colors (mahogany reads dark warm brown, concrete reads cold gray). Never changes.
   - `light_response` — how materials look under specific lighting conditions, keyed by lighting mood (fluorescent, daylight, sodium_night, etc.). Cluster's `lighting_mood` selects which response block is injected.
   - Constant across all shots in that location. The LLM cannot invent new colors.
3. **Per-shot Light Distribution** (Layer 3) — where the locked colors fall in this specific frame. Varies per shot, uses ONLY the colors and sources named in the location color lock. "Overhead fluorescent pooling on the desk surface, figure in half-shadow from waist up."

**The image is the color authority. The video inherits it.** Video prompts say "maintain the source image color grade." Every color decision happens before the video model runs.

### Light Distribution Rules
1. **LIGHT GEOGRAPHY** — describe WHERE light falls and WHERE shadow falls in this specific frame composition.
2. **TWO-SOURCE WHEN AVAILABLE** — if the color lock names two sources, describe how they interact. If only one source exists, describe its distribution.
3. **NO INVENTED COLORS** — use only colors from the location color lock. Lint catches violations.

### Cross-Cluster Repetition Prevention
- Every cluster's generation prompt receives a "VISUAL TERRITORY ALREADY COVERED" block listing all prior clusters (ID, type, name, location)
- LLM is instructed NOT to re-use the same OPENING WIDE ESTABLISH of a location already shot in a prior cluster — not to ban the location entirely
- A room that appeared in C01 can appear again — vary the angle, scale, or moment; do NOT invent exterior scenes to avoid it
- Stay in the location the script describes — script fidelity overrides visual variety

### No Disembodied Hands
- **NARRATOR_HANDS is removed from the pipeline.** Never use floating disembodied hands in any shot.
- Every hand action must belong to a full figure — a named cast member or an anonymous figure with complete wardrobe.
- If the script says "money flowed through twelve banks," show a busy scene with multiple figures conducting business — not a hand pushing cash.
- The visual does not have to be literal. Show the ENERGY of the operation, not a single hand on a single object.

### Scene-Scattered Objects
- When script describes objects lying in a scene (scattered, strewn, dumped), use floor-level camera shots showing objects in situ — camera moves across them
- Objects that are part of scene dressing are filmed by the camera, not picked up by hands

### Mannequin Preamble Injection
- Injected when cast_tags non-empty OR content_prompt contains affirmative figure language
- "no figures" / "no guard" does NOT trigger injection (negation-aware check)

### Anamorphic Lens
- Stripped from aerial shots — drones use spherical lenses, anamorphic causes barrel distortion

### Aerial Trigger Rule
- Aerial shots triggered by `AERIAL_TRIGGERS` list (project-specific) OR beats opening with "Month Day/Year" (e.g. "June 12th", "January 1960") OR "The [word] of [month] [date]" pattern (e.g. "The evening of September 12th") OR bare year + location pattern (`^\d{4}\.\s+[A-Z]`, e.g. "1996. Santa Fe Springs")
- To add project-specific aerial triggers, add strings to `AERIAL_TRIGGERS` in automate.py
- Leave `AERIAL_TRIGGERS` empty for projects with no aerial establishing shots
- **Max 1 aerial_wide per cluster** — extra aerial_wide shots are hard-dropped after Phase 2

### Project-Specific State Fields
- Each project defines its own secondary state fields in `state_enums.json`
- Dunbar uses `heist_state` + `discipline_state`
- `get_project_state_fields(enums)` detects which fields to use automatically
- New projects: add your state field names to `state_enums.json` — pipeline picks them up automatically

### Lighting Moods
- Valid values come from `state_enums.json` → `lighting_mood.values` — not hardcoded
- The shot generation prompt injects the actual values + notes from the project's enums file
- Lighting mood defines AVAILABLE SOURCES for the cluster — the per-shot colour grading line describes how those sources interact in each specific frame
- New projects: define `lighting_mood.values` and `lighting_mood.notes` in `state_enums.json`

---

## Video Prompt Rules (prompt_resolver.py — universal)

- **Template video path DEPRECATED** — `resolve_video_prompt()` returns empty string; all video prompts go through LLM enrichment via `--enrich-video`
- **motion_vocab.py DELETED** — 806 lines of project-specific templates removed; no template fallback exists
- **Video = image in motion** — the video must look like the generated image started moving. Veo has the source image — it can see everything (wardrobe, environment, lighting, composition).
- **0s block REMOVED** — text redescription of the source image caused wardrobe loss. Veo reconciles text with image — if text says "figure in dark suit" when the image shows a three-piece suit with pocket square, Veo strips the difference during animation. The source image IS the 0s anchor. Video prompts contain motion only.
- **Frozen/captured moments**: content_prompt says "frozen", "suspended", "pinned", "locked" → figure does NOT move in video. Environment moves only.
- **No timestamp blocks** — video prompts are natural language paragraphs, not "1-3s / 4-6s / 7-8s" blocks. Veo is a language-to-motion model, not a keyframe tool. Word order implies sequence: "The figure's arm extends toward the document, then holds. Camera drifts left throughout." Use "then", "as", "throughout", "gradually", "meanwhile" to chain motions.
- **Motion density** — every video prompt must describe 3-4 distinct motions in 3-5 sentences. Every figure must have motion. Camera must have movement. Background elements (smoke, light, fabric) should have subtle continuous motion. A single sentence is never enough.
- **Motion scales with lens**: wide=mass motion, medium=1-2 figures, close=individual, macro=object-level
- **Mannequin vocabulary simplified**: use short references throughout: "the figure", "the seated figure", "the taller figure". Hand references: "right hand", "left hand". No full mannequin prefix needed — Veo sees the figures in the source image.
- **Color grade**: maintain source image color grade exactly — no temperature shift, no saturation drift
- **Fluid motion language**: use "slowly", "smoothly", "throughout" — NEVER micro-increment language ("another half-inch", "a quarter-inch further") which causes Veo stuttering
- **VIDEO_QUALITY_SUFFIX**: kept — cheap passive defense against grain/colour drift
- **VIDEO_MOTION_SUFFIX**: trimmed to negative constraints only — "No finger articulation. No facial movement. No speech animation. All figures remain fully clothed. No figures appearing or disappearing."
- **Motion principle** — derive motion from script action only, never invent choreography. Match intensity to cluster mood: routine=functional motion, tense=controlled stillness, action=full body. Stillness is valid — do not invent motion to fill silence.
- **Posture-as-narrative vocabulary**: leaned forward = urgency, leaned back = confidence, weight shifted = discomfort, arms crossed = defensiveness
- **Speech/facial action verbs banned**: speaks, talks, laughs, smiles, frowns, nods, whispers — use posture and gesture instead.
- **Continuous motion**: NEVER pause/stop/freeze. Action completes → next natural movement starts immediately. "settles", "decelerates", "comes to rest" BANNED.
- **All figures move**: In multi-figure shots, EVERY figure must have described motion. Background figures shift weight, turn heads, continue their own actions. A frozen figure while others animate looks broken.
- **Secondary figure motion must be concrete**: "Weight transfers slightly" → Veo renders frozen. Every figure needs a physical action with a visible result.
- **Dialogue shots — speaker vs listener**: only the SPEAKER gestures with hands (hands are the act of talking). The LISTENER gets head movement + subtle body micro-motion (weight shift, breath, slight turn) but NO active hand gestures unless they're also speaking. Prevents both bugs: listener co-gesturing as if co-talking, AND listener being motionless.
- **Narrative frozen ≠ rendering frozen**: words like "frozen", "suspended", "pinned", "locked", "body arrested", "stopped mid-stride" in the content_prompt describe the MEANING of the pose (shocked, processing, mid-reaction) — NOT the absence of animation. LIVING figures in a narratively-frozen state STILL HAVE micro-motion (breath, weight shift, a few-degrees head tilt, slight finger adjustment on a prop). The pose is held; the life is not suspended. The ONLY figures that get true zero motion are DEAD/UNCONSCIOUS figures explicitly called out as such. Expanded banned phrases for living figures: "absolutely motionless", "completely still", "no movement", "statue still", "perfectly motionless", "does not move", "locked in place" — in addition to the earlier bans ("hold position", "hold throughout", "static position", "remain still", "stay in place").
- **Crowd motion** (5+ figures): use group instruction ("the remaining figures continue different activities") instead of choreographing each individually
- **Gentle paper verbs**: slides/lifts instead of pulls/drags — aggressive verbs cause paper to fly or tear
- **Density rule**: 2-3 overlapping motions per timestamp block to prevent Veo drift into stillness
- **Never animate figures into existence** — all figures present at 0s must remain; no new figures materialize
- **No appearing/disappearing** — figures and objects present at 0s must stay visible for all 8s; nothing new materializes mid-clip
- **Stagger rule** — never start two figures doing the same action in the same timestamp block; offset with different verbs or timing
- **Narrative camera direction** — camera motion names WHAT it follows and WHERE. Not "camera pans left" but "camera follows the figure past the row of filing cabinets."
- **Token savings**: ~195 words per shot from stability lock + simplified mannequin refs + trimmed suffixes. ~68K words saved across full project.

---

## Universal Pipeline Rules

`pipeline/` is project-agnostic and shared across all future scripts. **Never hardcode script-specific content in pipeline files** — no character names, no specific script lines, no project locations, no scenario-specific examples. All examples in prompts must be generic documentary descriptions. Project-specific configuration belongs in the project directory (`cast.json`, `locations.json`, `state_enums.json`, `style_bible.txt`, `clusters_plan.json`, `directors_notes.json`).

---

## Location Assignment Rules (automate.py)

- **PRIMARY LOCATION** is where the active scene takes place. Use it for shots where characters are physically doing something.
- **Expository narration** (background on a person, their history, their organisation) is NOT a scene. It does not belong in the cluster's primary location just because that's where the scene is set. Choose the location from locations.json that best fits the content, or use a neutral abstract environment.
- **NEVER invent a location** not in locations.json. If a space is unlisted, use the closest matching location type and populate it with figures doing the activity.
- Hypothetical or future events ("would later", "the trial that would follow") = evidence artifacts only, never an imagined scene.

## Cast Co-Presence Guidance (automate.py)

When a cluster has 2+ named cast members, the generation prompt includes a co-presence reminder:
- **If the script shows them together** → at least one shot must show all cluster cast members sharing the frame.
- **If the script keeps them apart** → solo shots are correct. Do NOT invent a joint scene the script doesn't describe.
- This is guidance, not a lint rule — co-presence cannot be machine-verified without reading the narration.

## Cluster Anchor (image_worker.py)

Figures in the same cluster use a shared reference image so proportions, suit shade, and rendering style stay consistent across all shots.

**How it works:**
- The first completed ground-level shot with non-empty `cast_tags` **and fewer than 4 figures** is set as `cluster_anchor_image` for every shot in that cluster — `establish_wide` shots are eligible (interior establishing wides are often the best anchors)
- Wide ensemble shots (4+ figures) are the only exclusion — they make poor anchors for medium shots due to figure scale mismatch
- Aerial shots and shots with empty `cast_tags` are excluded from anchor-setting
- **Coverage order reordering**: `assemble_rows()` in automate.py swaps `coverage_order` so the first anchor-eligible shot (non-aerial, has figures, <4 figures) gets order 1. This ensures the anchor generates first, so all subsequent shots — including wide ensemble shots — can use it as reference for environment consistency.
- Shots with `coverage_order > 1` are only claimable once the anchor exists — enforced with `NOT EXISTS` subquery in claim query
- When generating, the worker resolves references in priority order:
  1. **Character anchor available** → use character anchor only; cluster anchor is suppressed. The cluster anchor may show different characters — passing it alongside a character anchor confuses the model (e.g. a GATELY image passed as reference for a MENDOZA-only shot).
  2. **No character anchor** → fall back to cluster anchor for style/room consistency.
  3. **Empty cast_tags** (environment/object shots) → cluster anchor used for style consistency.
- **Cluster anchor location gate**: the cluster anchor is suppressed when the current shot's `location_tag` differs from the anchor shot's `location_tag`. Prevents the cluster's primary-location environment (bar, vault, courthouse) from bleeding into hook-style reference shots ("before the photography", "back when he was a paratrooper") that the script pins to a different location. Symmetric to the character-anchor location gate. The content prompt's new-location description is sufficient without a reference image.
- Character anchors (per cast_tag) are set on the first completed image for that character across the project
- `_set_anchors()` helper handles both cluster and character anchor logic — shared between all providers
- If shot 1 fails, shots 2+ stay pending until it's retried and completes
- Idle wait: workers wait 300s before exiting when no claimable shots found (allows time for anchor to complete)

**DB column:** `cluster_anchor_image TEXT DEFAULT ''` — runtime-protected (never overwritten by CSV import)

---

## Common Pitfalls
- `night_fire` → renders actual flames. Use `night_ambient` for dark scenes without fire.
- `character_reaction` with 50mm → wrong. Must be 85mm. Lint will catch and retry.
- `burns` word in prompt → renders fire. Use `visible`/`displayed`/`shown`. Lint will catch.
- Glow/bloom/halo near figures → emissive head effect on smooth white head. Lint will catch.
- "fingers" without "smooth white 3D" → realistic hand rendering. Lint will catch.
- Hand anatomy words (thumb, index finger, knuckle, etc.) without `3D` prefix → lint will catch.
- Weak head formula ("smooth blank head") → use full phrase. Lint will catch.
- Naming facial features (eyes, nose, mouth, ears, chin) — renders them even in negation. Lint will catch.
- Cast tags non-empty but no figure count prefix → lint will catch. Accepts "EXACTLY TWO" (spelled-out) as well as "EXACTLY 2".
- CSV blank trailing row → auto-cleaned by automate.py after every import.
- Word limit 180 — prompts over this fail validation.
- Script must have `[M:SS]` markers before every paragraph — parser won't find blocks without them.
- NARRATOR_HANDS is removed from the pipeline — never use disembodied hands. Every hand action belongs to a full figure.
- `MAX_PROMPT_CHARS = 2000` — image prompt hard limit (enforced in image_worker.py for all providers).
- **GenAIPro V2 API** — migrated from V1 (SSE streaming) to V2 (async JSON polling). Creation endpoints return 202 with `task_id`, poll `GET /v2/veo/tasks/{id}` for completion. `_read_sse` removed, replaced with `poll_task()`. Poll interval 20s (rate limit: 30 req/min across all workers).
- GenAIPro V2 429 rate limit — parse wait time from response body ("Try again in 45s") and sleep accordingly.
- GenAIPro V2 404 task not found — `poll_task()` handles gracefully, retries shot.
- GenAIPro V2 quota — `/v2/veo/credits` returns array of packages; only non-expired packages counted for available quota.
- genaipro.vn "Create video error" = server-side 500, their backend failing — not our issue.
- genaipro.vn subscription date embedded in JWT — if renewal doesn't update the date, contact their support.
- Bare year in script ("1996. City, State.") now triggers aerial via `^\d{4}\.\s+[A-Z]` regex. Add to `AERIAL_TRIGGERS` if aerial is needed for other patterns.
- Lighting moods must match `state_enums.json` — never use values from old projects.
- `directors_notes.json` absent → pipeline runs normally but without cluster mood, ambient population, or key shots. Run `direct.py` before `automate.py`.
- Ambient population not defined for a location → rooms render nearly empty. Define it in directors_notes per location.
- Location description first sentence is generic → shot brief anchor is weak. Make sure every locations.json description opens with the distinguishing architectural terms.
- Running clusters in batches defeats the global budget trim — always run all remaining clusters in one command so the trim sees the full picture.
- Budget trim pauses for interactive review of judgment cuts — don't walk away from terminal during Phase 1.
- Expository narration set in the cluster's primary location → scene location isn't the right location for background/character history shots. Pipeline now injects a location rule that allows expository shots to use any fitting location.
- Script says "twenty-two surveillance teams" but prompt shows 2 people → exact numbers from script must be reflected in shot scale. Rule added to both Phase 1 and Phase 2: large counts require wide shots, never silently drop to 2.
- Background narration shows character in current scene location before they've arrived → rule added to Phase 1, Phase 2, and per-cluster prompt: background narration shows the character in the world being described (their criminal environment, their professional world), not the cluster's primary scene location. They only appear in the scene location when the script physically places them there. If the described location isn't in LOCATION REFERENCE, use the closest approximation of the same type of space; last resort is any neutral interior — but the character stays present. Never swap to a disembodied hand shot as a substitute for a missing location.
- Director key shots buried at end of Phase 2 → they're now seeded into Phase 1 so the LLM incorporates them naturally.
- Interaction verb (handshake, facing each other) with solo cast_tag → lint Rule 11 will catch and require a second cast member or solo rewrite.
- Wide ensemble shot (4+ figures) used as cluster anchor → `_set_anchors()` now excludes these; only shots with 1–3 figures qualify as anchors.
- Figure positioned "at the center of the cash grid" → model renders figure standing ON the money. Use "beside", "between rows of", "along the edge of".
- Items described as "visible beneath the table" → model renders them ON the table. Only describe what's on top of or beside the surface.
- Head formula only on first figure → background figures render with facial features. Every figure needs its own "Head:" formula.
- Close-up with no trouser mention → model renders figure without pants. Include brief trouser description even in 85mm.
- Video prompt says "pauses", "comes to rest", "settles", "decelerates", or "near-stillness" → figure freezes. These words BANNED from all timestamp blocks. Motion must flow continuously through full 8s.
- Multi-figure video with only primary figure described → background figures freeze as statues. Describe motion for ALL figures.
- Conversation cluster with too many document shots → show people communicating. Max 2 document inserts per conversation cluster.
- Lint retry regenerates entire array → clean shots get new violations. Fixed: surgical retry only regenerates violating shots.
- Switched `PROJECT_DIR` in config.py but dashboard shows 0 shots → server caches config at startup. Must restart launchd (`unload/load`) + clear DB + reimport after changing projects.
- `state_enums.json` must include all pipeline enum fields: `shot_type`, `shot_role`, `shot_priority`, `cluster_type`, `lens_type`, `focal_length_mm`, `camera_move`, `motion_intensity`, `camera_relationship`, `video_mode`, `beat_type`, `lighting_mood`, `character_state`, plus project-specific state fields. Missing enums → validation crash on every shot.
- `extract_project_data.py` auto-adds NARRATOR_HANDS to cast.json → must be removed manually after extraction (no disembodied hands rule).
- `_set_anchors()` checked `cluster_anchor_image = image_file` but `image_file` was still empty when called inside `generate_one_image()` → `'' = ''` matched, anchor never set, remaining cluster shots stuck as pending. Fixed: added `AND image_file != ''` guard.
- `prompt_resolver.py` validation: `image_status`, `video_status`, and `priority` are universal pipeline values hardcoded in the validator — do NOT add them to project `state_enums.json`.
- Budget trim review cuts auto-skipped when no TTY → pipeline now auto-approves review cuts when `sys.stdin.isatty()` is False.
- Post-trim shot maps not saved to cache → incremental `--no-trim` runs loaded pre-trim counts. Fixed: post-trim shot maps saved back to cache file; `shot_maps_trimmed.json` saves per-cluster post-trim counts for verification.
- Style Lock Line header format must match what `get_style_lock_line()` searches for — config.py now tries multiple header formats (`## 11. Style Lock Line`, `## Style Lock Line`, etc.). Current Style Lock Line is a rendering principle ("High contrast ratio between practical light sources and ambient darkness. Light pools on subjects and falls off sharply. Never flat, never even, never fully lit."), not a palette description.
- Manifest columns `guidebook_state` / `camp_state` are generic column names — `get_project_state_fields()` maps project-specific state fields into them. The column names stay fixed; the values come from the project's enums.
- `motion_vocab.py` deleted — all video prompts go through LLM enrichment (`--enrich-video`). No template fallback exists.
- `resolve_image_prompt()` simplified — now just: content_prompt + style_lock. Wardrobe lock removed (was injecting wrong wardrobe variants like casual clothes on heist shots, adding 600-900 chars of bloat causing truncation on multi-cast shots). Content prompt already has correct wardrobe — lock was redundant and harmful.
- **Style Lock Line split** — figure language ("All figures are mannequins...") removed from Style Lock Line. Figure instruction appended separately ONLY for shots WITH figures. Figure-free shots get no mention of figures/mannequins/wardrobe.
- **Resolver inlined into automate.py** — no more subprocess call to `prompt_resolver.py`, no file re-reading. Uses data already in memory. `prompt_resolver.py` still exists for standalone use.
- **~245 lines of dead code deleted from prompt_resolver.py**: `_build_figure_identity`, `_build_cast_image_supplement`, `_LIGHTING_LABELS`, `_build_colour_grading_line`, `resolve_location_block`, `_build_reference_supplement`, `resolve_video_prompt`, `_resolve_video_prompt_DEPRECATED`, `_beat_context`, `_is_hands_closeup`.
- Video 0s block used full content_prompt (~150 words) → token waste. Veo already has the source image. Fixed: 0s block is now a STABILITY LOCK (~30 words): framing anchor + figure count + colour grading line.
- Image prompt token waste: aperture values (f/2, f/4), "anamorphic" keyword, camera move descriptions, aspect ratio text stripped from content_prompt instructions. Focal length numbers kept (proxy keywords for training distribution).
- Figure count "EXACTLY TWELVE" for crowd scenes → model chokes trying to place 12 figures. Fixed: 1-4 figures use exact count; 5+ use descriptive busy scene language.
- Speech verbs (speaks, talks, laughs) in content_prompt → implies facial features on faceless mannequins. Lint now catches these.
- Separate "Head:" sentence format → cluttered prompts. Replaced with inline head description: "white faceless 3D rendered figure with smooth blank head and no facial features".
- `_set_anchors()` only checked `cast_tags` for figure presence → clusters with all anonymous figures (empty cast_tags but figures in content_prompt) never got anchors. Fixed: also checks content_prompt for "faceless 3D rendered figure".
- `establish_wide` excluded from anchor candidacy — wide shots with distant figures make poor reference anchors for medium/close shots.
- Stage directions (`[QUIET BEAT]`, `[BEAT]`, `[ANCHOR PULSE]`, `[SPIKE]`) absorbed into preceding cluster — cluster planner Rule 4 treats them as part of the current cluster, not as split points.
- Grouped figure descriptions for 3+ figures — single head formula after count line, wardrobe by group ("four in dark suits"). Do not repeat head formula individually for each figure.
- Character anchor suppressed when shot location differs from anchor's source location — prevents environment bleed (e.g. office background appearing in courtroom shots).
- Claim query `NOT EXISTS` checks `pending`/`generating` status only — prevents deadlock when early shots in a cluster have empty cast_tags (previously blocked all subsequent shots).
- `establish_wide` re-allowed as cluster anchor candidate — exclusion removed entirely; interior establishing wides are the best anchors. Only 4+ figure shots are excluded.
- Video enrichment ran before audit → audit fixes invalidated video prompts, requiring re-enrichment (double LLM call). Fixed: video enrichment now runs AFTER audit, once per cluster.
- Parallel audit+resolve threads caused race conditions → removed. Sequential flow: audit first, then resolve+enrich once.
- Hand action lint rule false positives → flagged shots with empty cast_tags but anonymous figures present. Fixed: only flags when NO figures exist in prompt at all.
- Empty image_status in CSV import → defaulted to empty string, shots invisible to workers. Fixed: `import_csv` defaults empty image_status to `pending`, empty video_status to `blocked`.
- `coverage_order` now reordered so the first anchor-eligible shot (non-aerial, has figures, <4 figures) generates first — ensures cluster anchor exists before other shots need it. Previously, a 6-figure wide could generate first without any reference, then the actual anchor generated second.
- `os.sync()` called before dashboard sync to prevent stale CSV reads on fast filesystem.
- Sunlight described in a vault/windowless room → model renders windows or skylights that don't exist. Lint Rule 16 catches invented light sources.
- Single flat light wash in grading line ("warm overhead light") → flat lifeless image. Lint Rule 17 enforces two-source minimum and light geography.
- Empty surfaces in frame (desk with nothing on it, table with no props) → image reads as a set, not a location. Prop density rule mandates 2–3 specific small props on every visible surface. Competitor reference images derive their "lived-in" quality from prop density, not saturation.
- Disembodied light in grading line ("warm amber light pooling on the document") with no named source → flat image. Lint Rule 17c requires a named source (fixture, natural light, or off-frame) but the source should be SUBTLE in the frame — off-frame, at edges, up high, or small. Center-composition pendant lamps dominate and steal attention from the subject. Competitor frames often have NO visible light fixture yet still feel rich because wardrobe + prop saturation carry the color, not the light source. The light source is the smallest color lever, not the biggest.
- Flat-lit images with no depth → shadow geography missing from Light distribution line. Lint Rule 17b mandates shadow depth language (near-black, deep charcoal, half-shadow, etc.). Light without described shadow = grey wash, not cinematic.
- `establish_wide` rendering as architectural photography (pulled back, elevated, symmetric, tiny figures in vast space) → feels like security camera footage, not inside the scene. Shot scale directive now mandates PACKED FRAMING on `establish_wide`/`action_wide`: subject fills 40–60% of frame height via near-foreground placement in a deep scene + wide lens (not by moving camera closer). Cropping encouraged (feet cut, heads cropped, elbows cut at edges). Minimal headroom, subject pushed into upper third, background figures stay sized. Aerial_wide and deliberate God's-eye overheads exempt. EVOLUTION: initial rule said "30–40% frame height, within 2–3m of lens" which undershot competitor reference (actual: 40–60% height, 3–8m camera distance with wide lens creating proportional dominance).
- locations.json descriptions contained lighting/mood language → competed with colour grading line, creating contradictions. Fixed: locations.json now physical architecture only.
- Aerial followed by exterior wide → redundant coverage. After aerial, next shot goes inside immediately.
- Cluster opens with aerial but next shot is another exterior → wasted shot. Max 1 `aerial_wide` per cluster; extras hard-dropped.
- Corrupted row in manifest from malformed LLM output → crash during sort. Fixed: `assemble_rows` validates every row (scene_cluster_id must start with "C", shot_label must be numeric). Corrupted fields fixed in place (overwritten with known-correct values) instead of rejecting — no tokens wasted, no regeneration needed.
- Implied location change in continuous narration (institution shift) → cluster planner Rule 6 splits on institutional/entity shifts.
- Plist log paths pointed to project-specific folders → required update on every project switch. Fixed: moved to `ai_video_factory/logs/` (project-agnostic).
- **Worker ordering** — image and video worker claim queries now ORDER BY `scene_cluster_id` first. Workers process C01 completely before C02, then C03, etc. Within a cluster: anchor shot first (coverage_order=1), then sequential.
- **File path corruption** — `video_source_image` column had old `_C{cluster}_` format. All file path columns (`image_file`, `video_file`, `video_source_image`, `cluster_anchor_image`) cleaned. Root cause: corrupted shot_labels during assembly produced wrong filenames.
- **Cluster anchor lost on import** — `manifest_sync.py` now preserves existing cluster_anchor_image when importing a row with empty value. Prevents ID renumbering from wiping worker-set anchors.
- **Orphaned task recovery** — completed genaipro tasks that were never downloaded (due to rate limiting) can be matched to shots by prompt text and recovered.
- **Figures through glass/windshield** — Lint Rule 18 flags content prompts describing figures visible through glass/windows. Image model renders facial features through transparent surfaces.
- **"face"/"facial" in head formula** — Lint Rule 4 now catches these words. Even "no facial features" triggers the model to render them. The head formula uses "smooth solid blank white head" without naming any features.
- **Empty cast_tags with figures in prompt** — Lint Rule 6b flags this. If a figure matches a cast member, tag it. Empty cast_tags causes anchor logic to skip the shot.
- **Phase 2 "DO NOT include color grade text"** — this rule was causing LLM to drop Light distribution lines. Fixed: now says "DO include Light distribution: line as last sentence."
- **"Color grading:" vs "Light distribution:"** — all few-shot examples standardized to "Light distribution:" to avoid confusion.
- **Lint retry all-or-nothing** — fixed. Now per-shot: improved corrections kept, worse ones keep original. No more "violations increased — keeping original" discarding all fixes.
- **Dead/unconscious figures moving in video** — added exception to DYNAMIC ACTION RULE. Dead figures are motionless. Video prompt describes camera moving around them, not figures moving.
- **No self-censoring** — mannequins are not real people. Blood, wounds, violence described exactly as script states.
- **Trim file overwritten by single-cluster --force** — fixed. Now merges into existing trim file.
- **Proportions phrase removed** — "life-size with anatomically correct human proportions" tested as having no effect. Environment objects (doors, desks) provide scale reference. Removed from resolver and rendering template.
- **Style bible drift between projects** — `rendering_template.txt` appended to every style bible. `state_enums.json` base fields from template. LLM only generates project-specific content.
- **Quota tracking** — `/api/quota/breakdown` endpoint with per-project filtering. `generation_jobs` table has `project` column. Dashboard shows credits used, successful, wasted, waste rate.
- **Figure block templates** — brief pre-assembles complete figure blocks with `[ACTION]` placeholder. LLM fills in action only. Prevents "a server", "a guard" human descriptions. Lint Rule 6b2 catches any human word without full mannequin formula. Rule 6b3 catches "mannequin figure" shorthand.
- **--force regenerates Phase 2 only** — shot maps (Phase 1) always loaded from cache. No more wasting tokens on re-planning shots that were already planned and trimmed.
- **Phase 2 crash recovery** — shots cached to `.phase2_cache_{cid}.json` before lint/audit. On restart, loads from cache instead of regenerating.
- **Distribution fill shots** — missing sentences get targeted fill (1-2 shots) instead of full batch regeneration. Saves tokens.
- **Beat text figure check** — lint catches when beat text mentions people ("guard", "prisoner") but content prompt has no figures.
- **Default enums from template** — `_create_default_enums()` in `create_project.py` loads from `pipeline/templates/state_enums.json`. No more hardcoded copies drifting.
- **Hook scene selection** — step 4 now explicitly runs scene selection process before writing hook. Was skipping to rewrite.
- **Image model** — explicitly set to `nano_banana_2` in api_client.py (was using default before).
- **Word budget raised 180 → 220** — CONTENT_PROMPT_RULES expanded (prop density, motivated sources, shadow geography) legitimately need more words. Schema spec, validate_shots truncation cutoff, validate_shots word count check, and lint word count check all raised in lockstep. Per-figure bonus +10 per figure beyond 2 unchanged.
- **`_truncate_prompt` preserves Light distribution line** — if a prompt exceeds budget and ends with a "Light distribution:" or "Color grading:" sentence, the truncate function trims the body and keeps the LD line intact. Load-bearing for Rule 15/17/17b/17c and the three-layer color system. Prior behavior chopped the LD line at the word cap.
- **MAX_PROMPT_CHARS by provider** — 2000 for ai33pro (documented API cap), 3500 for genaipro (no documented cap; tested to accept 15K+ chars). Previously 2000 applied universally, causing needless truncation on genaipro.
- **Nano Banana anchor directive** — image_worker.py prepends labeled role directives when reference images are attached to genaipro: "ENVIRONMENT ANCHOR — the first attached reference image is the exact environment reference… match its architectural details, surface materials, spatial layout, lighting style, and visual rendering exactly. Maintain identity of the space." and an equivalent CHARACTER ANCHOR block for the second image. Follows Google's documented Nano Banana best practice ("Tell the model what to copy from which image" + "maintain identity"). Without this, the text prompt's environment description competes with (and overrides) the reference image.
- **Per-step model tiering** — `MODELS` dict at top of `automate.py` maps each step to its Claude model. Opus 4.7 for `cluster_plan` (plan_clusters, _fix_cluster_plan) and `budget_trim` — load-bearing, low-volume, quality-critical. Sonnet 4.6 for `phase1`, `phase2`, `lint_retry`, `audit`, `gap_fix` — high-volume rule-following. Haiku 4.5 for `compile.py` scene config (simple extraction). `extract_project_data.py` and `direct.py` hardcode Opus (one-shot creative blueprint). `prompt_resolver.py` and `enrich_video_prompts.py` hardcode Sonnet (per-cluster video enrichment).
- **Budget trim sole-shot floor** — programmatic guard in apply loop refuses any cut that would leave a sentence with 0 shots. LLM prompt still says "NEVER CUT the sole shot" but no longer relied on. Skipped-cut counter surfaced in log output.
- **Budget prompt shows floor, ceiling, duration range** — sentence floor (one per sentence, hard minimum), Phase 1 planned total (content-demanded ceiling), duration range (3–5s per shot for true-crime pace), recommended default. TTY input validated against sentence floor; values below floor are rejected with retry loop. --budget flag still honored but warns if below floor.
- **Phase 1 Multi-Element Sentence Rule** — sentences containing 3+ of (time span, headcount ≥5, physical process verb, geographic scope) must split into one shot per category. 2 categories = judgment call. 1 category = default 1 shot. Fixes "Two months, twenty men, eight meters of hand-dug tunnel beneath Nice" getting 1 shot instead of 4.
- **Phase 1 Crowd-Count Rule** — any sentence stating a count of 10+ people/vehicles/discrete objects gets its own dedicated wide shot showing the actual count. Cannot share a frame with other content. Applied mechanically — ≥10 triggers the split.
- **Foreground anchor for wides (competitor style)** — `establish_wide` and `action_wide` directives in `_infer_shot_scale()` default to: camera at figure height (eye-level or below) INSIDE the scene, dominant foreground element (figure/prop/architectural cue) within 2–3m filling 30–40% of frame, environment revealed as depth behind. Derived from competitor reference images. Exceptions: `aerial_wide`, deliberate God's-eye overheads, AND director's `camera_philosophy` that *explicitly* specifies distant/observational/surveillance/locked-off/corner-of-ceiling/architectural-vantage framing. Vague mood words ("cold", "clinical", "detached") do NOT override the default.
- **Director's camera_philosophy is an OVERRIDE, not a default** — `direct.py` system prompt now tells the director that `camera_philosophy` overrides the pipeline's default foreground-anchor framing. Must be used deliberately — only when the cluster genuinely needs distance. Mood words don't count. If the cluster should follow the default, describe intimate/handheld/inside-the-scene framing that blends with it, not "surveillance POV" for the aesthetic.
- **Video enrichment "all figures move"** — `prompt_resolver.py` lines 530/584 updated. Previously said "secondary figures get POSTURE descriptions — static positions held while the primary figure acts," which produced frozen background figures Veo rendered as statues. Now: secondary figures get one small continuous MICRO-MOTION each (weight shift, head turn, small hand adjustment). Banned phrases: "hold position", "hold throughout", "static position", "remain still", "stay in place". Primary figure drives dominant ACTION; secondaries stay alive with micro-motion.
- **Visual callback resolution** — `_resolve_callback_references()` in automate.py parses C## IDs from callback text, finds top 2 most relevant shots (keyword overlap) from the referenced cluster's manifest rows, and injects their actual `content_prompt` into the generation brief. LLM copies visual language directly instead of interpreting vague references ("match C01 wide"). Degrades gracefully when referenced cluster not yet generated.
- **Coverage order reordering for anchor priority** — `assemble_rows()` swaps `coverage_order` so the first anchor-eligible shot (non-aerial, has figures, <4 figures) gets order 1. Ensures cluster anchor exists before other shots need it as reference. Previously a 6-figure wide could generate first with no reference, then the actual anchor generated second.
- **Scriptwriter mode selection (4-mode)** — `create_project.py` Step 3 inline system prompt now declares `MODE: Immersive / Guide / Reverence / Documentary` alongside `CENTER OF GRAVITY` at the top of `draft_1.md`. Tie-breaking for cross-mode material is explicit in both inline prompt and `retention_framework.md` — reach for Immersive LAST, not first. Default is Immersive only if the tie includes it; otherwise center-of-gravity's dominant verb decides (Exposing → Documentary, Executing → Guide, Enduring → Reverence).

---

## Server (launchd)

- Plist: `/Users/nakel/Library/LaunchAgents/com.crimetube.avf.plist`
- Uses inline `sh -c` command — kills any process on port 8420 before binding. No external script file (macOS blocks launchd from reading scripts in ~/Documents).
- `KeepAlive: true` — server restarts automatically if it crashes
- Restart no longer wastes video credits: on startup, only resets shots whose generation job started longer ago than the timeout (240s image / 360s video). Jobs submitted recently stay `generating` and are not resubmitted.
- To reload after plist changes: `launchctl unload ~/Library/LaunchAgents/com.crimetube.avf.plist && launchctl load ~/Library/LaunchAgents/com.crimetube.avf.plist`

---

## New Project Checklist

### Phase 0 — Story Discovery (automated, periodic)
```
python3 scriptwriter/discover.py --search                     # web search for new stories
python3 scriptwriter/discover.py --source fbi-files           # process show catalog
python3 scriptwriter/discover.py --source all                 # process all catalogs
python3 scriptwriter/discover.py --list --status queued        # see what's ready
python3 scriptwriter/discover.py --next                        # start highest-scored story
```
**Two input paths:**
1. `--search` — web search across 6 source categories: DOJ/court filings, local news, Reddit underrated threads, foreign cases, true crime books, recently resolved historical cases. Rotates queries weekly via `search_log` table.
2. `--source` — pre-validated show catalogs (`scriptwriter/catalogs/*.json`): FBI Files, American Greed, Masterminds, Prison Escapes, Crypto Scams, Cyber Crime, Casino Scams, Fugitives, Dirty Money, Drug Lords, Heist Netflix.

**Three-axis grading:** Each story graded by LLM on:
- **Premise strength** (1-10): "Can I describe this in one sentence that stops scrolling?"
- **Visual potential** (1-10): Physical action, distinct locations, confrontations — or conversations and screens?
- **Competitor coverage**: scrapes YouTube pages for view count, upload date, duration; filters <15min videos; 11 direct competitors in `competitors.json`

**Queue decision:** Grade 8+ AND visual 6+ AND low saturation → auto-queued. Grade 1-3 or visual 1-3 → auto-rejected. Everything else → discovered (manual review).

**Composite score** for `--next` ordering: `grade × visual × timing_multiplier × (1 - saturation_penalty)`
- `resolved_historical` within 12mo gets timing boost (+20%)
- Recent high-coverage videos get saturation penalty (-50%)

**Timing strategy (70/30):**
- 70% historical deep dives (rich research, catalog builders)
- 30% recent cases (search traffic drivers)
- Resolved historical = sweet spot (deep material + search traffic)

**Dedup:** Three layers — slug match → keyword pre-filter → LLM fuzzy match. Duplicates from different sources merge (URLs accumulated, not discarded).

**Web search**: Serper.dev (`google.serper.dev/search`, API key in `web_utils.py`). DuckDuckGo fallback.

**Storage:** SQLite at `scriptwriter/stories.db`. View with `--list` or any SQLite viewer.

**Other commands:**
- `--add --name <slug> --title "..." --topic "..."` — manual entry
- `--queue <name>` / `--reject <name>` — change status
- `--grade <name>` — re-grade with fresh web research
- `--list --category fraud` — filter by category
- `--next --no-pipeline` — stop after script.txt

### Phase A — Script (automated)
```
python3 scriptwriter/create_project.py --topic "..." --name myproject --no-pipeline
```
1. Wikipedia research → `research_wikipedia.md`
2. Web research (Serper.dev) → `research_web.md`
3. Story writing (center of gravity first) → `draft_1.md`
4. Hook rewrite (Hook Framework v6) → `draft_2_hook.md`
5. Editorial critique (Retention Framework v6) → `critique_editorial.md`
6. Full story rewrite → `draft_3_full.md`
7. Compliance check → `critique_compliance.md`
8. Compliance fix → `draft_final.md`
9. Format with `[M:SS]` markers → `script.txt`
10. Pipeline handoff (optional) → runs Phase B automatically

### Phase B — Extraction (automated)
```
python3 pipeline/extract_project_data.py --project myproject_project/
```
Produces: `cast.json` (NARRATOR_HANDS auto-removed), `locations.json` (with `color_lock` auto-generated), `props.json`, `style_bible.txt`, `state_enums.json` (auto-generated if missing)

### Phase C — Review (MANUAL — pipeline pauses here)
- [ ] **script.txt** — does the story hit the center of gravity? Is it told well?
- [ ] **cast.json** — wardrobe accuracy for the period
- [ ] **locations.json** — PHYSICAL ARCHITECTURE ONLY (no lighting, no mood)
- [ ] **locations.json color_lock** — material palettes and light responses
- [ ] **state_enums.json** — project-specific state fields and lighting_mood values
- [ ] **style_bible.txt** — Style Lock Line matches desired rendering quality

### Phase D — Planning (automated)
```
python3 pipeline/automate.py --project myproject_project/ --dry-run
python3 pipeline/direct.py --project myproject_project/
```
1. `automate.py --dry-run` → creates `clusters_plan.json`
2. **Gate 1: Cluster coverage validation** — every `[M:SS]` block in exactly one cluster. LLM retry → programmatic fix (assign orphans to nearest cluster) → hard stop only if both fail
3. `direct.py` → reads clusters, creates `directors_notes.json` (mood, ambient population, key shots, figure coverage per cluster)

### Phase E — Server Setup (MANUAL — one-time per project switch)
- [ ] Update `PROJECT_DIR` in `ai_video_factory/app/core/config.py`
- [ ] Clear DB: `DELETE FROM shots`
- [ ] Restart server: `launchctl unload/load` the plist
- [ ] Verify: `curl http://127.0.0.1:8420/api/stats`

### Phase F — Shot Generation (automated)
```
python3 pipeline/automate.py --project myproject_project/
```

**F1. Phase 1 — Shot Maps (all clusters)**
- LLM reads script sentence by sentence, commits to shot counts per sentence
- Every sentence gets at least 1 shot
- **Gate 2: Shot map coverage** — every `[M:SS]` block must have shots. LLM retry → programmatic fix (inject 1-shot entry per missing block) → never silently drops blocks
- Director's key shots seeded into shot map as protected entries
- Output: `shot_maps_cache.json`

**F2. Budget Trim**
- Shows script duration + planned shots, **prompts user for budget** (default 350)
- **Distribution check always runs** (even under budget) — flags gaps (0 shots) and dumps (4+ on one sentence)
- If total > budget: one LLM call produces cuts (safe = auto-applied, review = Y/N prompt)
- Protected shots (director's key shots) never touched
- Output: `shot_maps_trimmed.json`

**F3. Phase 2 — Content Prompts (per cluster)**
- LLM generates content_prompt for each shot, locked to the trimmed shot map
- **Gate 3: Distribution validation** — every sentence must have its planned shots. Auto-retry with specific correction if gaps or dumps found
- Per-shot brief injected: scale, location anchor, color lock, wardrobe, ambient population, figure coverage

**F4. Pass 3.5 — Lint (per cluster)**
- Programmatic checks: focal lengths, wardrobe completeness, figure counts, light distribution, speech verbs, aerial+exterior, etc.
- Violations → surgical retry (only violating shots regenerated)

**F5. Pass 3 — Audit (per cluster)**
- LLM reviews all shots for quality: static compositions, redundant shots, missing engagement
- Fixes applied in place

**F6. Video Enrichment (per cluster)**
- LLM writes motion-only video prompts
- Quality/motion suffixes appended

**F7. Manifest Sync**
- Saves manifest_v2.csv → syncs to dashboard DB → workers auto-started

**Three validation gates ensure every word of the script has visual coverage:**
```
Gate 1 (cluster planning): every [M:SS] block → exactly one cluster
Gate 2 (shot maps):        every block in cluster → at least one shot
Gate 3 (content prompts):  every planned shot → content prompt with correct sentence_index
```
All three are programmatic code checks with auto-retry. No script block can pass through without coverage.

### Phase G — Image & Video Generation (automated, monitored)
- Image workers claim shots by cluster order (C01 first, then C02, etc.)
- Anchor shot generates first per cluster; subsequent shots wait for anchor
- Reference images passed for visual consistency (cluster + character anchors)
- Video workers claim shots after image completes
- Monitor via `http://127.0.0.1:8420`

### Phase H — Post-Production (automated)
```
python3 pipeline/compile.py --project myproject_project/ --base-video /path/to/edited_video.mp4
```
**H1. Voiceover** — ai33pro TTS generates narration per beat → `audio/beat_*.mp3` + `narration_full.mp3` + `timing.json`
**H2. Music** — LLM plans mood-matched tracks → ai33pro Minimax generates → `audio/music/track_*.mp3`
**H3. SFX** — LLM plans ambient + spot SFX → ai33pro ElevenLabs generates → `audio/sfx/`
**H4. Scene Config** — LLM extracts key facts (max 20) → `compilation/scene_config.json`
**H5. Audio Mix (ffmpeg)** — mixes all audio onto base video (`-c:v copy`, no re-encode) → `final/{project}_final.mp4`
Output: final/{project}_final.mp4

**Key details:**
- Rendering uses ffmpeg `amix` filter (not Remotion — too slow for 17+ min videos)
- `amix normalize=0` keeps base video audio at full volume; music/SFX at their configured volumes
- Video stream copied (`-c:v copy`) — no re-encoding, no quality loss
- `_find_ffmpeg()` resolves ffmpeg at `~/bin/ffmpeg` or system PATH
- Music via Minimax (ai33pro `/v1m/task/music-generation`) — ElevenLabs music API not available through ai33pro
- Compile.py checks timing.json for missing beats and regenerates only those
- Text overlays not yet rendered — Remotion (`postproduction/`) available for overlay-only pass later
- `--voiceover-only`, `--config-only`, `--no-music`, `--no-sfx`, `--no-overlays`, `--preview` flags available

### Phase I — Thumbnail (semi-automated)
```
python3 scriptwriter/create_thumbnail.py --project myproject_project/
```
- LLM reads script → thumbnail brief → image model generates base image
- Text labels added manually in Canva
