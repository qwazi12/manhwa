# Pipeline Handbook — the default (Gemini) system vs the Claude lab

Every decision point, threshold and prompt rule in both pipelines, read out of
the code rather than remembered. Written to answer one question: where is the
Claude lab under-specified compared to the system that has been tuned for
months, and what is worth porting across.

Source files: `scraper.py`, `panel-split/split_panels.py`,
`panel-split/vision_segment.py`, `panel-describe/describe.py`, `narrate.py`,
`beat_segmenter.py`, `matcher.py`, `shot_planner.py`,
`hyperframes/segments.py`, `review_ui/claude_lab.py`,
`review_ui/claude_pipeline.py`; for running it (Part E): `review_ui/autopilot.py`,
`review_ui/project_archive.py`, `review_ui/usage.py`, `gemini_tts.py`.

> **Updated 2026-10-03.** Describe and narrate moved to **Gemini 3.8 Flash**
> (`PIPELINE_MODEL`); autopilot chapters run on Google's **Flex** tier; spend is
> now metered from real token counts at published prices; the voice default is
> Gemini 3.8 Flash TTS. New **Part E** covers Chapter Autopilot, the review
> inbox, stop/resume, archiving, and cost.

---

## 0. The shared spine

Both pipelines are the same seven stages. What differs is who decides and how
tightly they are constrained.

```
download → cut into panels → read each panel → write script
         → segment into beats → voice → match/place → crop → build segments
```

Two stages are genuinely shared, byte for byte:

- **Download** (`scraper.py`). `find_page_urls` parses the chapter HTML;
  `MIN_PLAUSIBLE_PAGES = 5`; `_sequence_warning` detects gaps in the image
  numbering and sets `LAST_WARNING`, which the UI surfaces — added because a
  chapter that scraped 3 of 11 pages looked completely successful.
- **Voice** (`gemini_tts.py`). Default **Gemini 3.8 Flash TTS**, voice
  *Charon*, style "dramatic, engaging manhwa recap narrator"; metered per call
  ($0.50 / 1M text in, $9.00 / 1M audio out at 25 audio tokens per second; both
  double on 2027-01-01). Chirp 3 HD (`server._synth_rest`, REST + API key) is
  still one pick away in the voice picker, and a chapter keeps the voice it was
  first voiced with. Results cached by `hash(voice + text)` in
  `projects/_ttscache`, so an unchanged sentence re-synthesises for free. Timeline rhythm is scene-aware:
  **0.6s** pause at a scene boundary, **0.25s** within a scene, **0.35s** flat
  when there is no provenance.

---

# PART A — the default (Gemini) system

## A1. Cut into panels — `splitlab.split_into` (since 2026-09-23)

> **This section was rewritten on 2026-09-24.** It previously described
> `panel-split/split_panels.py` as the production splitter. That changed:
> background registration is now the default ingest path, and the four-pass
> detector below is the FALLBACK. Restore the old behaviour with
> `SPLIT_ENGINE=legacy`.

### The rule

**A panel is what lies between two breaks. A break is a band of rows that is
background across the full width.** Nothing else fires a cut — which is why
speech bubbles need no special handling: a bubble never spans edge to edge, so
a row crossing one always contains non-background pixels and can never qualify.

### Registering the background — per page, never global

The gutter colour is the **mode of the row-mean distribution**. In a chapter
the gutter is the single most-repeated full-width row type, so the modal row
IS the gutter — on dark pages, light pages, and bleed pages where art touches
the edges (which is why this samples row means rather than the page border).

Tolerance comes from the spread of that modal cluster itself, floored at 14
grey levels. Not a constant, and not the spread of the whole page.

The old `_estimate_background_color` voted near-white against near-black and
returned 255 or 0. Measured on Fated Villain ch.353 it returned 0 for all ten
pages while the true modal row was 64.7, 38.8 and 105.6 on three of them — and
on the worst, **0 of 800 rows** then qualified as gutter, so the page could not
be split geometrically at all.

### Strip format

A WEBTOON CDN tile is **not a page** — it is an arbitrary ~1280px slice of one
continuous scroll, and it can land mid-panel. Tiles are concatenated, the
scroll is registered **once**, and panels are stitched back across tile seams.
Per-tile registration produced **376 sliver fragments** with backgrounds
varying 16.9–254; one-scroll registration gives **93 panels, median AR 2.34**.

Format is decided by **tile-height uniformity**, not by site name: a CDN
slicing one scroll emits equal-height tiles (137 of 138 identical), while real
pages vary (504 … 16000 on one chapter). An aspect-ratio test read exactly
backwards here — Asura serves very tall pages, WEBTOON modest tiles.

### Flat bands — off by default

A gutter is a flat row *whatever its colour*, so a white band on a black page
is a real break the single-background test cannot see. This is **off globally**
and enabled per title (`FLAT_STD_BY_TITLE`), because it is verifiably right on
Fated Villain (4 gutters, each checked, including a 157-row band at mean 87.6)
and over-fires on Murim by +19%.

A recurrence rule was tested as a way to keep both — "gutters repeat, one-off
art fills do not" — and **rejected by measurement**: it deleted 2 of the 4
verified gutters, because a real gutter can be unique on its page when it
divides panels of differing ground colour.

### Evidence for the swap

Cut-by-cut arbitration on the pinned Murim ch.43 fixture. Of **161** cuts the
two splitters disagree on:

| | count |
|---|---|
| interior features the legacy splitter was shredding | **143** |
| real gutters this splitter misses | **18** |

Better on net, **not strictly better** — the 18 are a recorded cost.
Confirmed in production on ch.44: 21 pages → **154 panels**, matching the
preview measurement exactly.

### The fallback — the four-pass detector

`panel-split/split_panels.py` still ships and runs whenever the new path
raises, so a chapter that has already paid to scrape never dies at the split
stage. Coverage-gated, four passes, no pass trusted alone:

1. **YOLO** (`conf=0.3`), each box through `_apply_bleed_guard` (expands up to
   30px to avoid clipping art), ≥ `MIN_PANEL_SIZE = 80` px on both axes.
2. **Geometric gutter split** over content bands YOLO left uncovered.
3. **Anchors force-include what both missed** — speech bubbles
   (`BUBBLE_MIN_AREA = 4000` px², `BUBBLE_MAX_AREA_FRAC = 0.25`) and figures.
   An anchor is safe if ≥ `ANCHOR_COVERED_FRAC = 0.6` of it lies inside a kept
   box.
4. **Fail-open**: remaining content bands ship as density crops.

## A2. Read each panel — `describe.py`

One `VISION_PROMPT`, JSON only, exactly two keys.

**OCR rules:** all readable text in bubbles, captions and sound effects, joined
with `' / '`. *"Transcribe EXACTLY as written — names, curses, sound effects all
matter for matching."* Empty string if none. Punctuation-only bubbles such as
`!!!` or `ACK!!` are kept as-is. The prompt states outright: **"OCR text is the
highest-priority match signal."**

**Description rules — the tightly-specified part:**

- **MAX 50 words**, stated twice.
- **MUST** open with the concrete action-verb phrase, *not* the subject, with a
  worked contrast example showing the right and wrong form.
- Four worked examples of good action phrases.
- **Banned openers:** "a scene showing", "a panel depicting", "the image
  features".
- Then: who is in frame (name if visible), setting, shot type.
- "Describe only what is visibly in THIS panel. Do not invent plot."

**Plumbing:** two API paths (Interactions API for `AQ.` keys, legacy
`generateContent` otherwise); Tesseract OCR-only fallback when no key;
`--merge` mode re-describes only panels whose dimensions changed; usage-gated;
a cap breach halts the whole run rather than being swallowed per panel.

**Model and tier (since 2026-10-03):** `PIPELINE_MODEL`, default
`gemini-3.8-flash` (was 3.5 Flash; rollback = set the env var). Runs as a
subprocess, so an autopilot chapter's tier arrives as `RECAP_SERVICE_TIER=flex`
and is sent as `"service_tier": "flex"`, with a 900 s timeout because Flex can
queue. A 429/503 on Flex is retried once on Standard: Google has no server-side
fallback. Token counts come from `usage.parse_gemini_usage` (see E5).

## A3. Write the script — `narrate.py`

The most constrained stage in the system, and a **two-pass** one.

Model: `narrate.DEFAULT_MODEL` = `PIPELINE_MODEL` (default `gemini-3.8-flash`),
the same setting as describe. Same Flex behaviour for autopilot chapters,
requested through `usage.set_tier()` on the ingest thread (narrate runs
in-process, single-threaded).

### Pass 1 — draft, per scene

**Computed word budget** — the structural density control:

```
word_budget(n_panels, n_dialogue) = max(40, min(220, 12*n_panels + 7*n_dialogue))
```

Delivered as: *"STRICT LENGTH BUDGET: write AT MOST N words for this ENTIRE
scene — count them. Compress ruthlessly."* Dialogue-heavy pages **earn** more
narration, because a flat panel-only budget once compressed an 8-bubble page
into one sentence.

**STYLE CONTRACT — nine mandatory numbered rules:**

1. Third-person, past tense, story-first — one flowing narrative.
2. Every sentence carries an EVENT, REACTION, REALIZATION, INTENTION or
   CONSEQUENCE. A sentence that only describes how something looks is cut.
2b. **Dialogue fidelity** — every meaningful exchange gets its own
   reported-speech sentence. Collapsing a conversation into one summary line is
   a contract violation. Only trivial fillers may fold.
3. All visible dialogue converted to reported narration — **never quotation
   marks**.
4. **No panel/framing/camera/art language, ever** — never "the panel shows",
   "close-up", "speed lines", "we see", and never the word "camera".
4b. Each scene continues where the previous left off; never re-tell.
5. Appearance, clothing and setting only when plot-relevant — one economical
   touch, not an inventory.
6. **Enrichment policy** — infer motive, emotion and subtext when clearly
   implied; never invent names, numbers, backstory or events without support.
7. **"DENSITY IS EDITORIAL, NOT MECHANICAL."** A run of panels showing one
   continuous action gets ONE sentence. A filler panel earns ZERO. Only a true
   story peak earns 2–3. Never average sentences per panel.

Plus a **VOICE ANCHOR** of three worked cadence examples, a **STYLE_ANCHOR**
reference prose sample, and a **global beatsheet** — a running chapter summary
so each scene knows where in the story it is.

### Pass 2 — critique and revise (`critique_units` → `revise_unit`)

One reviewer call over the **whole** draft, returning a JSON issue list typed as
`hallucination | misorder | missed_beat | style_violation | redundancy`:

- **hallucination** — names, numbers, events or motives with no support in the
  panel facts
- **misorder** — events narrated in a different order than the panels
- **missed_beat** — a clearly major event the draft skips
- **style_violation** — quoted dialogue, present tense, or any mention of
  camera/panel/image/frame
- **redundancy** — re-telling what an earlier unit already narrated

Each flagged unit is then regenerated with the editor's notes appended to the
original prompt, preserving provenance by construction.

**Output:** `script.txt` plus `script.json` = `[{scene_id, panel_ids, text}]`.

## A4. Segment into beats — `beat_segmenter.py`

One beat = one full sentence, so TTS voices a complete thought and the matcher
aligns a whole semantic unit.

- `MIN_BEAT_WORDS = 4` — shorter sentences merge into the previous beat.
- `MAX_BEAT_WORDS = 45` — longer ones clause-split on `;`, ` — `, or
  `, and/but/so`.
- Abbreviations protected: mr, mrs, ms, dr, st, vs, etc, e.g, i.e.
- `segment_beats_scenes` re-indexes globally and stamps every beat with its
  `scene_id` and `panel_ids` — this is the **provenance** the matcher is
  constrained by.

## A5. Match beats to panels — `matcher.py`

**Global dynamic programming, forward-only.** Not greedy: a greedy matcher makes
each choice locally and can never revisit it, so errors compound and the video
drifts out of sync — one panel once swallowed 10+ beats / 46s.

**State:** `dp[j][r]` = best total score with the current beat on panel `j`,
having been there `r+1` consecutive beats.

**Transitions:**
- hold → same panel, cost `−HOLD_PENALTY = 0.06`
- over-hold → beyond `MAX_HOLD = 5`, cost `−OVER_HOLD_PENALTY = 0.5` per beat
  (steep but **finite**, so the finale can keep holding the last real panel
  rather than advancing onto a blank title card)
- advance → any later panel, free

**Scoring:** Gemini embeddings (`gemini-embedding-2`, task
`SEMANTIC_SIMILARITY`; $0.20 / 1M tokens; the response carries no token count,
so each batch is metered with the free `count_tokens` call; Flex does not apply
to embeddings), disk-cached, `EMBED_BATCH = 32`, `EMBED_RETRIES = 4`,
transient-error detection, and a one-off probe that drops to per-text embedding
if the installed SDK does not honour batching. Deterministic lexical fallback
(`OCR_WEIGHT = 0.55`, `DESC_WEIGHT = 0.45`) so it runs with no external service.

