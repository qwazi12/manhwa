# Recap Studio — CONFIG

What the studio runs, when, and every setting that changes its behaviour. Kept in step with the code (global rule 33); if this file and the code disagree, the code is right and this file is a defect.

Last checked against the code: 2026-10-04, commit after 6c22a4f. Entries marked "Added 2026-11-13" were checked on the branch `feat/audit-fixes-20261113`; the rest of this file was not re-verified then (docs/AUDIT_2026-11-13.md lists known gaps).

## Posting without the review sheet (owner, 2026-12-15)
The owner retired the Posting Review sheet as the gate ("it's a bottleneck"); Claude keeps writing the scripts (autopilot engine `agent`). In its place:
- **Checks before every upload** (scheduled and Post now): the channel registry (`_channel_guard`: blocked series, right channel); one Claude read of the script (`posting_checks.py`, model `POST_CHECK_MODEL`, default `claude-haiku-5-5`, metered by `usage.gate`) that refuses copied text (the comic's dialogue read out word for word) and spoilers (events after the covered chapters, or a title/description that gives the ending away). The answer is kept per video in `<project>/_post_checks.json` and reused until the script, title or description changes. A check that can't run now (API, cap, bad answer) leaves the video queued and retries next pass; a refusal or missing narration fails it into Errors with the reason. `POST_SCRIPT_CHECK_OFF=1` skips the Claude read. The AI label is sent on every upload (`containsSyntheticMedia=true` in `upload_post.py`), whatever the video's setting.
- **One post per channel per slot**: with the sheet gate off, each posting time posts once to each channel (Flamingo and Heron both), still at most `per_channel_per_day` per channel. Recorded as `slots_done[day]["HH:MM|<target>"]`.
- **Hold window**: settings `schedule.upload_lead_min` (when the upload starts before the slot) and `schedule.upload_min_lead_min` (45-lead; the least time a video sits Scheduled/private on YouTube before going public). **⏹ Stop** on a posted card (Posting schedule) or `POST /api/posting/stop {project, name}` makes the video private with its publish time cleared via Upload-Post (`/uploadposts/posts/edit`), then reads YouTube back; it says so if YouTube still shows it scheduled, and never touches a video already public.
- **Daily summary**: after `DAILY_SUMMARY_HOUR` (default 23) ET, one event lists what posted to each channel, what was refused and why, and what was stopped; kept 30 days in `_daily_summary.json`; `GET /api/posting/daily[?day=YYYY-MM-DD]`.
- Turning the sheet gate off is `POST /api/sheet_gate {"on": false}`; undo with `{"on": true}`.
- **Auto-approve (2026-12-17)**: the sheet's Approve was the only thing that moved a rendered video from Video review into the posting queue, so with the gate off every slot skipped ("the queue is empty", 2026-12-16). Scheduler step `auto approve` (`_auto_approve_pass`, choice in `auto_approve.py`), before `posting`: while the gate is off and the schedule is on, each finished video (Watch the video, or approved without a queue row) is approved the Approve-button way (`api_review_save`, same refusals: restricted, belongs in a merge, merge built before a chapter changed) and so joins the queue; the checks before upload and the hold window still apply. Never: paused series, a channel-registry refusal, a video sent back, a shorter video whose chapters a longer waiting one holds (the longer posts), the older of two videos of the same chapters. `AUTO_APPROVE_OFF=1` stops it; `AUTO_APPROVE_PER_PASS` (10); `GET /api/posting/auto_approve` = dry run. Board checks (Check the board) are not touched.
- **Upload window and Upload-Post's YouTube limit (2026-12-23)**: every YouTube upload goes through Upload-Post's own Google project, whose daily upload allowance is shared by all its customers and resets at midnight Pacific (3 AM ET). On Dec 22 it was gone by late morning, so the 3 PM and 10 PM uploads failed, and a late retry went public at once, off its slot. Now each slot may upload from that reset (+5 min) on the day it goes live, not only `upload_lead_min` ahead, so the day's videos upload in the morning, each private with YouTube's publish time at its own HH:00 (`publish_queue.upload_opens`). An upload refused for that limit (`youtube_project_daily_upload_limit`) goes back in line instead of Errors (up to 3 times, `quota_retries`), and `_post_queue.json` `youtube_hold_until` stops YouTube uploads until the next reset, so no slot is spent on a sure failure (the schedule says it waits). Off: settings `schedule.upload_from_reset: false` or `UPLOAD_FROM_RESET=0`.
- **First merges and Drive restore (owner, 2026-12-16 "Fully automatic")**: a series with nothing posted gets its first merged video once `AUTO_FIRST_MERGE_MIN` (default 6) rendered chapters in a row are ready (auto-append then extends it as before). A finished merged video still waiting for a verdict whose file the server cleared after 7 days is fetched back from its Drive copy (`_auto_release_pass`, one per pass, after auto-append); the `auto approve` step above then queues it with its own rules. Paused and blocked series and any person's verdict are left alone. `GET /api/auto-release` is the dry run. Undo: `AUTO_RELEASE=0` (no Drive restore), `AUTO_FIRST_MERGE_MIN=0` (first merges by hand).

## Content rule update (owner, 2026-12-14): Naver originals → Heron only
- Channel registry (`<projects>/_channels.json`, `GET/PUT /api/channels`): `flamingo` (mk:youtube, default) and `heron` (recap:youtube, the 30 Naver series never posted on Flamingo, explicit). `blocked_series`: the 13 Naver series once posted on Flamingo (Fog Land, Too Many Heroes, Extra's Academy, Regressed Mercenary, Stellar Swordmaster, Doom Breaker, Regressor's Tale, ORV, Mount Hua, Murim Psychopath, Bountiful Harvest, Former Supreme, Dark Mage) — never posted on any channel, and they stay paused.
- Ids: a registry entry may use the Library id (fog-land) or the project series id (fog-land-9299); merged videos borrow a chapter's link to find the Library id.
- An explicit assignment beats the series' saved default targets, for chapters and merged videos. The upload refuses (job fails, "not posted: …") a blocked series or targets outside the assigned channel.
- Undo: restore `_channels.json.prev` or PUT a new registry; delete the file to go back to the single implicit channel.

## Content rule: no Naver WEBTOON originals (owner, 2026-12-13)

Flamingo Recap received 2 copyright strikes (Dec 2, C&C Revolution, Too Many Heroes for the Demon Lord; Dec 8, Haksan Publishing, A Regressor's Tale of Cultivation). Both cited comic.naver.com. A Regressor's Tale was sourced from Asura, so the Library source is not evidence: the original publisher is.

- No series whose original platform is Naver (comic.naver.com, Naver Series, a WEBTOON original) may be made or posted on any channel.
- Before a series is added: look up its original publisher (MangaUpdates "Original Publisher", or the official platform page) and record it. Unclear = treat as Naver until the owner decides.
- Not yet enforced in code: the Library's add-series path has no publisher field or check. Today the rule is kept by pausing the series (`POST /api/autopilot/series {"action":"pause"}`). A paused series stays off (code since 2026-12-13, branch fix/paused-series-guards): auto-append makes no merge of it (`GET /api/auto-append` shows "series paused by you"), and deleting or unmerging one of its merged videos puts its chapters back in review only, not on the posting queue and not fetched from Drive. A chapter deleted while its Drive copy downloads is not recreated. Undo: resume the series (`{"action":"resume"}`).
- The 2026-12-13 publisher table (61 series, 38 Naver) is in memory.md.

## Services

| Part | Where | Deploys |
|---|---|---|
| Backend (FastAPI, pipeline, scheduler) | Railway service `recap-studio`, volume at `/app/data` | every push to `main` (restarts the server; check running jobs first) |
| Frontend (Next.js, `manhwa-recap-v1/web`) | Vercel project `manhwa-studio`, Root Directory `manhwa-recap-v1/web`, framework Next.js | every push to `main` |
| Site | https://manhwa.nodepilot.dev (Basic Auth) | — |
| Classic pages | `/storyboard`, `/review` (forwarded to Railway) | with the backend |

## Flows

| Flow | Starts from | Steps |
|---|---|---|
| Chapter | paste box (Home/Library), autopilot, Library → Make | scrape → split → describe (+ image check, + cast research if the series has none) → narrate (+ script editor pass) → voice → match → crops → segments |
| Render | Chapter → **Render video** | re-voice if the studio voice changed → clips → export (−14 LUFS, speed) → Google Drive copy → free clips |
| Post | Chapter → Video → **Approve & schedule** (or Post now) | queue row → next free slot (schedule) or Post now → Upload-Post → YouTube confirms → Posted → archived 14 days later |
| Re-run a step | Chapter → step strip → ↻ Redo | clears that step and everything after it, re-queues the chapter |

## Schedules (all times America/New_York)

The scheduler checks every **10 minutes** (first check 60 s after boot); `AUTOPILOT_SCHEDULER=0` switches it off (local/dev).

| Step | When | What |
|---|---|---|
| budget | each check | resumes chapters paused by the daily spend cap once the day rolls over |
| archive | each check | archives posted chapters; deletes archived ones after 14 days unless **Keep** |
| posting | each check, when the schedule is **on** | at each set time (default 12:00, 18:00; live: 11:00, 19:00), posts the next scheduled video; at most N per channel per day (default 1); slots that passed before switching on are skipped that day |
| demand | weekly | YouTube recap demand per series (suggestions only) |
| new sources | each check | reads any series source never checked yet |
| SEO research | when SEO runs | per series, cached 7 days in `projects/_seo_web/`: a Google-grounded web search (official English title, other names people search, author/artist, platform, genres, keywords, graded sources) + a YouTube search for "<series> manhwa recap"; ≈ 2 Gemini calls per series a week + 200 YouTube quota units per SEO run. "Re-read the channel too" refreshes it |
| publish prep | each check | up to 5 chapters waiting for you that lack SEO (≈ $0.012 each, only with budget left) or a thumbnail (free) get them. New chapters get SEO when making finishes; new videos get a thumbnail, then the Drive copy, after the render |
| autopilot | each check, when **on** | makes the next chapter: first the top ready entry of your **Make next** list (Library), else round robin; N per day; re-reads every series source every 6 h |
| export cleanup | on export listing | deletes exports older than 7 days, except videos still scheduled to post |

Added 2026-11-13 (branch `feat/audit-fixes-20261113`):

| Step | When | What |
|---|---|---|
| source check | each check, every 6 hours, **whether or not autopilot is on** | reads every series page for new chapters (free) |
| account hold | after an AI-provider account failure (out of credits, bad key) | autopilot starts nothing for 30 minutes, says why, then tries one chapter; no chapter is struck for it |

Added 2026-11-21 (branch `feat/autopilot-agent-engine`) — autopilot engine:

| Setting (`projects/_autopilot.json` → `settings`) | Values | What it does |
|---|---|---|
| `engine` | `gemini` (default) · `agent` | `gemini`: each pick is the paid ingest, exactly as before. `agent`: each pick is downloaded and cut for free (the same as `POST /api/hand/prepare {url, variant: ""}`, same chapter id the paid path would use) and waits for a writer (a Claude Code session) to hand it over; only the voice is paid. Release wait, Make next, paused series, window and chapters a day are the same for both; an `agent` pick counts toward chapters a day. While one chapter is being cut, the next waits. Anything else is refused (400). |
| `agent_fallback_hours` | `0` (default = never) … `168` | with a value above 0, a pick that has waited longer than that for the writer (and that no writer has claimed or handed over) is handed to the paid Gemini ingest, one per check, under the same line / budget / site-cap rules as a normal start. Owner's question still open; off until decided. |

Set both with `POST /api/autopilot/settings {"engine": "agent"}` / `{"agent_fallback_hours": 12}`. **Undo:** `POST /api/autopilot/settings {"engine": "gemini"}`: autopilot ingests with Gemini again, and the picks still waiting for the writer that no writer claimed or handed over leave the ledger so Gemini picks them as usual (their cut panels stay; the paid ingest makes them again). Claimed or handed-over ones stay with the writer.

| Flow (engine `agent`) | Steps |
|---|---|
| Writer's chapter | autopilot pick → free download + cut (`hand_prep.json`, state `preparing` → `ready`) → listed in `GET /api/hand/queue` → writer claims it (`POST /api/hand/queue/claim`, optional, runs out after 2 h) → `GET /api/hand/<chapter>` (panels + brief) → `POST /api/hand/<chapter>` (hand-over) → voice + board job (the autopilot ledger entry follows this job) → **render queued by itself** (keep voice) → review / auto-append / posting as usual |

`GET /api/hand/queue` returns `waiting` (cut, no hand-over yet, oldest first; each with `chapter_id`, `series`, `chapter`, `prepared_at`, `waited_seconds`, `claim`, `picked_by`), `sent` (a hand-over was sent but no board was built — its job failed or was stopped), `preparing`, `failed` (prepare failed in the last 48 h), `next` (oldest unclaimed waiting chapter), `counts`. `GET /api/autopilot` → `engine`, and `agent`: `waiting_for_writer`, `oldest_wait_seconds`, `oldest`, `fallback`, `next_step`, `switch_back`.

Every hand-over (autopilot's or not) whose voice + board job ends **done** joins the render queue by itself in its own voice, with the checks of `POST /api/render-queue/add` (board finished, not inside a posted video, not busy; a skip is said in Activity). A failed, stopped or budget-paused job queues nothing. Paid (Gemini) chapters are unchanged: their render still starts from Render / the render queue.

Production Python packages are pinned in `deploy/requirements.txt` (the image used to install the newest release of each on every rebuild).

Read-only reports: `GET /api/spend` (now also by stage, thinking tokens, Flex requested vs served), `GET /api/scorecard` (quality, corrections, cost, release timeliness; kept 5 minutes, `?fresh=1` recomputes).

## Settings changed in the app (stored on the volume)

| Setting | Where in the app | File |
|---|---|---|
| Autopilot on/off, chapters per day, daily budget | Settings → Autopilot, sidebar switch | `projects/_autopilot.json` |
| Narrator voice and style (studio default) | Settings → Narrator voice | `projects/_voice_default.json` |
| Channels, default privacy, posting schedule, export speed | Settings | `projects/_studio_settings.json` |
| Posting queue | Queue | `projects/_post_queue.json` |
| Series list, priority (Make now / Next up / Watching) | Library | `projects/_watchlist.json` |
| Cast lists (Series Bible) | Library → Cast | `projects/_series_bibles/` |
| Demand research | Library cards | `projects/_demand.json` |

## Environment variables (names only — values live in Railway / Vercel)

**Railway (backend)**

| Name | Purpose |
|---|---|
| `SHARED_SECRET` | the frontend must send it; production refuses to start without it |
| `GEMINI_API_KEY` | describe, script, research, SEO, voice (Gemini) |
| `ANTHROPIC_API_KEY` / `Claude_API_KEY` | Claude lab and story check |
| `UPLOAD_POST_API_KEY` (+ `UPLOAD_POST_PROFILE`) | posting |
| `YOUTUBE_API_KEY` | demand research, views |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Google Drive copy (omnistream-bot) |
| `Flamingo_Remix_DRIVE_FOLDER_ID` (or `DRIVE_FOLDER_ID`) | Shared Drive folder for copies |
| `MAX_DAILY_SPEND_USD` | hard daily stop for the whole site (live: $10); Settings → Spending can change it, up to the ceiling below |
| `MAX_DAILY_SPEND_CEILING_USD` | the most Settings may raise the daily limit to (default $25) |
| `MAX_DAILY_GEMINI_CALLS`, `MAX_DAILY_TTS_CHARS`, `MAX_DAILY_CLAUDE_CALLS`, `MAX_*_PER_JOB` | per-day and per-chapter call caps |
| `PIPELINE_MODEL` (default `gemini-3.8-flash`), `AUTOPILOT_TIER` (default `flex`), `RECAP_SERVICE_TIER` | model and price tier |
| `EXPORT_SPEED` | overrides the Settings speed when set |
| `EXPORT_LUFS` | loudness target (default −14; `off` to skip) |
| `EXPORT_RETENTION_DAYS` | export cleanup (default 7) |
| `THUMB_COVER_TRIM_TOP`, `THUMB_COVER_TRIM_BOTTOM` | share of the scraped series cover cut off the top / bottom edge before it's used in a thumbnail, to remove aggregator watermarks (defaults 0.07 / 0.05) |
| `SPLIT_GUTTER_ROW_STD` | splitter flat-gutter rule (default 6; 0 = off) |
| `AUTOPILOT_SCHEDULER` | `0` switches the background scheduler off |
| `CACHE_RELEASE` (`off` disables), `CACHE_RELEASE_SECONDS` (300) | while idle, drop the Linux file cache renders leave behind — Railway bills it as memory (review_ui/cache_release.py) |
| `AUTO_FRAMING` (`off` disables), `AUTO_TURN` (`suggest` default / `apply` / `off`), `AUTO_TURN_MIN_CONF` (0.8), `AUTO_FRAMING_MODEL` (`gemini-3.8-flash`), `AUTO_FRAMING_WORKERS` (5) | automatic subject framing and sideways-picture turns (docs/FLAMINGO_AUTO_FRAMING.md) |
| `VISION_THINKING_LEVEL` (default `low`), `SCRIPT_THINKING_LEVEL` (default: the model's own), `CROP_THINKING_BUDGET` (default `0`) | how much the model may "think" (billed as output). `default` / empty restores the model's own setting. Added 2026-11-13 |
| `FLEX_TRIP` (3), `FLEX_COOLDOWN_S` (600) | after this many Flex refusals in a row, Flex is not requested for this many seconds |
| `CACHE_CODE_STRICT` (`1` = old rule) | by default a change to code files alone does not make finished describe/script/voice work "stale" |
| `CRITIQUE_VERIFY` (`0` disables) | rewritten script units are re-checked once by the script editor |
| `RELEASE_GATE` (`off` default / `critical` / `strict`) | whether the release verdict blocks approval and posting (`release_gate.py`). `off` only reports it in `/api/scorecard`. Verdicts: blocked (a defect was found), unknown (evidence missing, unreadable, unfinished, unbound, stale or unverifiable), review, clear. `critical` stops blocked and unknown; `strict` stops review too. **Keep `off` in production until it is calibrated on real media** |
| `RELEASE_GATE_LEGACY` (`block` default / `review`) | videos made before evidence was recorded. `review` turns only these findings into review items: `script_missing`, `narration_unbound`, `media_missing`, `archive_unbound`, `component_unbound`, `evidence_missing`. Unreadable, unfinished, mismatched and missing-file findings are never downgraded |
| `MEDIA_QA_ENFORCE` (`1` enables) | final-media QA must pass, and the exact export be re-approved, before posting (not set in production) |
| `STITCH_ENGINE` (`clean` default / `copy`) | how merged videos are joined; `copy` is the join used before 2026-11-13 |
| `AUTO_APPEND_MODE` (`cumulative` default / `fresh`) | how the next merge is cut. `cumulative`: the last posted video plus the new chapters (posted 1-4 + chapter 5 → 1-5; the posted video is re-used as the first piece). `fresh`: the 2026-11-08 rule — start after the last posted video, no overlapping ranges. An unknown value is refused |
| `AUTO_APPEND_MIN` (1 when cumulative, 7 when fresh), `AUTO_APPEND_HOLD` | new chapters a merge needs; `series:chapter` pairs that post as singles |
| Waiting merge extended (no variable; owner 2026-11-23) | new chapters after a merge that has not posted yet are added to it, also for a series with nothing posted: an unapproved waiting merge is replaced by the longer one; an approved / queued one stays queued and the longer one waits in Needs review beside it — approving it puts it in the old one's place on the schedule and bins the old one (restorable from Deleted) |
| `MERGE_HEADROOM_GB` (1.5) | an automatic merge starts only when no other merge is building and free disk ≥ about 1.7× its pieces (+ the pieces fetched back from Drive) + this |
| `MERGED_KEEP_HOURS` (1; was 6 until 2026-12-04, 24 until 2026-11-23) | a chapter's video inside a merge is kept here this long, then lives in Drive only (a rebuild fetches it back) |
| `APPROVED_ARCHIVE_MIN` (30; owner 2026-12-04) | an APPROVED video waiting in the posting queue is moved to Drive (copied, checksum verified, then deleted here) once its file is this old; the poster fetches it back from Drive just before its upload (Post now or a schedule slot) and the posted rule removes it again; if Drive can't give it back the post is refused with the reason and the slot goes to the next video. Unapproved and uploading videos are never touched |
| `WORK_OFFLOAD` (1; owner 2026-12-06) | a finished chapter's `pages/`, `crops/`, `audio/` (and any chapter's `_revisions/`) go to Drive as one zip per folder (`<Series>/Ch <N>/<folder>.zip`) and are deleted here only after Drive's copy matches (size + MD5). Finished = its own video posted, or inside a merged video that is posted, approved or queued. Never sent: the open chapter, chapters with a job/render queued or running, restricted projects. The cover and first 3 pages stay. A render, a board edit, opening the chapter or a merge thumbnail fetches them back first. `0` stops sending (fetching back always works). Record per chapter: `offload.json` |
| `WORK_OFFLOAD_SECONDS` (300) | how often the offload pass runs (its own thread, not the scheduler) |
| `WORK_IDLE_DAYS` (7; owner 2026-12-18) | a chapter that is NOT finished but whose folder has not changed for this many days goes to Drive the same way (pages/crops/audio). Never: merges, chapters claimed by a hand writer, the open chapter, chapters with a job. It comes back when the hand page/panel opens it, a hand-over or ingest run starts, a board edit or a render. `0` = off (only finished chapters go). Zips are named `<chapter folder>_<kind>.zip`; a chapter with no project.json is placed by its folder name; a restore takes our own binned copy back out of the Drive bin first (2026-12-18 incident). |
| `WORK_OFFLOAD_PASS_GB` (6) | at most this much is sent to Drive per pass, largest chapters first |
| `USAGE_RESERVE_TTL_S` (1800) | a hold for a paid call with no result after this long becomes **uncertain spend** (it is not dropped) |
| `USAGE_OBSERVED_KEEP` (200) | how many recent real costs per kind / model / stage are remembered; the hold for a call is the larger of the model's estimate and the dearest of these |
| `USAGE_UNCERTAIN_STREAK` (6), `USAGE_UNCERTAIN_COOLDOWN_S` (900) | paid calls of one job that end without an answer, in a row, before that job is refused more for this long |
| `EST_COST_FLASH38_CALL_USD` (0.021), `EST_COST_FLASH35_CALL_USD` (0.033), `EST_COST_FLASH25_CALL_USD` (0.011) | amount held per call before it runs; set to the measured 99th percentile (were 0.005 / 0.012 / 0.001) |
| `CROP_MAX_OUTPUT_TOKENS` (8192), `VISION_MAX_OUTPUT_TOKENS` (0 = off), `SCRIPT_MAX_OUTPUT_TOKENS` (0 = off) | largest answer one call may produce. Vision and script caps are off until tried on the live API |
| `INGEST_WORKERS` (1, max 8) | chapters made at the same time. The script and framing stages still run one chapter at a time; the line (`INGEST_LINE_MAX`) holds at least workers + 1 |
| `RETENTION_WORK_DAYS` (14), `RETENTION_ARCHIVE_DAYS` (14), `RETENTION_REVISION_DAYS` (30), `RETENTION_CACHE_DAYS` (30), `RETENTION_TRASH_DAYS` (30) | windows used by the storage retention plan (`retention.py`). Proposed defaults — nothing runs on a schedule |
| `SHEET_GATE_OFF` (`1` disables) | the Posting Review sheet gate (also `POST /api/sheet_gate {"on": false}`) |
| `AUTO_APPROVE_OFF` (`1` disables), `AUTO_APPROVE_PER_PASS` (10) | the scheduler step that approves finished videos into the posting queue while the review sheet gate is off |
| `UPLOAD_FROM_RESET` (`0` disables) | uploads may start from the reset of Upload-Post's shared YouTube limit (midnight Pacific) on the day a slot goes live; a refusal for that limit goes back in line and holds YouTube uploads until the next reset |
| `POST_SCRIPT_CHECK_OFF` (`1` disables) | the Claude script read before each upload (posting_checks.py) |
| `AUTO_RELEASE` (default `1`; `0` disables) | fetch pruned finished merged videos back from Drive so `auto approve` can queue them (owner 2026-12-16) |
| `AUTO_FIRST_MERGE_MIN` (default `6`; `0` = never) | rendered chapters in a row before a never-posted series gets its first merged video |
| `POST_CHECK_MODEL` | model for that read (default `claude-haiku-5-5`) |
| `DAILY_SUMMARY_HOUR` | ET hour after which the daily posting summary is written (default 23) |
| `INGEST_LINE_MAX` (2), `JOB_STALL_SECONDS` (1800), `JOB_STOP_GRACE_SECONDS` (120) | chapters in line at once (one runs, one waits); when a silent render job is retired |
| tuning groups `SPLIT_*`, `CROP_*`, `BUBBLE_*`, `VALIDATOR_*`, `PLUS_*`, `LAB_*`, `CLAUDE_TEST_*`, `TTS_*`, `DESCRIBE_*` | defaults in code; change only with a measured reason |

**Vercel (frontend)**

| Name | Purpose |
|---|---|
| `BASIC_AUTH_USER`, `BASIC_AUTH_PASSWORD` | site login (the /login page sets a 90-day signed cookie per device); on production a missing one closes the site (503) |
| `SHARED_SECRET` | added to every backend request; never sent to the browser |
| `BACKEND_URL` | optional; defaults to the Railway URL |

## Records added 2026-11-14 (all additive; older code ignores them)

| File | What it holds |
|---|---|
| `<projects>/_channels.json` (+ `.prev`) | channel registry: targets, API-key variable NAME, genre focus, series, voice, branding, packaging, schedule (`channels.py`). No file = one implicit channel from the studio default |
| `<chapter>/critique.json` → `script_sha256`, `narration_sha256` | which script and which spoken lines the script editor's verdict covers |
| `<compilation>/release_evidence.json` → `exports[name].components` | per export: each piece's file hash and findings at build time, nested compilations included |
| `<chapter>/drive.json` → `sha256` | checksum of the archived video, so an archived export can be tied to its QA report |
| `<chapter>/reviews.json` → `packaging` | at approval: fingerprint of the details, the thumbnail, and the exact thumbnail file that will be uploaded |
| `<chapter>/packaging_revisions.jsonl` | every packaging change, and every automatic change that was stopped |
| `<chapter>/publishes.json` → `uploads` | every upload attempt per profile: id, channels, outcome, what was published |
| `_usage/counters.json` → `confirmed_usd`, `estimated_usd`, `uncertain_usd`, `reserved`, `observed`, `pending_ledger` | spend buckets, holds for running calls, learned call sizes, ledger lines not yet written |

## Endpoints added 2026-11-14

| Route | Purpose |
|---|---|
| `GET /api/release-calendar` | per chapter: source → detected → made → reviewed → scheduled → published, with the 24–48 h target |
| `GET /api/channels`, `PUT /api/channels` (`dry_run` default) | read / validate / save the channel registry |
| `GET /api/storage/retention`, `POST /api/storage/retention/apply` | dry-run retention plan; apply named categories (moves to trash; `trash` needs `confirm="purge"`) |
| `POST /api/series/defaults/retroactive` | preview (`apply=false`) and apply series defaults to named videos, locked ones included |


## Added 2026-11-18: chapters written by hand, new-chapter check

| What | Where | Default |
|---|---|---|
| New-chapter check (reads every followed series' source page; free) | `projects/_monitor.json`, `review_ui/chapter_monitor.py`; own thread, restarted by the scheduler | on, every 30 minutes (10 to 720), counted from the start of the last pass |
| A chapter written by hand (voice only) | `<chapter>/hand.json` (the hand-over), `<chapter>/hand_prep.json` (the free download and cut) | none; a chapter has one only after `POST /api/hand/<chapter>` |

| Endpoint | What it does |
|---|---|
| `GET /api/monitor` | state, last pass, next pass, late, series that cannot be read, chapters found and not made |
| `POST /api/monitor` `{"enabled", "every_minutes"}` | switch the check on or off, change the interval |
| `POST /api/monitor/run` | check every series now |
| `POST /api/hand/prepare` `{"url", "variant"}` | download and cut a chapter with no paid step |
| `GET /api/hand/<chapter>` | state, panels, the cast, and the written guide to the format |
| `GET /api/hand/<chapter>/panel/<panel_id>` | one panel picture |
| `POST /api/hand/<chapter>` | hand over descriptions, spoken lines, optional framing and packaging; queues the chapter (voice is the only paid step) |
| `DELETE /api/hand/<chapter>` | give the chapter back to the paid pipeline |

## Changed 2026-11-22: no title hook to pick

The owner no longer picks a title hook per series. Needs you has no "Pick the title hook" item. When a single chapter's video is prepared and its series has no locked hook (Library → 🏷 Title hook, now optional), the title filled in automatically is replaced by the series' saved search-pack hook: `[N] hook | search name`, plus the pack's description block and three hashtags — the same as merged videos already get. Free (no model call); a series without a search pack keeps the filled-in title; posted, approved and queued videos are not changed. Undo: revert the commit; a picked hook still wins.