**Image check first (`panel_stats.py`, since 2026-10-04 — see E8).** Each
panel carries a `role` from its own pixels: `art`, `bubble`, `fragment` or
`credits`. Bubble/fragment/credits are junk whatever the description says; an
`art` panel with ink ≥ 0.30, both sides ≥ 120 px and a description is never
dropped by a wording rule. Panels without a role (older projects) fall through
to the rules below unchanged.

**Junk filter (`is_junk_panel`) — two regimes:**

- *Vision-segmented* beats are model-curated, so the keyword filter does not
  apply. Junk only if physically empty: a degenerate crop under
  `_MIN_BEAT_PX = 40`, or no text **and** no description.
- *Geometric* crops use a **positive-keep** rule: junk unless the description
  names a real subject or a real scene, minus an abstract/decorative override
  that drops bubbles, slivers, bare SFX and blanks.
- `_PROMO_BLOCK` (promo/credits) outranks every keep-rule in every regime.

Junk gets a steep finite cost, so the path avoids it unless nothing else is
reachable.

**Provenance constraint:** a beat may only land on a panel from its own scene;
violation cost `CONSTRAINT_COST = −1e6` (steep but finite, so a malformed
provenance list can't make the DP insoluble).

**Importance bonus:** `panel_importance` = normalised area + 0.5 if ≥ 4 OCR
words + 0.3 if the description names both a subject and a scene, weighted at
`IMPORTANCE_W = 0.15`. `HOLD_CAP_S = 12.0` caps seconds on one panel.

**Timeline:** `build_timeline` emits one shot per beat, then snaps each shot's
end to the next shot's start — exact tiling, no gaps, no overlaps.

## A6. Choose the crop — `shot_planner.py`

**Conditional and narration-driven — this is the stage most unlike the lab.**

- `should_crop_close(text)` gates everything: a crop analysis runs **only** if
  the assigned narration mentions one of ~30 `_DETAIL_KEYWORDS` — face, eyes,
  glare, expression, hand, fist, grip, sword, blade, dagger, chain, wound,
  blood, bubble, caption, shout, scream, tear… Everything else stays full frame.
- When it fires, the model (`gemini-2.5-flash`) is given the panel image **and
  the list of narration beats assigned to it**, and returns per beat:
  `crop_bbox_norm`, `framing_mode` (`close_up|medium|full`), `focus_reason`,
  `focus_confidence`. Run in parallel via `ThreadPoolExecutor`.
- **One crop contract**, shared by the exporter and the editor:
  `FULL_FRAME_TOL = 0.01`, `CROP_MIN_AREA = 0.12`, and
  `normalize_crop` / `crop_status` / `effective_crop` / `is_sub_crop`. This
  exists because each side once decided for itself — the exporter treated any
  box as a crop, the editor ignored it entirely, and 41 of 82 segments rendered
  differently from what the board showed.
- `get_crop_layout` computes `scale_w/scale_h/left/top/w/h/ar` against the
  1920×1080 card constraints (max-width 46%, max-height 90%).

**The ordering matters:** the crop is chosen **after** the script exists and is
driven by it.

**Then automatic framing** (`auto_framing.py`, step 2b of `plan_shots`): shots
still on the default whole panel get a subject crop (balloons/gutters out), and
tall sideways-looking panels get a turn suggestion. See E39.

## A7. Build segments — `hyperframes/segments.py`

`build_segments` opens a new segment whenever `panel_id` **or**
`crop_bbox_norm` changes, collects the beats that play over it, and stamps
`dur` and `clip = clips/seg_XXX.mp4`.

---

# PART B — the Claude lab (`claude_lab.py`, `claude_plus.py`, `claude_place.py`)

> **This part was rewritten on 2026-09-19.** The previous version described
> `claude_pipeline.py`, the first draft of the lab. Its "absent compared to the
> default" lists — no coverage target, no DP, no provenance constraint — were
> accurate then and are wrong now: the Claude+ upgrade added all three. Treat
> any older copy of this section as describing a pipeline that no longer runs.

## B1. Cut into panels — graduated to production, tab archived

> **Rewritten 2026-09-24.** This section described a `claude | yolo` switch in
> the TEST tab. Both are gone as an operator-facing choice: the
> background-registration splitter became the production path (see A1) and the
> Split and TEST rail tabs were archived on 2026-09-23. Their drawers and
> routes remain so existing runs stay openable.

The lab no longer owns a splitter of its own worth documenting separately. A
Claude-driven splitter (`split_with_claude`) still exists in `claude_lab.py`
— one vision call per page at `PAGE_MAX_PX = 1400`, validated against a
`COVERAGE_TARGET = 0.85` ink gate with gap recovery, tall-panel recursion and
blank rejection — but it is not the path any ingest takes, and it costs money
that A1's splitter does not.

**What the operator chooses now is the ENGINE, not the splitter.** One ingest
entry point takes `engine = gemini | claude`, recorded per project.
**Gemini is the default**: a newer path earns default status with data, not by
being newer. Both engines use the same A1 splitter.

*Known gap, filed:* the lab listing still keys on the `-lab-` substring in a
folder name while the engine now lives in a field, so the two can drift. The
rename is deferred until `run_lab` is next touched, and must be atomic across
`lab_id`, `lab_dir` and that filter.

## B2. Read each panel — `claude_plus.describe_plus`

Batched vision calls. Each panel returns more than prose:

| Field | Why it exists |
|---|---|
| `ocr` | the words actually on the panel |
| `visual_description` | what is depicted |
| `ocr_confidence` | feeds `panel_weights()` at placement time |
| `desc_confidence` | low confidence is surfaced, not hidden |
| `needs_review` | the model flagging its own uncertainty |
| `subject_type` | `character / scene / object / text / credits` |
| `focus_hint` | **advisory only** — never a crop box |

`audit_description()` checks the prose for the failure modes that matter
(missing action verb, hedging, restating the OCR), and **exempts static, text
and credits panels** from the action-verb rule, because a title card has no
action to describe and flagging it is noise.

**Resumable.** Descriptions are checkpointed to `descriptions.json` after every
batch and the stage skips panels already read (`skip=done`), so a run killed
here resumes without re-paying. Cost is banked per batch, so a run that dies
half way still reports what it actually spent.

## B3. Write the script — `claude_plus.script_plus`

Scene-aware and **budgeted**, which is the part the default does not do:

- `word_budget(n_panels, n_dialogue)` sets how much narration a scene has
  earned from how much is actually on the page.
- `scene_budget()` applies it per scene, with a dense-scene allowance.
- The budget is a **target range**, not a point: `TARGET_MIN_FRAC = 0.50`,
  `TARGET_MAX_FRAC = 0.90`. A single number made the model pad to hit it.

Then critique and revise, with issue types including `missing_worldbuilding`.
`underspend_issues()` is computed **in code** rather than asked of the model —
under-spend is arithmetic the pipeline already has, and asking a model to check
arithmetic it just produced is how you get agreement instead of an answer.

## B4. Place lines on panels — `claude_place.place`

A **dynamic-programming solver**, not a single "assign these" call. Forward-only
(a line may not reach backwards into an earlier panel), with tuned costs:

| Cost | Value | What it buys |
|---|---|---|
| `HOLD_PENALTY` | 0.06 | mild resistance to sitting on one panel |
| `OVER_HOLD_PENALTY` | 0.5 | sharp resistance past the cap |
| `HOLD_CAP_S` | 12.0s | the point where a hold becomes a stare |
| `JUNK_COST` | 3.0 | keeps lines off credits / SFX / title cards |
| `PROVENANCE_COST` | 0.3 | a line should land on the panel it was WRITTEN from |

`PROVENANCE_COST` was calibrated by sweep, not guessed: **0.9** pinned every
line to its source panel and escapes fell to zero (a wall); **0.5** allowed one
escape; **0.3** restored full recovery while still preferring provenance.

`panel_weights()` weights candidates by OCR confidence, so a panel the reader
could not read is a weaker target. `expand_units()` then spreads a unit across
consecutive panels for visual progression, with `MIN_VISUAL_SEC = 1.4` and a
`_distinct()` check so "progression" means a genuinely different image.

## B5. Choose the crop — **after** the script, not during the read

The single most important structural change. The first draft chose crops during
the read pass, which made it *structurally impossible* for framing to serve the
narration — the line did not exist yet.

Crops are now planned last, by `claude_plus.plan_crops`, and every proposed box
is run through the shared `crop_score.choose_crop` with the **RAW** box (an
earlier bug normalised slivers before measuring them, which made rejections
unattributable). Full frame wins unless a crop beats it by a real margin *and*
passes lint. `focus_confidence` is never the gate — the two worst boxes in the
Martial Genius audit both carried 1.0.

## B6. Beats, voice, segments — shared, unchanged

`segment_beats_scenes`, the TTS path and `build_segments` are the default
system's code, imported and run as-is. The lab does not fork the spine.

---

# PART C — side by side

> Rewritten 2026-09-19. The previous table's "Claude lab" column said *none*
> for tall panels, blank crops, script budget, script QC and hold control, and
> "one prompt, dedup only" for placement. Claude+ added every one of those, so
> the old table now overstates the gap everywhere **except panel cutting** —
> which is the one place it was, and remains, real.

| Decision | Default (Gemini) | Claude+ lab |
|---|---|---|
| **Panel cutting** | **4 passes, coverage-gated 0.85, bubble/figure anchors, trim-to-content, ~25 tuned thresholds** | 1 vision call + coverage gate 0.85 + retry + gap recovery + blank drop + YOLO fallback |
| **Tall panels** | **recursion → vision beats → moment slices → valley cuts** | `_split_tall` — valley cuts only |
| Blank/junk crops | density threshold + archive | the **same** `_is_blank_crop`, reused |
| OCR | exact, punctuation kept | exact, **plus `ocr_confidence`** which feeds placement |
| Description form | max 50 words, must open with an action verb | audited for verb/hedging/OCR-restating, **static + credits panels exempt** |
| Script length | computed budget 12/panel + 7/dialogue | `word_budget` + `scene_budget`, as a **range** (0.50–0.90) not a point |
| Script QC | critique pass, 5 issue types | critique + revise, incl. `missing_worldbuilding`; **under-spend computed in code** |
| Placement | global DP, embeddings, junk filter, importance, provenance | global DP, **OCR-confidence weights**, junk filter, `PROVENANCE_COST` 0.3 (swept) |
| Hold control | `HOLD_PENALTY` 0.06, `HOLD_CAP_S` 12s | the same constants, plus `MIN_VISUAL_SEC` 1.4 for progression |
| Crop trigger | only when narration hits a detail keyword | planned per placement, then scored |
| Crop scoring | `crop_score.choose_crop` | **the same** `crop_score.choose_crop` |
| Crop timing | after the script, driven by it | after the script, driven by it |
| Beats / voice / segments | `beat_segmenter` + `build_segments` | **the same modules, imported** |

**The honest summary:** these two systems have converged. Reading, scripting,
placement, cropping and timing are now either the same code or the same ideas
with different tuning. **Panel cutting is the one stage that never converged**,
and it is the stage where the default has four passes and roughly twenty-five
tuned thresholds against the lab's single call plus a validation gate.

---

# PART C2 — the blend (`splitter="yolo"`)

The operator's read after chapter 352 was: *Claude's OCR, description, script
placement and on-screen timing are better; the default's panels are better.*
Part C says why that is exactly what you would expect.

**The blend already exists and needs no new code.** `split_with_yolo` shells out
to `panel-split/split_panels.py` with the same argv, cwd and env that
`ingest.py` uses — so running the lab with `splitter="yolo"` gives production's
panels, unmodified, feeding Claude's reading, scripting, DP placement and
crop-after-script.

| Stage | Blend uses | Why |
|---|---|---|
| Panel cutting | **default (YOLO, 4-pass)** | the stage that never converged, and the default wins it |
| Read / OCR | Claude+ | confidence fields feed placement |
| Script | Claude+ | budgeted, critiqued, world-building aware |
| Placement | Claude+ DP | provenance-constrained |
| Crop | Claude+ → shared scorer | planned after the line exists |
| Beats / voice / segments | shared | identical in both |

Cost note: the split stage costs **$0** in the blend (YOLO is a local model, no
API calls), so a blend run is *cheaper* than a `claude`-split run of the same
chapter, not more expensive.

The board column that changes is **Panel**. `/panelimg/{pid}` serves the panel
PNG the splitter produced, so the Panel column is a direct view of the splitter
— which is precisely the column the operator wanted back.

---

# PART D — where to go from here

Ranked by expected effect on output quality.

1. **Move the crop decision after the script.** Port `should_crop_close` and
   pass Claude the beats assigned to each panel. This is a pipeline reordering,
   not a prompt tweak, and no amount of prompt tightening substitutes for it.
2. **Port the word budget and density rule** into the script prompt verbatim,
   with the banned vocabulary and the reported-speech requirement.
3. **Add a critique/revise pass** to the lab script stage — the default's five
   issue types are model-agnostic and would transfer unchanged.
4. **Port the 50-word cap and the forced action-verb opening** into the read
   prompt, with the banned openers.
5. **Give the Claude splitter a coverage check.** Compute ink coverage of the
   returned boxes and re-prompt (or fall back to gutter recovery) below 0.85 —
   currently nothing tells Claude it missed art.
6. **Enforce the ordering the placement prompt asks for.** A monotonicity check
   with a repair step would catch what the instruction cannot guarantee.
7. **Port `CROP_MIN_AREA = 0.12`** so a sliver crop is impossible.
8. **Tall-panel handling.** The lab has no equivalent of `TALL_RATIO` /
   moment-slicing; on webtoon-style strips this is likely the largest single
   source of difference in panel counts.

## A note on what the comparison currently measures

The default encodes a long tail of specific fixes, each traceable to something
that went wrong: the 50-word cap, the banned openers, the dialogue-fidelity
rule, the crop contract, the coverage gate, the finite over-hold penalty. The
lab's prompts are first drafts.

So the present result measures **tuned Gemini against untuned Claude**, not
Gemini against Claude. Items 1–4 above would make it closer to a fair test.

---

# PART E — running it: autopilot, review, spend (added 2026-10-03)

Operator runbook with every knob: `docs/AUTOPILOT_RUNBOOK.md`. This part
explains the design and why.

## E1. Chapter Autopilot — `review_ui/autopilot.py`

Ingests new chapters by itself so they appear in **Projects** ready to review.
It reuses the ordinary ingest queue, one chapter at a time; it is not a second
pipeline.

- **What it picks:** every watchlist (Tracker) series. Each series starts at its
  **latest 3 chapters**, fixed the first time autopilot sees the series (stored
  in `start_from`, so the window does not slide), then continues in story order
  through every new release.
- **Order — round robin:** the next chapter goes to the series autopilot has
  made the fewest chapters for; ties go to watchlist order (tier, then rank).
  So each pass serves the top-ranked series first, then the rest.
- **When:** a scheduler thread (`server._scheduler_loop`, every 10 min, first
  pass 60 s after boot) starts at most one chapter, only if the ingest queue is
  empty, today's count is under `per_day` (default **4**, America/New_York day),
  and one chapter's estimate fits both autopilot's budget and the site cap (E4).
- **Engine:** Gemini only, on the Flex tier (`AUTOPILOT_TIER`, default `flex`).
- **Never repeat:** a ledger in `projects/_autopilot.json` records every chapter
  autopilot queued and every manual ingest that finished. It survives project
  deletes, so a chapter you deleted on purpose is not re-made. Chapters deleted
  before 2026-10-03 predate the ledger and are not in it.
- **Failures:** the first failure waits an hour before a retry; a second blocks
  the series ("needs you") with the error, so story order is never skipped.
- **Never hijacks the board:** autopilot jobs are tagged `source: autopilot`.
  The page never adopts or auto-opens them, so a chapter finishing in the
  background cannot switch the board away from the one you are reviewing.
- **Card (Ingest page):** ON/OFF, next chapter, why it's waiting, today's count
  (editable), spend vs budget and cap, last chapter, last check, undo; per-series
  pause / resume / retry; ↻ check now re-reads every series page (free).

## E2. Review inbox — Projects

Status is derived from files the studio already writes, with no new state:
**Ready for review** (ingested, not approved) → **Approved** (`storyboard.json`)
→ **Rendering** (finalize job running) → **Rendered** (an `.mp4` in
`exports/`) → **Published** (a `publishes.json` result is `published`) →
**Archived**. Rows show an `auto` badge, the free story-check count
(`validation.json`, run in `rules` mode after every ingest), and Claude-lab
copies are labelled so they no longer read as duplicate chapters. The sidebar
shows "N to review". Approve still renders and exports automatically.

## E3. Stop and resume — everything

| What | Stop | Resume |
|---|---|---|
| All of autopilot | card → Switch off (nothing new starts) | Switch on |
| One series | card → ⏸ pause | ▶ resume |
| A running ingest | Logs → ⏸ / ⏹ (lands between pipeline steps) | Logs → ▶ |
| A stopped / failed ingest | — | Logs → ▶ re-queues the same record, reusing cached stages |
| An approve-render | board's ⏹ | Logs → ▶ (open that project first) |

A chapter you stopped is never re-picked by autopilot on its own; its series
shows "stopped by you" until ▶ or ↻ retry.

What happens without you:
- **Deploy/restart:** an ingest cut off in the last 6 h becomes `interrupted`
  and is re-queued at startup (`RESUME_MAX = 2`). Older or owner-stopped ones
  are written off as before. Railway volumes cannot attach to two containers,
  so an old and a new server never run the same job.
- **Spend cap hit:** the ingest becomes `budget_paused` (not an error) and is
  re-queued first after midnight ET.
- **Archive:** a project with a published video is archived and its folder is
  deleted **14 days** later unless you press **Keep**; Unarchive cancels it.
  The open project is never deleted. Exports are separately kept 7 days.

## E4. Spend limits

- **Site cap** `MAX_DAILY_SPEND_USD` = **$10** (Railway). Checked before every
  paid call, every job, manual or automatic: the hard stop.
- **Autopilot budget** `budget_usd` = **$6** (card). Counted from autopilot
  jobs' own metered spend today; decides whether a chapter *starts*, so a
  chapter started under budget can finish slightly above it.
- **Estimate** used for both checks: mean metered cost of the last 5 autopilot
  chapters ($0.80 until there are any).

## E5. Metering — real tokens at published prices (`usage.py`)

The fix of 2026-10-03, and why the earlier numbers were wrong:

- The Interactions API (our `AQ.` key) reports `usage.total_input_tokens /
  total_output_tokens / total_thought_tokens / total_cached_tokens` plus
  `service_tier`. The readers looked for generateContent names, got 0, and
  `Meter.tokens(0, 0)` counted that as a real report: **3,145 calls from
  2026-09-12 were logged at $0.00.** Earlier calls were priced at a flat
  $0.001 each.
- `usage.parse_gemini_usage` reads both shapes. **Thinking tokens are billed
  as output** (a one-word answer used 57–78 thinking tokens), cached input at
  the caching rate, Batch/Flex at half.
- A zero report is never "free": the call keeps its estimate and is logged
  `metered: false`.
- Each log row carries `prompt_tokens`, `output_tokens`, `thought_tokens`,
  `service_tier`; Logs → API usage shows them per call.
- Published Standard rates (ai.google.dev, read 2026-10-03), per 1M tokens:

| Model | In | Out (incl. thinking) | Flex / Batch |
|---|---|---|---|
| gemini-3.8-flash | $0.75 | $3.75 | half; **doubles 2027-01-01** (applied automatically) |
| gemini-3.5-flash | $1.50 | $9.00 | half |
| gemini-3.1-pro-preview (≤200k) | $2.00 | $12.00 | — |
| gemini-2.5-flash (crop planner) | $0.30 | $2.50 | — |
| gemini-embedding-2 | $0.20 | — | no Flex |
| gemini-3.8-flash-tts | $0.50 text | $9.00 audio | doubles 2027-01-01 |

Env `PRICE_*` overrides still win. Live proof call (`meter-check-20261003`):
8 in / 65 out (64 thinking) = **$0.000597**, exactly the sheet price.

## E6. What a chapter costs

Calibrated to the owner's Google bill ($53 to 2026-10-03): those ~8,000
under-counted Gemini calls really averaged **$0.0053** each on 3.5 Flash. A
median chapter is about 57 segments, 8 minutes of video, 162 describe+narrate
calls, 7,900 voice characters.

| Setup | Per chapter | 4 a day: day / month / year |
|---|---|---|
| 3.5 Flash, Standard (before 2026-10-03) | ~$1.15 | $4.88 / $146 / $1,782 |
| 3.8 Flash, Standard (manual ingests now) | ~$0.68 | $2.98 / $89 / $1,088 |
| **3.8 Flash, Flex (autopilot now)** | **~$0.49** | **$2.22 / $67 / $811** |

Per chapter = describe + narrate + voice (~$0.14) + matching (~$0.005) +
server (~$0.15). Days include ~$8/month fixed Railway (memory is its largest
line). Not included: Upload-Post ($24/month, shared with Scrapper). These are
estimates until the first autopilot chapters are metered end to end; the card's
"~$ a chapter" switches to the measured average by itself. Disk is ~250 MB a
chapter against a 28 GB volume, so archiving matters.

## E7. Audit of the first autopilot chapters (2026-10-04)

Seven projects were compared on the server: six autopilot chapters and Fog
Land ch.2 (manual, 2026-10-02, 3.5 Flash).

**Same as the manual path:** autopilot runs the same `ingest.run_ingest` code.
The only differences are the model (3.8 Flash, now used by manual ingests too)
and the Flex tier, which changes queueing and price, not output. No panel
batching is used. No describe call failed. Every *usable* panel reached the
timeline (0–1 per chapter left off).

**Crops are not lost.** Real close-up crops per chapter: 6–15 on autopilot vs
11 on Fog Land; the planner fired on 11–21 vision crops per chapter. Files
missing from autopilot folders (`exports/`, `assets/`, `storyboard.json`) are
created by Approve, so their absence before review is expected.

**Two real gaps, both older than autopilot:**

1. **Dialogue on junk panels never reaches the script.** `narrate.load_panels`
   drops `is_junk_panel` panels before writing, and a panel whose picture is
   only a speech bubble or a text card has no subject or scene word, so it is
   junk. Its OCR'd dialogue is lost. Measured share of dialogue words sitting
   on junk panels: Mount Hua ch.180 **27%** (30 panels), Extra's Academy 114
   11%, Iron-Blooded 180 10%, Regressed Mercenary 96 8%, Stellar 129 5%, Fog
   Land 2 4%, Fated Villain 358 2%. Worst on Asura, where the Sept 23 splitter
   cuts floating bubbles out as separate panels.
2. **A wording override drops real scenes.** `_ABSTRACT_OVERRIDE` includes
   `(running|curving|…|extending) (down|along|across…)…(edge|frame|panel…)`,
   meant for stray gutter lines. Mount Hua's 900×3994 establishing shot ("…
   dense foliage and rocks **extending down the panel**") matched it and was
   dropped although it names a slope, rocks, night and a building.

Also noted: tiny slivers (7–64 px) come back with empty descriptions; they are
correctly junk. A very tall panel (AR ≈ 4.4) ships as one card; the
tall-panel slicing of the legacy splitter does not run on the default path.

## E8. Image check — bubbles, blanks and credits (2026-10-04)

**Why:** the owner's Murim 44 board showed speech-bubble cards ("I THOUGHT IT
WAS JUST A PERFORMANCE", "ELDER,") and near-black strips (embers, a red slash,
rain in darkness) each with its own narration line and 6–9 s on screen. They
passed the wording-only junk filter because the AI's descriptions used keep
words: "spiky **burst** bubble", "blood-red **energy**", "**glowing** embers",
"**rain** streaks". The QA pass had no rule about what a panel *looks* like.

**How (`panel_stats.py`, run by ingest right after describe; free):** a 300 px
thumbnail gives `ink` (share of pixels clearly unlike the dominant colour),
`std` (luma contrast) and `luma`; with the OCR and description:

| Role | Rule | Off the timeline? |
|---|---|---|
| `credits` | description says credits/logo/title card, OCR has a site or scanlation credit, or a page-1 panel ≥25% wider/narrower than the chapter (the aggregator banner) | yes, never narrated |
| `fragment` | thinner than 40 px, or no text **and** contrast < 20 **and** ink < 0.10 | yes |
| `bubble` | has text, no person/creature and no place in the description (quoted lettering and "no …" clauses ignored), and ink < 0.16 or the description calls it text/lettering/bubble | yes — **its dialogue is handed to the next art panel on the same page** (text first), else the previous one, before the script is written |
| `art` | everything else | yes if ink ≥ 0.30 etc. — wording rules can't drop it |

Calibrated on Murim 44 (145 panels): fragments had contrast 0–13, real story
panels never below 34; bubble cards ink 0.09–0.13; real art ink 0.21–0.62.
Dry run on all 8 live chapters: 71 panels go off (23 credits, 29 fragments,
19 bubbles) and 10 real scenes come back (the Mount Hua
mountain shot and vault door, a Murim rooftop leap, marching soldiers…).

**QA:** `validator.rule_findings` now raises a **high** finding when a bubble,
fragment or credits panel is on screen in the video (e.g. ticked back in by
hand), so it shows on Check before review.

**Effect on the script:** bubble dialogue now reaches narration through the
neighbouring panel (Mount Hua 180: 29 bubbles' dialogue; Extra's 114: 24),
instead of being dropped with the panel.

## E9. Story research — a sourced Series Bible for every series (2026-10-04)

**Before:** the Series Bible (`series_bible.py`; injected by ingest into describe,
narrate and SEO) existed only for Murim Psychopath, hand-written on 2026-10-01.
Every other series' chapters were written with no cast, pronouns or world rules.

**Now (`series_research.py` + `review_ui/research_service.py`):**
1. **Grounded research:** Gemini 3.8 Flash `generateContent` with the
   `google_search` tool (works with our `AQ.` key via the `X-goog-api-key`
   header). The answer comes back with `groundingChunks` (sources) and
   `groundingSupports` (which sentence each source backs).
2. **Sources resolved and graded:** official (webtoons.com, Naver, Kakao,
   publishers), trusted (Wikipedia, Anime News Network, MangaUpdates, AniList,
   MAL, Novel Updates), **wiki** (fandom), low (Reddit, YouTube, social).
3. **Structured** by a second call (no tools) into the bible schema, each
   entry citing source numbers. **Owner rules:** characters need an official,
   trusted or wiki source (fan wikis allowed for names, pronouns and looks; the
   panels' own image + OCR check is the agreement); world and story facts need
   official or trusted, otherwise they're kept as "unverified" and not fed to
   the narrator; disputes between sources are kept for the owner.
4. **Merge:** what's already there wins (Murim's hand-written bible, owner
   edits marked `origin: owner`); research only adds characters (an alias match
   counts as already listed) and fills empty world fields.
5. **Saved under every mirror's slug**, so ingest finds it whichever source a
   chapter comes from (Asura slugs drop the rotating code; WEBTOON slugs keep
   the title number, e.g. `the-stellar-swordmaster-5988`).
6. **When:** automatically on the first chapter of a series with no bible
   (ingest, before describe); on demand per series (📖 cast → ↻ research
   again) or for every series missing one; metered (~$0.02 a series).
7. **Learns from our chapters:** after each script, capitalised names it keeps
   using that the bible lacks become `suggested_characters` for the owner to
   confirm (never added by themselves).

UI: Autopilot card → All series → **📖 cast** (cast table with origin and
source grades, world, story so far, disputes, suggestions, sources; ↻ research,
✏️ edit). Moves to the Series board in step 1. Routes: `GET/POST /api/series/bible`,
`POST /api/series/research` (one series, or `missing_only`). Tests:
`test_series_research.py` 28/28.

## E10. Series board — calendar and watchlist merged (2026-10-04)

Tracker now has **📚 Series** (default) and **✏️ Manage list** (add a title,
sources, tier/rank). One card per series: cover, tier (**Make now / Next up /
Watching** — display names; stored ids unchanged), rank, source, latest chapter
and date, autopilot state, **Made · Next · N more in the plan**, **earlier
chapters not planned**, **new since last made**, research status (📖 N
characters, disputes, new names), and controls (▶ make now, ⏸/▶, ↻ retry,
📖 cast, chapters ▾ → Ingest this chapter / **plan backfill from here**).

- "Made" = projects on disk **plus the autopilot ledger**, so a made-then-
  deleted chapter stays made (the old "not made yet" counted every chapter
  since ch.1 and ignored the ledger).
- "Left in the plan" = autopilot's remaining chapters from its start window.
- **Backfill** (owner rule: never by default): `POST /api/autopilot/backfill`
  moves that series' start back to ch.N; autopilot then makes N, N+1, … in story
  order before that series' newer chapters.
- Speed: `/api/series/board` carries no chapter arrays; a card's chapter list
  comes from `/api/series/chapters` when "chapters ▾" is opened; covers load
  lazily.
- Filters: All · Next up for autopilot · New since last made · Needs you ·
  Paused · Caught up. Sort: latest release (calendar) or plan order.
Tests: `test_series_board.py` 13/13.

## E11. Logs & Activity — like Scrapper's (2026-10-04)

- **🔴 Live** (default): one line per event, `time [kind] message`, coloured
  by level; filters (Autopilot · Ingest · Render · Research · Errors) and
  search; follows new lines unless you scroll up. Source:
  `review_ui/events.py` → `projects/_events.jsonl` (newest 5,000), read with
  `GET /api/events?after=<id>` every 3 s (polling, no held-open connections).
  Emitted by: ingest (start, each stage, image check, research, finish with
  cost / paused / stopped / failed), autopilot decisions in plain words
  (`autopilot._SAY`), approve → re-voice → render → export, research per
  series, archive, scheduler failures.
- **⏳ Jobs**: grouped Running · Waiting · Finished today · Earlier
  (`GET /api/logs/jobs`), each with a readable chapter name, kind icon, stage,
  progress, elapsed, cost (from the usage log), "(deleted)" when the project is
  gone; export records labelled as exports. Pause / ▶ resume / two-tap ⏹ / 🗑.
- **💰 Spend**: today vs the $10 site cap and the $6 autopilot budget, the month
  by day, by provider, recent chapter costs, and every call with real tokens
  (`GET /api/spend`).
- **🗒 What changed**: unchanged.
- **Jobs bar on every page** (`theme.JOBS_JS`, board and Review): now reads the
  light `GET /api/jobsbar` (in-memory) instead of two full listings every 4 s;
  readable names, ⏸, ▶ resume for restart/cap-waiting jobs, **two-tap Stop**.
Tests: `test_logs.py` 18/18.


## E12. ⚙️ Settings & Channels (2026-10-04)

One page (left menu → ⚙️ Settings & Channels) showing every studio setting and its current state. It reads from `GET /api/settings/overview` and saves through `POST /api/settings`. The settings are stored in `projects/_studio_settings.json` and handled by `review_ui/studio_settings.py`.

| Card | Shows | Change it |
|---|---|---|
| 🟢 Connection | Deployed commit; scheduler running, its last check and last error | — |
| 💰 Spending | Site spend today against the $10 hard stop; autopilot spend against its $6 budget; the date the prices were read | Autopilot budget: the Autopilot card. Site cap: Railway `MAX_DAILY_SPEND_USD` |
| 🤖 Autopilot | On/off, chapters per day, the starting window, model and tier | The Autopilot card on Ingest |
| 🔗 Channels | Upload-Post status and the connected accounts | Checkboxes for which accounts new videos post to, plus privacy → **save** |
| 🎬 Export | Video speed (default **1.25×**) | 1.0 / 1.1 / 1.25 / 1.5 → **save**. Locked when the Railway `EXPORT_SPEED` variable is set (that variable wins) |
| 🎙️ Voice | The studio narrator and style | Ingest. Approving a chapter re-voices it if its voice is out of date (E-section above) |
| 🗄️ Storage | Disk use, the largest projects, 7-day export retention, archive deletion 14 days after publishing | — |
| 💾 Backups | A per-chapter download link. A Railway volume restore replaces the whole disk | — |

**Posting defaults:**
- New videos post to 🦩 Flamingo Remix (`mk:youtube`).
- Privacy starts **private** and becomes public only once the owner picks "public" and presses **save**. Nothing is made public by omission, which is a standing guarantee and a precondition for rights gating.
- Every video still needs its own Publish press, because the posting schedule (step 5) is off.

Tests: `test_settings.py`.

## E13. 📺 Publishing Studio (2026-10-04)

The left-menu item **📺 Publishing Studio** (it replaced "Review & Publish") opens inside the main app. The four tabs follow a video's life:

| Tab | What's in it | What you do |
|---|---|---|
| 👀 Needs review | Rendered videos not yet approved, or approved before the cut changed | ▶ Watch & review opens the per-video page (verdict, SEO, thumbnail, publish details) |
| 🎬 Ready to post | Approved and not yet posted | Tick, pick channels and privacy once, then **Send ticked to queue** |
| 📋 Queue | Waiting to post, in order | ↑/↓, **🚀 Post now** (tap twice), ✕ remove. A failure shows why, with ↻ try again |
| ✅ Published | Everything posted, with links per channel | 📈 load YouTube views and likes |

- **Post now** uses the same checked publish job as before. The video must be approved, the cut unchanged since approval, the metadata valid, the channel connected, and the video not already posted.
- **Kept until posted:** queued videos are exempt from the 7-day export cleanup. Once posted or removed, the normal rule applies again.
- **No automatic posting:** the posting schedule (step 5) will post the next queued video at set times, but only once it's switched on in Settings.
- Data lives in `projects/_post_queue.json` (`review_ui/publish_queue.py`). Routes: `/api/studio*`. Tests: `test_publishing_studio.py`.

### E13b. How the thumbnail copilot picks its pictures (updated 2026-10-06)

Spec: `docs/audit/07_THUMBNAIL_RECIPE.md`. Engine: `review_ui/thumbnail_studio.py`. Everything is composited from the chapter's own pictures and the series cover. No image is ever generated.

- **Face boxes:** one metered Gemini vision pass per chapter (`face_boxes.py`) finds the faces, which face is the series lead, speech bubbles, and the cover's logo/watermark.
  - It covers at most 60 panels plus the cover (`THUMB_FACE_PASS_MAX`).
  - About 1¢ per 10 panels; cached, so a chapter is analysed once.
  - Without a key, or past the daily limit, panels rank without faces.
- **Panels are rejected when** they are near-black (luminance < 18), more than 22% bubbles, watermarked, have no face covering ≥ 8% of the panel, have a face under 22% of the frame height, or the face would block the hook. Credits, bubble cards and slivers are skipped as before.
- **Score of the survivors:** face size ×3, series lead ×2.5, face height, contrast, sharpness, room for the text ×1.5, minus extra faces.
- **No look-alikes:** two panels within 18 bits of dHash **and** a colour difference of 30 or less count as the same picture.
- **Layout:**
  - Crop to fill 16:9 around the face; no blurred side bars. The one exception is a small cover enlarged more than 1.9×: the sharp art covers the right 62% and a blurred copy fills the rest.
  - Face on the right; if it's in the left 45%, the art is mirrored.
  - Yellow `#FFD400` hook (Anton font, 84 px minimum cap height; words are cut, never shrunk), black outline.
  - One arrow to the lead's face, stopping 18–30 px short of it.
  - A bubble under the hook is painted over from its surroundings.
- **Cover:** the cover's own logo and watermark are removed (wide bands trimmed, corner marks painted over). Default bottom trim is 32% (`THUMB_COVER_TRIM_BOTTOM`), so a title band never shows.
- **CH badge** (top left): it always contrasts with the art behind it. When the series colour is too close (CIE ΔE < 35), it switches to the complement, then yellow, red, white or black.
- **Designs:**
  - Panel hero, cover hero, panel + cover, cover inset, two moments, clean.
  - The cover designs ("Cover art + chapter number", "Cover art centered + blur") lead when the series has a cover. An approved series style is always first.
  - ↻ rotates to the next designs, uses unseen panels, and shifts the colour ±12°.
- **Preview without changing anything:** `POST /api/thumbcopilot/preview` renders a chapter's default into `thumbnails/_preview/`.

## E14. ⏱️ Posting schedule (2026-10-04) — off unless you switch it on

- **Where:** ⚙️ Settings → ⏱️ Posting schedule. Set times in Eastern (default 12:00 and 18:00) and a per-channel daily cap (default 1). Turning it on takes two taps on save.
- **What it does:** every 10 minutes the scheduler checks for a due time. At each due time it posts the **next video in 📺 Publishing Studio → Queue**, using that video's channels and privacy. Each time slot fires at most once a day.
- **The cap:** a channel never gets more than N posts in one Eastern day, counting your manual Post now presses. A video that would go over the cap waits, and one for another channel may go first.
- **When nothing posts:** if the queue is empty, everything would go over the cap, or the publish check refuses (not approved, the cut changed, no channel connected), the slot is skipped and the reason appears in Logs → Live. A refused video shows as failed in the Queue with ↻ try again.
- **To stop:** untick "on" and save. Videos already queued stay queued.
- **Two channels, no review sheet (2026-12-15):** with the Posting Review sheet retired, each time slot posts once **per channel** (Flamingo and Heron each get a video at 3 pm, 6 pm, 10 pm), still within the daily cap. Before each upload: the channel rules (blocked series, right channel) and one Claude read of the script for copied dialogue and spoilers. A refused video goes to Errors with the reason and its slot goes to the next video; if Claude can't be reached the video just waits for the next pass. Every upload carries YouTube's AI label.
- **Finished videos approve themselves while the sheet is off (2026-12-17):** the sheet's Approve used to be what moved a video from Video review into the queue, so after the switch nothing reached the queue. Now the scheduler approves each finished video ("Watch the video") the same way the Approve button does, before the posting step, and the checks above still run before every upload. It leaves alone paused series, videos sent back, chapters that belong in a merge, and a shorter video when a longer waiting one holds the same chapters. `AUTO_APPROVE_OFF=1` turns it off.
- **Hold window and ⏹ Stop:** videos upload hours before their slot and sit Scheduled (private) on YouTube until it. While a posted card shows "🕒 goes public …", **⏹ Stop** keeps it private for good (it reads YouTube back and tells you if that didn't work). A video already public is never changed by Stop.
- **Daily summary:** after 11 pm ET, Logs gets one line per day: what posted to each channel, what was refused and why, what was stopped (`GET /api/posting/daily`).

- **Fully automatic (owner, 2026-12-16):** the scheduler builds a never-posted series' first merged video once `AUTO_FIRST_MERGE_MIN` (6) chapters in a row are rendered, and fetches a finished merged video back from Drive when the 7-day cleanup removed it (`_auto_release_pass`); the `auto approve` step (auto_approve.py) then queues it. The checks before upload and the hold window with ⏹ Stop are the gates. `GET /api/auto-release` shows what it would do; `AUTO_RELEASE=0` turns the restore off.

## E15. 📈 Demand research (2026-10-04) — suggestions only

- **What it measures:** once a week (or when you press **📈 check demand** on the Series board), each series gets one YouTube search for recaps of it. Only videos whose titles really name the series count. The signal is the typical (median) **views per day** of those recaps. It also counts how many were posted in the last 90 days, which shows how crowded the topic is.
- **Levels:** high is ≥ 500 views/day, medium is ≥ 100, anything lower is low. Unknown means nobody recaps it yet, which can itself be an opening.
- **Suggestions:** high → Make now, medium → Next up, low → Watching. When the suggestion differs from the series' current tier, the card shows **apply**. Nothing changes until you tap it.
- **Cost:** no money. It uses about 101 YouTube quota units per series, out of 10,000 a day.

## E16. LongForm lessons, part 1 (2026-10-04)

- **Loudness:** every export is levelled to **−14 LUFS**, where YouTube plays videos back, so ours never sound quieter than the next video. Only the audio is re-encoded; the picture is copied untouched. Set `EXPORT_LUFS` on Railway to change the target, or to `off` to skip it. If levelling ever fails, the export keeps its original audio and the Logs line says why.
- **Pacing warnings**, shown in 🛡 Check and on the video's quality card, never blocking:
  - *Long hold:* the same shot on screen for more than 12 s, or the same panel for more than 20 s even with moving crops. Split it with another crop or panel.
  - *Repeat panel:* a panel shown again later in the video. Keep it if it's a deliberate callback.

### E16b. What the script editor changed (2026-10-04)

The narration is written in two passes. A second reviewer reads the whole draft against the panels and flags problems: made-up names, wrong order, a missed beat, a camera or panel mention, repetition, a spoiled reveal. The worst three parts are then rewritten. You can now see this in 🛡 Check → **📝 What the script editor changed**: every issue it found, and each rewritten part with the old text struck through. Only chapters scripted from 2026-10-04 onward have notes.

## E17. 🧩 Pipeline strip — re-run one step (2026-10-04)

Projects → a chapter → **🧩 steps** shows the chapter's progress: Pages, Panels, Descriptions, Script, Voice, Timeline, Clips, Video. Each step has its count and when it last ran.

| Re-run | Clears | Then redone | Cost |
|---|---|---|---|
| describe the panels again | descriptions + everything after | describe → script → voice → timeline | ~$0.45 |
| rewrite the script | script, editor notes, voice | script → voice → timeline | ~$0.24 |
| record the voice again | the recordings and the voice pin | voice (current studio narrator) → timeline | ~$0.14 |
| rebuild the timeline | board, approval, clips | match → crops → segments | free |

- Re-running takes two taps. It replaces the board, which means hand edits and the approval are lost. Exported videos are never touched.
- It is refused while the chapter is being made or rendered.
- Afterwards, open the chapter, check it, and Approve again.

## E18. The new studio (2026-10-04): six places, one status, one look

manhwa.nodepilot.dev now opens the new studio. The old board and the per-video review page stay at `/storyboard` and `/review` (Settings → Tools, or "Classic board" in the sidebar) until everything is checked in daily use.

| Place | What you do there |
|---|---|
| **Home** | Paste any Asura or WEBTOON series or chapter link. See what needs you (videos to approve, boards to review, failures, demand suggestions), the next post, and today's spend. **A video on the Posting schedule (queued or posting) never appears under Needs you** (2026-10-06). |
| **Library** | Every series: priority, autopilot state, cast list (edit it or research it again), YouTube demand, and its chapters. Use **Make** or **Plan from here** for any chapter. |
| **Chapter** | The step strip (Pages → Video) with ↻ Redo per step, and **Render video**. Three tabs: **Board** (segments in video order: edit a line, length, in-video, and More for swap, add or remove a line, move the cut, whole panel, duplicate, move), **Issues** (timing and pacing, story check, script editor changes), and **Video & publish** (watch; **Approve & schedule**; title, description, tags, thumbnail; Post now). |
| **Queue** | To review · Scheduled · Posted · Errors. Approving a video puts it in the next free slot. |
| **Activity** | Live feed, jobs (stop, resume), spend, what changed. |
| **Settings** | Autopilot, narrator voice, channels and privacy, posting schedule, export speed, Google Drive, spending, storage, connection, tools. |

- **One status everywhere:** Found → Making → To review → Rendering → Video ready → Scheduled → Posting → Posted → Archived, plus Waiting and Failed. Each is shown as an icon, a word and a colour.
- **Two taps** for anything that spends money, posts or deletes. There are no pop-up dialogs.
- **Google Drive:** after every export, the video, thumbnail and script are copied to the Flamingo Remix Shared Drive under `Series / Ch N`. Once the copy is safe, the chapter's render clips are deleted to free disk; the next render rebuilds them. Settings shows whether Drive is connected, and the Chapter page has a **Copy now** button.
- **Login:** the same login as before. If a login or secret variable goes missing on Vercel, the site shows a configuration error rather than opening up.

## E19. Since 2026-10-04: publishing, SEO, pages, QA (updated 2026-10-06)

### Needs you vs the Posting schedule
- **A video waiting on the Posting schedule (queued or posting) is never in Needs you.** Its status stays **Scheduled**, even if its board was saved again after the video was made. In that case the chapter shows a note: the scheduled video is the one that posts; send it back to review to use the new board.
- To take something off the schedule and check it again: Posting schedule → ↩ back to review.

### 🔎 SEO — one click, live (Chapter → Video & publish → "What gets published")
- **What it does:**
  1. Fresh research: Google web research on the series (official and Korean titles, author/artist, the names people search for), your channel's latest 50 uploads, a YouTube search of comparable recaps, and a YouTube search for this series.
  2. Writes, then **replaces** the title, description and tags. It asks first.
- **How long:** about **1½–2 minutes**. Measured on ch.32: 102 s, with all four sources answering.
- **How you know it's working:** the button reads "🔎 SEO…" and a box shows each step as it finishes, with its seconds and a running timer. Steps: reading the chapter → web research → your channel's uploads + YouTube searches → writing → filling in.
  - You can leave the page; the result is there when you come back.
  - When it ends, the box lists what was filled and a ✓ or ⚠ per source, so a failed web search is shown, not hidden.
  - Anything still blocking the post is listed.
- **Cost:** a few cents, through the daily spend limit. Too little budget → it stops and says so.
- The older "Suggest…" and "↻ New suggestions" buttons still make suggestions to pick one by one.

### What a chapter's title, description and tags look like (`chapter_title.py`, `description_blocks.py`, `series_pack.py`)
- **Title:** `{hook} - {Series} Chapter {N} Manhwa Recap`, max 100 characters.
  - The writer is told exactly how many characters the hook may use for that series.
  - " Manhwa Recap" is dropped only when that lets the whole hook fit.
  - Refused before posting: the old `P{n} | … | #manhwa` pattern, a title with no hook ("Chapter N" alone), and a title identical to another video's. Within one chapter, a duplicate only counts against videos that actually went out.
- **Description, in this order:**
  1. hook + series + "Chapter N" (≤ 150 chars)
  2. 2–3 sentences about THIS chapter
  3. timestamps by arc (none for a single chapter)
  4. playlist / previous / next links that exist
  5. series info with every alias, status, chapter count, credit
  6. fixed footer (setting `description_footer`)
  7. 3–5 hashtags
  - If block 2 repeats more than 80% of the previous chapter's (word 3-grams), the video can't post until it's rewritten.
- **Tags:** the writer's tags plus every alias of the series, within YouTube's 500 characters.
- **Series pack** (`projects/_series_packs/<series>.json`): title, aliases (web research, Series Bible, watchlist, URL, plus `aliases_manual` that a refresh never drops), characters, genres, status, chapter count, playlist id, thumbnail style. Narration opens with "{title}, also known as {alias}", the alias rotating by chapter.
- **Series defaults:** "Save as series defaults" in What gets published stores tags, playlist, privacy and channels for every chapter of the series.

### Range videos (Track B, `range_compile.py`) — API only for now
- `POST /api/ranges/plan` previews chapters a–b; `POST /api/ranges/build` stitches each chapter's latest **approved** video (stream copy, no AI cost) into a NEW video. It refuses when any chapter in the range isn't approved.
- **Title:** `Full {H}H | {Series} Chapter {a}-{b} | Manhwa Recap | {Genre} | Best Manhwa {Year}`, ≤ 100. "Best Manhwa {Year}" is dropped first, then the genre.
- The range is stored as two numbers (`chapters_start`, `chapters_end`), never parsed from a title. It lives in its own folder `<series>_ch<a>-<b>`, which is reviewed and posted like any video but never counted as a chapter in Library.
- **Not done yet:** adding videos to a YouTube playlist automatically, and a button.

### Looking at one chapter while another renders
- Every picture and clip on a chapter's Board is fetched for **that chapter** (`?project=`). Before 2026-10-06 they came from whichever chapter was open or rendering, which is why ch.32 showed ch.31's pictures.
- While another chapter renders, a Board is view-only: look, watch and review, but edits wait until the render ends.

### Chapter QA
- `GET /api/qa/chapters` (read-only) checks every chapter:
  - its source link matches its folder;
  - every picture is from its own folder;
  - its pages and pictures aren't copies of the neighbouring chapter's;
  - its newest video's length matches its storyboard.
- 2026-10-06: 33 chapters, 0 problems. The "segment clips missing" warnings are normal clean-up after export.

- 2026-10-11: QA also flags **silent narration**: a line with words whose audio is about 0.5 s of silence. That's a voice error the old code hid. Re-voice those lines before posting.

## E20. Audit of Oct 8–11 changes: what broke, how it works now (2026-10-11)

Several sessions changed the studio between Oct 8 and Oct 11. This audit found the breaks and dead ends below and fixed them. Details are in `memory.md` (Session 38).

### Deploys
- `.dockerignore` excluded `manhwa-recap-v1/hyperframes/`. The Dockerfile runs `npm ci` there, so **every deploy after 19:18 Oct 11 failed** and the live server kept old code.
- Fix: only `node_modules/` and `projects/` are excluded. **Never exclude a folder the Dockerfile builds from.**

### Voice failures fail loudly
- Before: when the voice service refused a line, the studio wrote 0.5 s of silence, cached it and carried on. The video then had missing narration and no error.
- Now the line fails with "voice service refused the line …", so the step errors and can be re-run.
- Empty text still becomes a short silence on purpose.
- On startup, silent clips cached by the old behaviour are deleted from `_ttscache`, so they get re-voiced.

### Series record (`_series_packs/<id>.json`): how saves work
- A save **merges**. Owner fields already on disk are kept when the copy being saved lacks them:
  - title lock and hook candidates;
  - playlist and templates;
  - series defaults (tags, privacy, targets, category, made-for-kids, synthetic disclosure);
  - music credit and aliases.
- Saves are serialised by a lock.
- Code that changes one field uses `series_pack.update_fields(...)`, not a load → modify → save of the whole record.
- Why: suggesting hooks saved a stale copy and erased **The Regressed Mercenary Has a Plan**'s locked hook. That hook needs re-locking once.

### Backup sources (mirror discovery)
- Adding a series no longer searches other sites itself.
- After a pasted link is attached and checked, the background follow-up looks for **backup** sources.
- The pasted link stays the preferred source, and discovered mirrors are marked `discovered`.
- To switch it off, set `MIRROR_DISCOVERY=0` (the tests do).
- A job resumed after a restart with no chapter link gets the link from its `project.json`. Without one, the job errors with a clear message instead of scraping an empty URL.

### What the DB layer is, and what it isn't
`db.py`, `models.py`, `queue_manager.py`, `undo.py`, `control.py`, `space.py`, `cleanup.py`, `backup.py`, `momentum.py`, `resume.py`, `ops_config.py` form a separate SQLite layer. It **is not** the live system.

The live system is the JSON stores:
- `_post_queue.json` and the Posting schedule;
- per-project `publish.json` and `uploads.json`;
- the in-memory `JOBS`/`INGEST` with their persisted records;
- the Board's own undo.

The routes `/api/schedule`, `/api/undo/*`, `/api/control/jobs` and `/api/space/cleanup` read and write the SQLite copy only. The current pages don't use them. Wire one into a page only after connecting it to the JSON stores above.

Fixes made so it can't break boot:
- A chapter like "181-183" no longer crashes `init_db`.
- Imports work in the flat layout.
- `purge_expired` only **reports** what could be freed. It never deletes crops.

### Smaller fixes
- `upload_post` account lookup no longer uses an undefined name.
- `GET` series bible no longer calls a missing function.
- Changing a title through SEO Apply drops the stale spec-10 marker, so your own title isn't checked against the hook formula.
- The web client lost `studioApi.projects/run/stop` (calls to `/api/studio/*`, which never existed).

### Tests updated to the intended behaviour
- Tags over 500 characters are **trimmed**, not refused.
- Spec 10 frozen-block edits (D3) are flagged only by the strict check, not at posting. This follows the owner's "more flexible instead of rigid" request.
- Series defaults adapt the chapter tag to each chapter.

### Merged videos get their own thumbnail (2026-10-11)
- A merged video (chapters a–b) has no panels of its own. Its thumbnail designs are built from the **panels of the chapters inside it**, each ranked with that chapter's descriptions and face check. Panel ids are tagged `ch31:p004` and so on.
- The badge shows the range: **"CH 32-33"**, or "CH. 32-33" on the chapter card.
- Before this fix, the thumbnail designer found no panels for a merged video. The build then copied the first chapter's thumbnail, so every merged video said "CH 32" or similar.
- That copy is gone. If no design can be made, Activity says so and you pick one in 🖼 Thumbnails.

### Blurred band on a cover thumbnail: face-check boxes in the wrong order (2026-10-11)
- **What you saw:** on The Dark Mage's Return to Enlistment 104-108, the cover designs had a blurred vertical band over the right side, and the title logo was cut off at the bottom.
- **Why:**
  - The face check asks the vision model where the faces, speech bubbles and logos are. For this one cover it answered in its own [top, left, bottom, right] order, not the [left, top, right, bottom] the prompt asked for.
  - Read the wrong way, the logo's box became a tall strip over the art. The studio erased that strip as if it were a watermark, which left the blur, and kept the real logo.
  - The face box landed on the cat, which threw off the crop.
- **Fix:**
  - The face check now asks for boxes in the model's native order (`box_2d`, [ymin, xmin, ymax, xmax], 0–1000) and converts them, so the order can't be misread.
  - Older saved answers that look swapped are re-checked once, automatically, the next time that video's thumbnails are made.
  - Only small marks (≤6% of the cover: watermarks, credit tags) are ever erased. A bigger box is left alone, so a wrong box can't smear the art again.

### Making a chapter again after its folder was removed (2026-10-11)
- In Library → a series → Chapters, a chapter marked **"Made · folder removed"** now has a **Make again** button (~$0.50).
- It goes through autopilot like **Make**: budget and spend cap apply, and it joins the line.
- It's offered only when the folder is really gone. If the chapter still has its folder, open it instead.

### Source fallback: how it finds a backup (2026-10-11)
When the main site fails for a chapter (error, block, or no pages), the scraper tries, in order:
1. The series' **saved backup sources** on other sites, skipping MangaDex.
2. **MGeko, found by title.** It tries the series' known slugs, then the same with the apostrophe fixed ("the-extra-s-…" → "the-extras-…"), then MGeko's search.
   - A search result is used only if it's the same title, give or take a short tag MGeko adds ("-mg1", "-gjkuy", "o5dr-"). A different series is never taken.
   - On success it's saved as a backup for next time.

Other details:
- Each attempt starts with an empty page folder, so two sources' pages never mix.
- **MangaDex isn't used.** Its pages are a JavaScript app the scraper can't read, so every MangaDex backup sat at "error". Older MangaDex entries are left in place but skipped.
- **Series with no MGeko copy under the same title** (checked 2026-10-11): The Stellar Swordmaster, The Regressed Mercenary Has a Plan (on MGeko as "…Mercenary's Machinations"), I Am the Fated Villain, Too Many Heroes for the Demon Lord.
  - These have no automatic backup.
  - Paste a backup link on the series in the Tracker to add one.
- `POST /api/watchlist/auto_mirrors` looks up backups for every series. Adding a series by link does it for that series.

## E21. Merged videos: merge, add to a merge, unmerge, full SEO (2026-10-12)
- **Merge:** tick chapters (All chapters, or the Posting schedule) → 🎞️ Merge.
- **Add to a merge:** tick a merged video plus the chapter(s) right next to it, or two merged videos that touch, and merge again.
  - You get one merged video covering the whole span; its chapter markers are kept.
  - The pieces must be one unbroken run. A gap ("missing ch.X") or an overlap is refused with a message.
- **Unmerge:** on the Posting schedule, tick a merged video → ↩ Unmerge.
  - Each piece goes back exactly as it was before the merge (review status and place on the schedule).
  - The merged video is moved aside (`_unmerged_…`), kept, not deleted.
  - A merged video that was already posted can't be unmerged (its chapters would go out twice).
  - Merges made before 2026-10-12 are restored from the files (best effort).
  - Paused series (2026-12-13): unmerging or deleting a merged video of a series paused in the Library puts its chapters back in review only. They are not put back on the posting queue and their videos are not fetched from Drive. Auto-append makes no merges for a paused series.
  - A chapter deleted while its video is being fetched back from Drive stays deleted (the download no longer recreates its folder).
- **SEO for merged videos:** once the series has a locked hook, a merged video gets the same package as a chapter:
  - title: "[a-b] {hook} — {Series} | Flamingo Recap"; if over 100 characters, the suffix goes first, then the series name;
  - tags: "{series} chapter a-b", "{series} chapters a to b", plus one tag per chapter;
  - description line 1: "{Series} Chapters a-b recap (English)", with the chapter timestamps;
  - the real playlist id and the first comment.
- **Without a locked hook:** the default title is "[a-b] {Series} Chapters a-b | Flamingo Recap". No more "Full 1H | … | Manhwa Recap | Best Manhwa {Year}".
- **Chapter titles** (owner, 2026-10-12) are now "[N] {hook} — {Series}", without the " | Manhwa Recap" ending.
- **"Save as series defaults" on a merged video** now saves a pattern ("[{chapter}] …"), never the literal "32-33".
  - Before this fix it copied "[32-33] … Ch. 31" into Regressor ch.31.
  - `POST /api/publish/repair_titles` (dry run; `{"apply": true}` to write) puts each unposted chapter's own number back, fixes the series templates, and drops the old suffix.
- The tag rewriting for series defaults had literal backspace characters where `\b` was meant, so it never matched. Fixed.

## E22. Thumbnails, hooks, release wait, confirms (2026-10-12)
**One look per series.**
- A series' thumbnail look is filed under its tracker id, not the chapter's series text. That text varied: "the-extras-academy-survival-guide-6465" vs "the-extra-s-…", "fog-land" vs "fog-land-9299".
- At startup, older looks are folded into one, keeping the approved, newest one.
- When a video gets its thumbnail automatically, it uses the series' approved look. Without one, it uses the look most of the series' chapters already have.
- **Use for series** redraws every unposted video of that series in that look, merged videos included.
- `GET /api/thumbcopilot/consistency` lists, per series, the unposted videos that don't match.

**Hook suggestions.**
- The model is shown the hooks you've locked on other series, as the style to match.
- It writes 5 hooks of 35–60 characters, with concrete stakes and ONE CAPS word. Vague formulas ("Slain, But Reborn!") are banned.
- The 3 strongest are kept by a simple score: length, one power word, specific words, no filler.

**Release wait (paywall).**
- When the tracker checks a source, it records when each new chapter first appeared.
- Autopilot and Scheduled-for-processing wait **24 h for Asura** and **2 h for other sites** from that moment. The chapter shows "waiting for its free release — tries after …".
- Change the waits in Settings → Autopilot.
- Make / Make again by hand still works at once, with a warning if the wait hasn't passed.

**Confirms.**
- Cheap or undoable actions are one tap: back to review, back in line, approve, untick segments, hook ideas, pause autopilot.
- Spending, posting, deleting, stopping, merging, unmerging and locking a hook open a small dialog with **Cancel** and **Confirm**.
- This replaces the old "tap again within 4.5 s" button that changed its own label.

## E23. Edit another chapter while one renders (2026-10-13)
- A render is **bound to its own chapter**: the render, its clip workers and its export always see that chapter, whatever chapter you open meanwhile.
  - `server._bind_project` is a thread-local override honoured by `active_project_dir()` / `get_active_project_id()`.
  - The audio and descriptions paths follow the chapter in use (`_audio_dir()`, `_descriptions_path()`).
- **You can open and edit any other chapter** mid-render; boards are no longer "View only".
- **One render at a time still holds.** An edit's clip re-render on the other chapter waits for the running render, shown as "waits for the other chapter's render to finish". More edits join the same waiting job.
- **The render queue no longer switches your open chapter** when it starts the next render; it binds to that chapter instead.
- **⏸ / ▶ / ■ work on Approve → render** (2026-10-13 fix). The jobs bar only shows the buttons a job really honours.

## E24. Deleted tab — restore anything you delete (2026-10-14)
- **Delete no longer erases.** A chapter or merged video you delete moves to `projects/_trash/<id>__<time>`. It's listed in the **Deleted** tab (menu) with **↩ Restore** and **Delete forever**.
- **How long items stay:** 14 days, then they're emptied. If free disk space falls under 1.5 GB, the oldest go first.
- **Deleting a merged video releases its chapters** back to how they were (review status and schedule place). Restoring it takes them back inside it.
  - Before this, deleting one left its chapters hidden as "merged" into a video that no longer existed.
- **Automatic clean-up of POSTED chapters** (after their 14-day archive) still erases for good, to keep disk space.
- `POST /api/ranges/release_orphans` (dry run; `{"apply": true}`) frees chapters stuck as "merged" into a deleted merged video.

## E25. Never make the same chapter twice (2026-10-16)
- **One "made" register per tracker series** (`server._made_registry`) counts a chapter as made if it is:
  - a finished chapter folder, from ANY site (Asura, WEBTOON, a mirror, under any folder name);
  - a chapter inside a merged video;
  - a chapter in the Deleted bin;
  - one removed earlier (deleted, or cleaned up after posting);
  - anything autopilot made.
- **Autopilot and Scheduled-for-processing skip every one of these.** A make that failed part-way is NOT counted, so it is still retried.
- **Any manual make** of a chapter in the register is refused with where it is ("in Deleted — restore it there", "inside the merged video …", "made (…)"). A version (v2), a fresh redo of the same folder, or **Make again** are deliberate and allowed.
- **Why:**
  - Before this, autopilot only knew existing folders plus its own record. A chapter made by hand and later deleted or cleaned up looked "not made".
  - The make button only checked "is this exact link being made right now".
  - Regressor ch.33 was made from Asura, deleted, and a second copy made from the MGeko mirror took its place.

## E26. Final media diagnostics and exact export identity (development, 2026-10-18)

Implemented on `dev/flamingo-m1-media-qa`, not deployed. `audio_paths.py` shares
standard beat, explicit filename and nested slice resolution between chapter QA,
timeline validation and both renderers. External absolute audio files receive a
safe staged asset name; missing renderer audio is refused rather than skipped.
Chapter QA now decodes expected narration instead of inferring silence from size.

`review_ui/media_audio.py` streams decoded PCM into 20 ms energy/spectral measures.
`media_qa.py` records `exports/_qa/<name>.manifest.json` at export completion, after
BGM/loudness/speed. It freezes selected-segment/card timing, actual clip lengths,
voice paths, speed, source/renderer hashes and final SHA256. Ranges get their own
manifest with constituent offsets. Replacing source audio, text, offsets, panels,
renderer inputs or final bytes invalidates report freshness. Cleaned derived
clips do not by themselves stale a valid report.

Inspection probes and fully decodes final video/audio, checks duration against the
delivered schedule, examines source activity/silence/clipping and scheduled voice
overlaps/gaps, and compares expected voice spectra with delivered audio. BGM energy
alone is not evidence that narration exists. Spectral similarity is NOT word
recognition: it cannot prove story accuracy, pronunciation or complete spoken
words. Thresholds remain uncalibrated; measure false positives/negatives on real
Flamingo videos before relying on enforcement. Clipping checks use resampled,
mono decoded audio; they are diagnostics, not a true-peak mastering analysis.

`GET /api/media-qa` reads status; `POST /api/media-qa` starts one offline inspection
without changing media. Background analysis is serialized. New regular/range
exports start diagnostic analysis; legacy exports without render evidence remain
incomplete instead of guessing their speed or cards. There is no automatic trim,
revoice, API call, approval or publication. Reports are versioned and atomically
written. Do not commit reports or source media from projects/.

The existing Video and Issues tabs show results; Video findings can seek the
player to affected timestamps. Human export review records an additional media
identity. Existing legacy cut approval behavior is preserved by default; a changed
media identity is advisory until the new policy is explicitly authorized.

**`MEDIA_QA_ENFORCE` defaults to `0`.** Only exact `1` enables the new readiness
blockers for preparation, direct upload eligibility, social publishing, worker
rechecks and scheduled-queue blockers. Locally tested enforcement refuses
failed/incomplete/stale reports and missing/mismatched human media approval before
an upload backend is called. No production setting was changed. Enabling this
requires owner-approved real-media calibration and a separately approved release.
Rollback: revert the isolated M1 change, preserve additive manifests/reports and
existing originals; do not mark failures passed to bypass a block.

Regression evidence: generated silent/voiced/mixed/corrupt media, missing files,
legitimate pauses, overlapping stems, clipped source, speed/card mapping, omitted
segments, range joins, content mutation, final server export and readiness paths.
The F8 test leak was fixed using monkeypatch so chapter-media and render-bound
pytest tests can share a process. No real recap MP4 or semantic speech evaluation
has been verified by these tests.

## E27. Ordered source dialogue and truthful critique (development, 2026-10-18)

`panel_stats.attach_bubble_dialogue` now gathers transfers before combining them
in original panel/line order. It transfers structured lines as well as flat OCR,
preserving original speaker/basis and `source_panel_id` / `source_line_id`.
Repeated calls restore the original in-memory evidence, avoiding duplicates.
Legacy or unmatched flat OCR remains explicitly untyped/unknown rather than
inheriting the art panel's speaker. Source descriptions on disk are untouched.

A bubble without a safe, eligible art target on its own page is an explicit
orphan. `narrate.LAST_SOURCE_REVIEW` is saved as `source_review.json`, exposed via
`/api/source-review` and shown in Issues; the free validator raises an OCR finding.
This does NOT guess a cross-page speaker/image or promise the orphan was narrated.
All-text/no-eligible-art input stops before a model call. Script, beat, matched
shot and segment records carry `source_line_refs` with relation
`available_evidence`; these references are not a semantic coverage verdict.

Narrative critique requires a valid JSON issue array and valid unit/type/problem/
fix records. Malformed or partially invalid replies are incomplete, not clean.
The three-unit revision cap and usage-cap exception propagation remain intact.
Revisions receive the same Bible/opening context as the initial draft. The critic
receives complete supplied description/text evidence instead of the old 110/60
character excerpts; future token usage can rise, but no extra critique calls are
added and existing usage gates remain in force.

`critique.json` now records response validity, units submitted (not a claim that a
model truly checked every fact), attempts and unresolved issues. Rewritten
narrative issues remain `rewritten_unverified` without a paid second review.
Final outcome is clean, needs_review or incomplete; an unavailable critic and an
empty successful issue array are distinct. Existing direct-speech contract checks
still run after revision. Issues displays incomplete/legacy results without
claiming zero unknown defects. Human creative approval remains authoritative.

M2 is offline/Ready for Review on a separate stacked branch; no runtime defaults,
voice settings, production data or paid artifacts were changed. Rollback is an
isolated code revert; additive source/critique metadata stays readable by older
consumers. Real-media/source narrative accuracy remains unverified.

## E28. Content-aware generation caches and recoverable reruns (development, 2026-10-18)

F6 is repaired for newly generated artifacts. Descriptions record image SHA-256,
engine/model, effective Bible-aware prompt hash and generation/parser code identity.
`--merge` only reuses verified current successful records. Before submitting any
requests it checks existing selected records; changed or legacy-unverifiable ones
stop with `descriptions.json.cache.json` and explicit rerun guidance. A normal
new artifact can still be generated through the usual usage gates. No automatic
paid cache refresh occurs. An explicit standalone `--force-rerun` preserves the
previous JSON as `.previous-<uuid>.json`. Failed refreshes cannot silently reuse
good-looking descriptions of different pixels. Usage-cap partial saves merge with
existing records instead of truncating the paid cache.

Ingest writes `script.cache.json` with exact script/provenance output hashes plus
source evidence/image bytes, Bible, effective direct-speech choice, model, opening
and relevant generation code. `voice.cache.json` records speakable beat text and
silent intent, non-secret pinned provider/model/voice/style, synthesis code and
completed beat-file hashes. A cache is current, stale, edited, incomplete or unknown.
Existing stale/edited/unknown work stops at that generation stage with a visible
job error; it is not overwritten or silently re-generated. Valid caches are reused
without extra generation calls. Partial completed voice progress is recorded after
each completed future. The global content-keyed TTS cache and spending gates remain.
API credentials are excluded from all new generation identities.

Explicit step reruns now move their cleared derived files into
`_revisions/<timestamp-uuid>/` with `index.json`, preserving scripts, edits,
approvals, audio/slices, voice pin/manifests and clips. Exports are never moved.
Fresh ingest uses the same archive path. Download/split runs in
`.source-staging-*`; failed work leaves the previous active source alone. When a
successful staged source differs, the original pages/crops are moved to an indexed
`_revisions/source-<uuid>/` archive before replacement. Unchanged trees retain
original files. Partial filesystem failures leave recoverable archive/staging
state; promotion is not a transaction across both directories. Do not delete these
archives or staging directories automatically. Restore indexed relative paths
only after stopping jobs; no production restore/migration was performed.

`GET /api/source-coverage?project=...` is a free read-only scan of current source
and script provenance. It flags eligible OCR lines/artwork descriptions with no
matching spoken provenance link, including changed source text and legacy missing
links. Silent scenes do not count as spoken coverage. SFX and non-story cards are
excluded using existing source classification. Issues shows expandable candidates.
**All results retain semantic_coverage=not_assessed.** Linked evidence is not proof
that the narration conveys it; unlinked evidence may be intentionally omitted or
missing a historical reference. Independently edited plain/structured scripts get
an explicit discrepancy. Missing/malformed evidence is incomplete, never clean.

M3 cache/linkage work is Ready for Review; the milestone remains In Progress.
Semantic coverage evaluation and an explicit reviewed legacy-adoption workflow
remain unbuilt. In particular, legacy artifacts currently require review and an
explicit targeted rerun before reuse in ingest; do not roll this conservative
behavior into production without evaluating that migration experience. No global
voice/speed settings, publication policy or production artifacts were changed.
Rollback is an isolated code revert with additive metadata/archives preserved.

M3 regression hardening: a description batch now saves completed records and
explicit per-panel failures even when a worker encounters an unreadable image.
The saved freshness report recalculates retained records against current source
bytes, so a capped forced refresh cannot label old pixels current merely because
an old record has ok=true. Incomplete batches exit nonzero after preservation;
ingest stops before narration/voice. Usage-cap propagation remains unchanged.
Source-promotion disk-failure tests verify the old trees, partial index and pending
new source remain recoverable; no new automatic repair or regeneration is added.

## E29. TV-production intelligence architecture plan (not implemented, 2026-10-18)

See `docs/FLAMINGO_STUDIO_VISION.md`, the original eight-milestone roadmap and
`docs/FLAMINGO_INTELLIGENCE_DESIGN.md`. The new design extends existing Bible,
series pack, source/OCR/script/storyboard/QA and SEO/thumbnail contracts. It keeps
market observations/theories separate from canon, defines one versioned episode
projection consumed throughout production, and proposes selective dependency
invalidation and distinct evidence-backed packaging promises.

The detailed sequence begins with read-only, fixture-tested identity/projection
work, then dependency previews and evidence import; broad live adapters require
separate approval/access/cost verification. No Investigator service, additional
canon database, source integration or intelligence UI was added by this plan.
Current source tiers/line references and model rubric scores are not semantic
coverage or performance proof. Keep existing locked-series-hook/owner decisions.

M1/M2 and M3.1–M3.4 offline work is Ready for Review. Legacy adoption, semantic
coverage and real-media calibration remain incomplete pending the reviewed
artifacts/evidence/decisions recorded in the roadmap. New publication enforcement
stays off. The next independent repair/prototype is Unicode-safe identity lookup
and read-only Series/Episode projection fixtures; never re-key historical canon
or adopt unverified caches implicitly. Source/app access findings and the missing
resource video are documented in the design, not disguised as integrations.

## E30. Isolated Chapter 34 staging preparation (historical preparation snapshot, 2026-10-18)

`deploy/staging/prepare.py` prepares a committed feature snapshot with separate
SQLite/project/media/HOME storage and private auth. It can build without launching;
launch requires explicit owner approval. See `deploy/staging/README.md` and
`docs/FLAMINGO_CH34_STAGING_TEST.md` for exact commands, proposed resources and
stage evidence. The profile blocks paid Python network calls and real publishing,
accounts and automatic jobs; no provider credentials are inherited. Next refuses
any staging backend except the explicit loopback address and requires auth.
This is an application boundary, not an OS network sandbox. Its paid processing
profile and labeled queue simulation are not implemented. This offline profile has not processed Chapter 34; do not present regression fixtures as its outputs. The later owner-authorized main release and cancelled distinct production test are recorded in E31.


## E31. Production verification and QA/deletion safety (October 18, 2026)

M1/M2/safe-M3 code is deployed at `48a1eff` through the existing automatic Railway/Vercel flow. Media QA remains diagnostic; real calibration, semantic coverage and reviewed legacy adoption remain incomplete. See `docs/FLAMINGO_PRODUCTION_VERIFICATION.md` for exact deployment IDs, fresh test results, preserved original Chapter34 counts and missing verification.

A late media-QA inspector, error recorder or range-manifest capture could recreate project/export ancestors after Delete/Unmerge moved the project away, blocking Restore with a conflict. The feature-branch repair allows `_save` to create only `exports/_qa` under an existing export directory, and discards late writes if the directory disappears during saving. It never recreates the deleted project. A deterministic real-media regression fails before the repair and passes after, including restoring the original identity. This repair is deployed at88920f3 through PR8; deterministic regression and the final combined suite pass.

Bible integration tests now use temporary canonical storage and the existing corrected cast; the review suite uses its own project fixture. These do not alter production canon. Combined candidate tests:215passed;26script suites/756checks pass; TypeScript/Next build pass.

The owner approved an exception for four verified historical Waiting labels, preserving all records. PR8 merged once at88920f3; Railway/Vercel are successful, live workers/processing queues empty and Railway alerts cleared. Nine protected job files,153Chapter34files and3queue/settings files retain hashes across deployment. The distinct upd-1018 test remains cancelled with21pages/93panels/93descriptions and estimated$0.41; no TTS/export, monitor paused. Its partial folder lacks project.json and the existing listing loses cancelled ingest visibility on restart: unknown chapter is a display defect, not evidence of missing files. Repair it offline without resuming the job.

Normal finalize invokes `_after_export`, which prepares metadata, starts QA and copies to Drive when configured. The connected Drive path can remove copied clips. A no-upload test must avoid this automatic path using an independently verified alternative; do not silently change account settings or assume rendering has no upload side effect.

## E32. Ops database and backup persistence (October 18, 2026)

Production mounts `/app/data`, but ops configuration originally recognized
`/data` and otherwise wrote SQLite/backups under the container's `review_ui/data`.
The repair adds a verified copy and startup-only symlink to
`/app/data/studio-ops`; project/media/job paths are unchanged. Existing studios
require a prepared copy before deployment; originals are retained and conflicts
fail closed. The default helper action copies only, with `--activate` reserved
for the entrypoint before uvicorn starts. See
[the persistence runbook](../docs/FLAMINGO_PERSISTENCE_RUNBOOK.md).

Live preparation preserved the current 72-row project database and existing
backups; nine protected job record files retained their hashes. The earlier
empty pre-migration snapshot does not represent the populated live database.
A fresh 21.08 GB Railway volume backup is listed at October 18, 14:38 Eastern;
no automatic volume-backup schedule is configured. Preparation is not activation
or a production release. See the latest verification report and memory for the
current gate/deployment outcome. Semantic coverage, legacy adoption and real-media
calibration remain incomplete; enforcement stays diagnostic/off.


E32 release result: PR8 at88920f3 activated review_ui/data → /app/data/studio-ops. Both live SQLite and the fresh persistent startup backup contain72projects, integrityok/FK0; isolated backup restore passes with the same populatedSHA. All protected hashes survive. Full-volume restore drill remains unperformed and volume backup scheduling unconfigured. See the verification report for exact deployment identities and bounded smoke-test results.


## E33. Cancelled partial-chapter visibility after restart (review branch, October 18)

An ingest stopped before project.json was saved retained its pages/descriptions/job record, but disappeared from Chapter/Library after server memory reset. `_ingest_by_project` now reads the existing durable history reader for chapter context. Disk-only records require an existing project folder; live records override their disk copy; typed/render-prefixed records remain excluded. The read does not insert into INGEST, recover/resume jobs, synthesize metadata or recreate deleted projects. Chapter detail includes cancelled state; its card says Stopped by you and the existing action whitelists offer no cancelled-job Resume.

Nine new API/identity/preservation regressions include repeated empty-memory reads, a partial folder with no project.json, original/variant separation, latest history and live precedence, missing directories, worker types and broken JSON. The principal case guards enqueue/recovery/persistence and compares all fixture bytes+mtimes, including4historical Waiting records/shadows and the stopped ingest. Pre-fix3fail/6pass; post-fix9pass plus6startup-scope cases. Combined245pytest/189script checks/tsc/build pass. This fix is review-only; production remains88920f3, Chapter34stopped and the4jobs untouched. See docs/FLAMINGO_CURRENT_STATUS.md for the overall inventory.


## E34 — AAC assembly and explicit live QA projects (October18,2026)
Chapter export and standalone rendering use media_concat.concatenate: encoded pictures are copied, each shot soundtrack is decoded to its exact video-frame span, and the final AAC track is encoded once. This prevents repeated encoder priming/padding at every boundary. Inputs remain intact and output replacement is atomic; errors preserve the prior completed file. QA identity includes assembly code.
The project-local .flamingo-qa-only marker is fail-closed by existence. Create it before a dedicated live QA ingest. It blocks approval for scheduling, publishing eligibility even with diagnostic enforcement off, posting-queue admission and both Drive worker paths. It does not alter production account settings or other projects. The chapter page visibly labels QA-only episodes. Markers are operational private data, never committed. Excluded credits/fragments no longer demand missing descriptions; included non-story panels and unexplained missing art/bubble descriptions remain reportable.


## E35 — interpreting the October 18 live QA evidence

The marked _34-liveqa-1018 project completed generation/rendering and passes fresh signal QA. Actual MP4 duration is 703.700 seconds (11:43), while the current UI reports the raw included storyboard duration (12:47). Two G0 missing-audio messages refer to excluded placeholder slots 39/79, not missing delivered voices; 78 included clips are present. A thin 437×69 hatching border was wrongly classified as art and is visibly included: this is a real source-selection defect. A technical pass does not certify an episode's structure, name consistency, pronunciation or thumbnail promise.

Inherited series templates can retain prior chapter text/timestamps/tags. For this QA export only, saved the automatic payload, wrote a Chapter 34 rescue/barrier summary and specific tags, selected private/no targets/no publish time, and corrected the cover badge to CH 34. Global defaults remain untouched. Normal render-queue KEEP_FINISHED retention can prune old history when a QA job finishes; the audit restored the exact old queue and archived the new completed QA row under its own owner_review directory. Preserve this incident as a regression requirement. No new publish approval or upload is implied by the preview.


## E36 — preserved source-linked editorial revisions and 1.15×

Owner, October18: normal future exports use1.15×. The existing live settings API saved only export_speed; no restart or account/schedule change. Feature code adds1.15 to Settings, updates the fresh default and makes omitted-speed manual exports use the saved value; these source changes remain reviewable, not deployed.

Owner follow-up: the5:50 cut is too condensed. Its pinned Charon/ restrained dramatic style differs from the saved Charon/ Energetic recap host default; keep_voice=true preserved that difference. Future editorial versions must verify both voice AND style, protect reaction/explanation beats and derive final duration from actual narration at1.15×. A further expanded MP4 has not yet been made.

editorial_cut.plan accepts reviewed unique sentence prefixes and replacements, chapter-local alias mapping and forbidden source panels. It preserves source order, rejects ambiguous/sliced/excluded/escaped inputs, and marks changed speech. materialize requires a separate project, matching verified speech text and actual decoded audio durations; it preserves source references and rebuilds a contiguous timeline. It performs no network or writes. Operational cloning/recording occurs only in an explicitly marked new QA project, with parent hashes, lineage receipts and retained exports. Do not invent generation-cache attestations for manual edits.

The Chapter34revision reused36voice files and recorded6changed lines. The first per-shot review caught an adjacent same-image hold; a shorter handoff re-rendered only1clip, retaining41. Final837words/42shots/5:50, fresh mediaQA passes, free rules0findings, no delivered shot over12s. The parentQA418files and original153/job9hashes remain intact. Direct board rendering avoids the separate renderqueue's historical retention side effect; never bypass an active-work lock. Full visual/transcription review is not a substitute for direct audible pronunciation/performance review or semantic calibration.

## E37 — source-preserving orientation and framing review (feature branch)

panel_framing is the shared geometry/orientation contract. Measure actual files; EXIF normalization precedes explicit rotation_deg (0/90/180/270 clockwise), followed by crop_bbox_norm in oriented coordinates. Native aspect ratio never automatically rotates or stretches artwork. The current Next board shows measured dimensions/framing findings and reversible turns. The mutation requires a named project and uses the existing project binding, snapshot/undo and clip invalidation; it never revoices or starts a render. Reset picture-specific crop/focus/rotation on both panel-swap paths. Turning resets the previous crop; its prior state remains in undo/edit history, and the original asset stays unchanged.

Preview/full-segment images, staged HyperFrames assets and fast-render pixels use the same transform. Turn-specific asset names prevent shared-asset collisions, preview keys follow framing/source changes, mediaQA identities include rotation/framing code, and renderer epoch4 prevents silently reusing old-looking clips after release. Existing pre-render validation carries advisory F1 landscape-to-portrait crop, F2 narrow-card and F3 tall-scroll review findings; F4 invalid turns fail with a picture-specific message. Warnings are not a semantic orientation classifier or a new publishing quality threshold. Review the source and shot beginning/middle/end, subject visibility, action direction and text before approving a turn. No deployment or live chapter rotation is implied by this source change.

## E38 — released fuller energetic Chapter34 owner-review cut

PR12/13 are now merged and deployed on both services at c478007; E36/E37's feature-only statements above describe their earlier checkpoint. Fresh245Python tests, focused scripts, TypeScript/build, rotated full-frame render comparison, restore/idle/preservation gates passed. Export defaults/UI/manual omission resolve1.15. Named-project orientation controls are live in the current Next board.

The new marked QA sibling _34-liveqa-1018-edit2 has1,377words/62shots. Use the project-bound renderqueue request keep_voice=false to apply the saved Charon/energetic default; the normal all-or-nothing revoice records all62 lines before rebuilding timing. Do not use unbound global-active storyboard approval when another chapter may be open. The final6:53.77MP4 contains the1.15× speed; browser1× playback is correct. The board's7:49 remains raw schedule time and needs a delivered-runtime display fix. Source-linked lineage and explicit90°clockwise bird turns are private to this new project; originals and earlier versions remain unchanged.

Fresh final-mediaQA has zero findings/full decode pass. Review includes62MP4midpoints,22shot start/middle/end checks, intro/outro, actual thumbnail, full cached offline ASR and live40-second playback. Technical checks do not certify direct audible performance, names' pronunciation or semantic story completeness. No second speed-up or silent semantic enforcement was introduced.27framing advisories remain visible; narrow cards and generic scroll direction still limit creative quality.

Automatic packaging again inherited old series-template32–33 content/internal variant text despite project.chapter34. Preserve that evidence, correct only the new export's story-grounded title/description/tags/private/no targets/no time and cleanCH34thumbnail; do not rewrite global defaults or older chapters. QA guards block Drive/publish paths; actual approval probe403. Any duplicate-title advisory between preserved QA siblings is not permission to delete a version or invent a different episode number.

The40-row renderqueue history cap again removed an unrelated old completed row. After proving no active work and no changes to remaining old rows, archived post-test queue and new completion in owner_review, then restored exact pre-test bytes. This preserves unrelated history and the new durable job/export, but needs an offline regression-backed QA-retention repair. Independent retained MP4/QA/thumbnail/metadata copies live outside ordinary export cleanup. Final9job/153original/418parent/289edit1/3state hashes exact; fourWaiting/cancelledChapter34 untouched. Full evidence and outstanding research/quality boundaries: docs/FLAMINGO_CH34_FULLER_REVIEW.md.

## E39 — automatic orientation and subject framing

`auto_framing.py` asks one vision question per used panel (subject box without balloons/captions/SFX/gutters) and, for tall panels without translated lettering, a two-order three-copy comparison for sideways art. Answers are cached per image in `<project>/auto_framing_cache.json`. New ingests run it inside `shot_planner.plan_shots` after close-up planning; existing chapters use the board's **Auto-frame** button (`POST /api/storyboard/auto_framing`, named project, refused while that chapter renders, one Undo). Only default full-panel framing is replaced; planner close-ups, composition downgrades, reviewer crops and manual turns stay. Turns are suggestions (F5, *Apply suggested turn*) unless `AUTO_TURN=apply` (F6, `rotation_source: auto`). `build_segments` carries `rotation_deg`/`rotation_source`/`rotation_reason`/`rotation_suggestion`; a suggestion alone never invalidates a clip. Measured on Chapter 34: subject crops mean IoU 0.68 vs reviewer (0.49 whole panel); turns 1/2 found, 0 false in the used panels. Details, settings and cost: docs/FLAMINGO_AUTO_FRAMING.md.

## E40 — audit branch `feat/audit-fixes-20261113` (2026-11-13/14, not deployed)

Full account: `docs/AUDIT_2026-11-13.md`; switches: `docs/CONFIG.md`; operator steps: `docs/RUNBOOK.md`. In one place, how the new pieces work:

- **Spend (`usage.py`)** — every paid call holds money before it runs and settles into confirmed / estimated / uncertain; all of them and the holds count against the daily cap. `usage.recover()` runs at server start.
- **Release verdict (`release_gate.py`)** — per export: blocked / unknown / review / clear, from evidence tied to the export (spoken lines, render manifest, exported bytes; per-export records for compilations). Off unless `RELEASE_GATE` is set.
- **Uploads (`upload_post.py`, `server._run_publish_job`)** — attempts are recorded before sending and reconciled with Upload-Post before anything is sent again.
- **Packaging lock (`server.save_publish`)** — signed-off videos keep their details, channels and thumbnail; history in `packaging_revisions.jsonl`.
- **Cumulative releases (`auto_append.py`, `server.api_range_build`)** — the last posted video plus the new chapters; one build per release; a signed-off release is never rebuilt over.
- **Chapter workers (`INGEST_WORKERS`)**, **channel registry (`channels.py`)**, **release calendar (`release_calendar.py`)**, **storage retention (`retention.py`)**.


## E-hand. A chapter written by hand: only the voice is paid (2026-11-18) — `review_ui/hand_made.py`

Owner: "can't you handle everything so the only thing we need to pay for is voice?"

- **What it replaces.** Describe (about 25 cents), script (about 20), framing (about 19), the check of the
  cuts (about 3) and packaging (about 8). The voice (about 12 to 15 cents) stays.
- **How.** `POST /api/hand/prepare {"url", "variant"}` downloads and cuts the chapter with no paid check
  (`splitlab.split_into(vision=False)`). `GET /api/hand/<chapter>` lists the panels and carries the written
  guide (`hand_made.GUIDE`). `POST /api/hand/<chapter>` takes what each panel shows and says, the spoken
  lines (each on one panel, in playing order), optional subject boxes and an optional packaging answer.
  It is validated as a whole; a fault refuses it and nothing is saved. A good one is saved as `hand.json`
  in the chapter folder and a normal chapter job is queued.
- **In the pipeline** (`ingest.run_ingest`, `hand = hand_made.load(proj)`): nothing is downloaded or cut
  again (the panels must be the files the script was written about), descriptions and script are written
  from `hand.json`, one line is one shot on the panel it names (no matcher), subject boxes are placed in
  auto framing's own cache so its rules position the shot, and the packaging answer is used in place of
  the model call.
- **The lock.** `usage.gate` raises `usage.VoiceOnly` for any paid call that is not voice and is labelled
  with a chapter that has a `hand.json` (`usage.voice_only`). It is not a spend pause: the step that asked
  takes its free path. A `hand.json` that cannot be read fails the chapter; it never falls back to the paid steps.
- **The writing brief** (owner, 2026-11-18: the first one read as a caption per picture, "This is supposed
  to be a story with world building"). `GET /api/hand/<chapter>` also carries `writing`: `how` (one story,
  past tense, world from the notes only, 2-3 quoted lines, silent pictures allowed), `contract` (built by
  `narrate.build_prompt` itself with this series' bible and opening rule, minus the model's panel list and
  output format, so the two can never drift), `world` and `research` from the series bible, and
  `story_so_far` (the end of `<series>_<chapter-1>/script.txt`). `hand_made.writing_brief`, `previous_script`.
- **Undo.** `DELETE /api/hand/<chapter>` (the hand-over moves to `_revisions`); the chapter's next run uses the paid steps.
- **Not covered.** The writer is not part of the studio: nothing is made unless someone (or an agent session) writes it.

## E-monitor. New-chapter check (2026-11-18) — `review_ui/chapter_monitor.py`

- Its own thread, every `every_minutes` (default 30, 10 to 720), counted on the clock from the start of the
  last pass and saved in `projects/_monitor.json`. Before this the sources were read every 6 hours from
  inside the autopilot tick, counted from a value in memory.
- One Activity line per new chapter, per series that could not be read 3 checks in a row, and when it answers again.
- The scheduler restarts the thread if it stops (`_monitor_watchdog`) and says so.
- `GET /api/monitor` (state, last pass, next pass, late, failing series, chapters found and not made),
  `POST /api/monitor {"enabled", "every_minutes"}`, `POST /api/monitor/run`. Home shows the same.
- Free: one series page per series per pass (two when the main source cannot be read and a backup is asked).
