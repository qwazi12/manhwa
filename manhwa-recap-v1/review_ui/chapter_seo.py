"""Per-chapter SEO package — docs/audit/10_SEO_SYSTEM_SPEC.md (owner, 2026-10-08).

Division of labour (spec §8): the TITLE has 72 characters and its job is
EMOTION — a series-locked hook, only the chapter number changes per upload.
The DESCRIPTION and TAGS have ~5,000 characters and their job is LITERAL
MATCHING — "{Series} Chapter {N}" verbatim plus variants catch release-day
searchers. The old keyword-first title tried to do both in 72 characters and
did neither well.

Pure functions only (no network, no model): title skeleton (§4.1, T1/T2),
description template with the frozen boilerplate (§4.2, §1.1, D1-D5), hidden
tags in three blocks (§4.3, H1/H2), up to ten ordered hashtags (owner 2026-11-07; was §4.4's three) and
the validation suite run before approval. Thumbnails are out of scope
(owner, 2026-10-08: "no need to thumbnails").
"""
import re

TITLE_MAX = 100
TITLE_RECOMMENDED = 72
TITLE_TARGET = 70
HOOK_MIN_BUDGET = 20
SUFFIX = ""                      # owner, 2026-10-12: chapter titles drop " | Manhwa Recap"
RANGE_SUFFIX = " | Flamingo Recap"  # owner, 2026-10-12: merged videos end with the channel name
DASH = " — "
TAGS_MAX = 500
HASHTAGS_FIRST = "#ManhwaRecap"
HASHTAGS_LAST = "#MangaRecap"
CHANNEL = "Flamingo Recap"

# §1.1 — frozen, byte-identical every upload (D3). Never regenerated.
KOFI = ("❤️ Support the channel — Ko-fi: https://ko-fi.com/flamingorecap\n"
        "Your support keeps the grind alive and the recaps coming. Drop a comment with any recaps "
        "you'd love to see — we're always listening!")
SUBSCRIBE = "🔥 New recaps every week! Subscribe: https://www.youtube.com/@flamingorecap"
MUSIC = "🎵 Background music: {music_credit}\nLicensed under Creative Commons Attribution License (reuse allowed)"
DISCLAIMER = ("© Disclaimer:\n"
              "The content on Flamingo Recap is created to share and promote stories and creators through "
              "recaps and narrations. All rights to the featured content belong to their respective owners, "
              "and no ownership is claimed over content not created by this channel. If you have any concerns "
              "regarding the use of your content, please contact us at kymedia.mgmt@gmail.com, and we will "
              "promptly address the matter.")
FAIR_USE = ("© Fair Use:\n"
            "This channel may utilize copyrighted material that falls under the fair use provisions for "
            "purposes such as criticism, commentary, news reporting, teaching, scholarship, or research. "
            "Fair use is permitted by copyright law and does not infringe on the rights of the original "
            "copyright holders.")
# §4.3 — frozen channel-wide
EVERGREEN = ["manhwa recap", "manga recap", "manhwa chapter recap", "manhwa explained", "webtoon recap",
             "korean webtoon", "manhwa summary", "manhwa compilation", "full manhwa recap", "flamingo recap"]
# §5 — blacklisted filler constructions ("His Class Change Shocks Murim")
BLACKLIST = re.compile(r"\b(shocks?|shocked|stuns?|stunned|shakes?)\b", re.I)


def is_range(n):
    """'32-33' — a merged video's chapters (2026-10-12)."""
    return isinstance(n, str) and bool(re.fullmatch(r"\s*\d+(\.\d+)?\s*-\s*\d+(\.\d+)?\s*", n))


def range_parts(n):
    a, b = [x.strip() for x in str(n).split("-", 1)]
    return _num(a), _num(b)


def tag_cost(t, first=False):
    """What one tag costs against YouTube's 500-character tag limit. YouTube
    wraps a tag that contains a space in quotes, so it counts 2 more than its
    length (2026-10-14: 4 merged videos at 479-496 by plain length were
    520-528 by YouTube's count and were refused "One or more tags are
    invalid"). Plus 1 for the separating comma."""
    t = str(t)
    return len(t) + (2 if " " in t else 0) + (0 if first else 1)


def tag_chars(tags):
    """YouTube's count for a whole tag list."""
    return sum(tag_cost(t, i == 0) for i, t in enumerate(tags or []))


def fit_tags(tags, limit=TAGS_MAX):
    """Keep tags in order while they fit YouTube's count."""
    out, total = [], 0
    for t in tags or []:
        t = str(t).strip()
        if not t:
            continue
        c = tag_cost(t, not out)
        if total + c > limit:
            break
        out.append(t)
        total += c
    return out


def _num(n):
    if is_range(n):
        return "%s-%s" % range_parts(n)
    f = float(n)
    return str(int(f)) if f.is_integer() else str(f)


def _suffix(n):
    return RANGE_SUFFIX if is_range(n) else SUFFIX


def hashtag_for(name):
    """CamelCase hashtag body: 'Murim Psychopath' -> 'MurimPsychopath'."""
    words = re.findall(r"[A-Za-z0-9]+", (name or "").replace("'", "").replace("’", ""))
    return "".join(w[:1].upper() + w[1:] for w in words)


# ------------------------------------------------------------------ title
def long_title(n, hook, series):
    return f"[{_num(n)}] {hook}{DASH}{series}{_suffix(n)}"


def short_title(n, hook):
    return f"[{_num(n)}] {hook}{_suffix(n)}"


def hook_budget(series, n=99):
    """Characters left for the hook in the long form for chapter n (exact,
    by length — the spec's formula assumes a 2-digit chapter)."""
    return TITLE_RECOMMENDED - len(long_title(n, "", series))


def title_variant(series, hook, n=999):
    """'long' or 'short' — chosen once per series (T3): the long form when
    the hook fits it for any chapter number up to n, else the short fallback."""
    return "long" if len(hook or "") <= hook_budget(series, n) and hook_budget(series, n) >= HOOK_MIN_BUDGET \
        else "short"


def build_title(n, title_lock, series):
    """T1/T2: the locked skeleton, only the chapter number varies."""
    hook = (title_lock or {}).get("series_hook") or ""
    variant = (title_lock or {}).get("variant") or title_variant(series, hook)
    t = long_title(n, hook, series) if variant == "long" else short_title(n, hook)
    if len(t) > TITLE_MAX and is_range(n):
        # too long: the channel suffix goes first, then the series name
        for cand in (f"[{_num(n)}] {hook}{DASH}{series}", short_title(n, hook), f"[{_num(n)}] {hook}"):
            t = cand
            if len(t) <= TITLE_MAX:
                break
    elif len(t) > TITLE_MAX:
        t = short_title(n, hook)
    return t


# ------------------------------------------------------------------ tags
def chapter_block(series, n):
    s, c = (series or "").lower(), _num(n)
    if is_range(n):
        # a merged video answers searches for every chapter in it
        a, b = range_parts(n)
        each = [f"{s} chapter {k}" for k in range(int(float(a)), int(float(b)) + 1)]
        return [f"{s} chapter {c}", f"{s} chapters {a} to {b}"] + each + \
            [f"{s} full recap", f"{s} recap english"]
    return [f"{s} chapter {c}", f"{s} ch {c}", f"{s} {c}", f"{s} chapter {c} english",
            f"{s} new chapter", f"{s} latest chapter"]


def series_block(pack):
    """Series name + ALL alternate titles + Korean title + MC name + creators
    + season names + genres as tag phrases (H2), deduped, frozen per series."""
    p = pack or {}
    name = (p.get("series_name_en") or p.get("title_en") or "").strip()
    out = [f"{name.lower()} manhwa"] if name else []
    out += [a for a in (p.get("series_name_alt") or p.get("aliases") or [])]
    if p.get("series_name_ko"):
        out.append(p["series_name_ko"])
    out += [c if isinstance(c, str) else c.get("name") for c in (p.get("characters") or [])[:3]]
    a = p.get("authors") or {}
    out += list(a.get("story") or []) + list(a.get("art") or [])
    out += [s.get("name") for s in p.get("seasons") or [] if isinstance(s, dict) and s.get("name")]
    out += [f"{g.lower()} manhwa" for g in (p.get("genres") or p.get("genre") or [])]
    seen, res = set(), []
    for t in out:
        t = " ".join(re.sub(r"[<>,]", " ", str(t or "")).split()).lower()
        if t and t not in seen:
            seen.add(t)
            res.append(t)
    return res


def build_tags(series, n, pack, limit=TAGS_MAX):
    """H1: chapter block (never trimmed) + series block + evergreen block,
    <= 500 characters (tags + separating commas); overflow trims the evergreen
    tail first, then the series block's tail."""
    ch, se, ev = chapter_block(series, n), series_block(pack), list(EVERGREEN)
    size = tag_chars
    seen = set()
    blocks = []
    for blk in (ch, se, ev):
        b = []
        for t in blk:
            if t.lower() not in seen:
                seen.add(t.lower())
                b.append(t)
        blocks.append(b)
    ch, se, ev = blocks
    while ev and size(ch + se + ev) > limit:
        ev.pop()
    while se and size(ch + se) > limit:
        se.pop()
    return ch + se + ev


# ------------------------------------------------------------------ hashtags
HASHTAG_MAX = 10                  # owner, 2026-11-07: up to 10 on YouTube, all directly relevant
PLATFORM_HASHTAG_MAX = {"youtube": 10, "instagram": 5, "facebook": 3, "twitter": 2, "x": 2}
HASHTAG_FORMAT = ("#Manhwa", HASHTAGS_LAST, "#WebtoonRecap")   # format tags, after the genre
HASHTAG_BRAND = "#FlamingoRecap"                                 # always last, always kept
_NAME_TAG_MAX = 30                # a longer CamelCase name reads as noise, not a tag


def _tag(name):
    body = hashtag_for(name)
    return "#" + body if body and not body.isdigit() and len(body) < _NAME_TAG_MAX else ""


def _clean_tag(h):
    return "#" + re.sub(r"[^\w]", "", str(h or "").lstrip("#"))


def hashtags(series, pack=None, extra=(), shorts=False, limit=HASHTAG_MAX, brand=HASHTAG_BRAND):
    """HEAD_RULES_20261107 (owner, Nov 7): up to 10, in this order:
    #SeriesName #ManhwaRecap #AltTitle #AltTitle2 #MainCharacter #Genre
    #Manhwa #MangaRecap #WebtoonRecap #FlamingoRecap. With no English
    alternate title the main character is third. Further genres and `extra`
    fill any room before the brand tag, which is always kept last. Shorts keep
    #shorts inside the 10 (fourth). Only the series' own names and genres:
    never another channel's name. brand (2026-12-26): the channel's own tag;
    "" for a channel without one (Heron) — no brand tag at all."""
    pack = pack or {}
    first = "#" + hashtag_for(pack.get("series_name_en") or series)
    own = {w for w in re.findall(r"[a-z]{3,}", (pack.get("series_name_en") or series or "").lower())}
    # an alternate title searchers type in English: it shares a word with the
    # series name or has an English function word ("Pungjag-ieyo, Mawangnim!" doesn't)
    english = lambda a: bool(own & set(re.findall(r"[a-z]{3,}", a.lower()))) or bool(
        re.search(r"\b(the|a|an|of|is|it's|its|and|to|in|for|with|my|me|i'm|by)\b", a.lower()))
    alts = [_tag(a) for a in pack.get("series_name_alt") or [] if re.search(r"[A-Za-z]", a or "") and english(a)]
    mcs = [_tag(re.split(r"\s*[/(]", c if isinstance(c, str) else (c or {}).get("name", ""))[0])
           for c in (pack.get("characters_main") or pack.get("characters") or [])[:1]]
    genres = [_tag(g) for g in (pack.get("genres") or pack.get("genre") or [])]
    alts, mcs, genres = [a for a in alts if a], [m for m in mcs if m], [g for g in genres if g]
    order = [first, HASHTAGS_FIRST] + alts[:2] + mcs[:1] + genres[:1] + list(HASHTAG_FORMAT) \
        + genres[1:] + list(extra or [])
    reserved = {HASHTAG_BRAND.lower(), "#shorts"}
    out, seen = [], set(reserved)
    for h in order:
        h = _clean_tag(h)
        if len(h) > 1 and h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    out = out[:limit - (1 if brand else 0) - (1 if shorts else 0)]
    if shorts:
        out.insert(min(3, len(out)), "#shorts")
    return out + ([brand] if brand else [])


def cap_hashtags(text, n):
    """Keep the first n hashtags in a text, drop the rest (Facebook 3, X 2 …)."""
    seen = [0]

    def keep(m):
        seen[0] += 1
        return m.group(0) if seen[0] <= n else ""
    out = re.sub(r"(?<![\w#])#\w+", keep, text or "")
    return re.sub(r"[ \t]+(\n|$)", r"\1", re.sub(r"[ \t]{2,}", " ", out))


# ------------------------------------------------------------------ timecodes
def _secs(t):
    parts = [int(x) for x in str(t).split(":")]
    s = 0
    for p in parts:
        s = s * 60 + p
    return s


def valid_timecodes(tcs, video_seconds=None):
    """D4: >= 3 entries, the first at 0:00, each section >= 10 s, labels are
    story beats (never 'Part N'). Returns the list, or [] when it fails."""
    tcs = [t for t in tcs or [] if t.get("t") is not None and t.get("label")]
    if len(tcs) < 3 or _secs(tcs[0]["t"]) != 0:
        return []
    starts = [_secs(t["t"]) for t in tcs] + ([int(video_seconds)] if video_seconds else [])
    if any(b - a < 10 for a, b in zip(starts, starts[1:])):
        return []
    if any(re.match(r"(?i)^\s*(old |new )?part\s*\d*\s*$", t["label"]) for t in tcs):
        return []
    return tcs


def timecode_block(tcs):
    if not tcs:
        return ""
    return "⏱️ Timestamps:\n" + "\n".join(f"• {t['t']} - {t['label']}" for t in tcs)


# ------------------------------------------------------------------ description
def line1(series, n, chapter_title, tease):
    """D1: exact phrase + (English) + chapter title + non-spoiler tease + channel."""
    c = _num(n)
    word = "Chapters" if is_range(n) else "Chapter"
    head = f"{series} {word} {c} recap (English)"
    if chapter_title:
        head += f" — \"{chapter_title}\"!"
    else:
        head += "!"
    tease = " ".join((tease or "").split())
    return " ".join(x for x in (head, tease, f"Full {word.lower()} {c} recap on {CHANNEL}!") if x)


def line2(prev_n, prev_link, playlist_link):
    """D2: previous chapter + playlist (only links that exist)."""
    parts = []
    if prev_link and prev_n is not None:
        parts.append(f"Watch Chapter {_num(prev_n)} here: {prev_link}")
    if playlist_link:
        parts.append(f"Start from Chapter 1: {playlist_link}")
    return " • ".join(parts)


def series_lines(pack):
    p = pack or {}
    name = p.get("series_name_en") or p.get("title_en") or ""
    alts = [a for a in (p.get("series_name_alt") or []) if a]
    names = " / ".join(x for x in [", ".join(alts[:4]), p.get("series_name_ko") or ""] if x)
    out = [f"📖 Series: {name}" + (f" ({names})" if names else "")]
    a = p.get("authors") or {}
    cred = []
    if a.get("story"):
        cred.append("✍️ Story: " + ", ".join(a["story"]))
    if a.get("art"):
        cred.append("🎨 Art: " + ", ".join(a["art"]))
    if p.get("publisher"):
        cred.append("Original publisher: " + p["publisher"])
    if cred:
        out.append(" • ".join(cred))
    return "\n".join(out)


def build_description(series, n, pack, *, chapter_title="", tease="", prev_n=None, prev_link="",
                      playlist_link="", timecodes=None, music_credit=""):
    blocks = [line1(series, n, chapter_title, tease)]
    l2 = line2(prev_n, prev_link, playlist_link)
    top = blocks[0] + ("\n" + l2 if l2 else "")
    body = [top, series_lines(pack) + "\n" + SUBSCRIBE]
    tc = timecode_block(timecodes)
    if tc:
        body.append(tc)
    body.append(KOFI)
    if music_credit:                       # C2: only when the render used music
        body.append(MUSIC.format(music_credit=music_credit))
    body += [DISCLAIMER, FAIR_USE, " ".join(hashtags(series, pack))]
    return "\n\n".join(body)


# ------------------------------------------------------------------ validation
UNSTABLE = re.compile(r"\b\d{2,4}\s+(novel\s+)?chapters\b|\bchapters?\s+total\b|\btotal\s+chapters\b", re.I)


def validate(pkg, series, n, strict=False):
    """The approval-blocking suite (§9 Stage 3): T2, D1, D3, D4, D5, H1, H3, H4.
    Returns human sentences ([] == fine).
    When strict=False (default for queue/publishing):
      - T2: allows titles up to TITLE_MAX (100 characters; YouTube standard)
      - T1: allows custom/legacy title formats as long as non-empty
      - D1: does not block if description line 1 has custom wording
      - D3/C1: does not block if frozen blocks were edited or omitted
      - D5: warns only in strict mode
      - H1: checks tags <= 500 characters; does not block if exact chapter tag differs
      - H3/H4: allows up to 10 hashtags (owner, 2026-11-07); does not block on hashtag order
    When strict=True: enforces exact Spec 10 rules.
    """
    out = []
    t = pkg.get("title") or ""
    if not t.strip():
        out.append("A title is required.")
    elif len(t) > TITLE_MAX:
        out.append(f"Title is {len(t)} characters; the limit is {TITLE_MAX} (T2).")
    elif strict and len(t) > TITLE_RECOMMENDED:
        out.append(f"Title is {len(t)} characters; the series format allows {TITLE_RECOMMENDED} (T2).")

    if strict and (not t.startswith(f"[{_num(n)}] ") or not t.endswith(_suffix(n))):
        out.append('Title doesn\'t follow the series\' locked format "[N] hook — series" (T1).')

    d = pkg.get("description") or ""
    first = d.split("\n", 1)[0]
    word = "Chapters" if is_range(n) else "Chapter"
    if strict and (f"{series} {word} {_num(n)}" not in first or "(English)" not in first):
        out.append(f'Description line 1 must contain "{series} {word} {_num(n)}" and "(English)" (D1).')

    if strict:
        for blk, name in ((KOFI, "Ko-fi"), (DISCLAIMER, "© Disclaimer"), (FAIR_USE, "© Fair Use"),
                          (SUBSCRIBE, "subscribe line")):
            if blk not in d:
                out.append(f"The frozen {name} block is missing or was changed (D3/C1).")
        if UNSTABLE.search(d):
            out.append("The description cites a chapter count — those go stale and conflict between sources (D5).")

    tags = pkg.get("tags") or []
    if isinstance(tags, list):
        trimmed = fit_tags(tags)
        if len(trimmed) != len(tags):
            pkg["tags"] = trimmed
            tags = trimmed
    size = tag_chars(tags)
    if size > TAGS_MAX:
        out.append(f"Tags total {size} characters; the limit is {TAGS_MAX} (H1).")
    if strict and chapter_block(series, n)[0] not in [x.lower() for x in tags]:
        out.append("The chapter tag block is missing (H1).")

    hs = re.findall(r"(?<![\w#])#\w+", d)
    if len(hs) > HASHTAG_MAX:
        out.append(f"Too many hashtags: found {len(hs)}, the limit is {HASHTAG_MAX} (H3/H4).")
    elif strict and (len(hs) < 2 or hs[0].lower() != ("#" + hashtag_for(series)).lower()
                     or hs[1] != HASHTAGS_FIRST):
        out.append(f"Hashtags must start with the series name, then {HASHTAGS_FIRST} (H3/H4).")

    return out


def hook_problems(hook, series):
    """§5 rules a series hook must pass before it can be locked."""
    out = []
    h = " ".join((hook or "").split())
    if not h:
        return ["empty hook"]
    if BLACKLIST.search(h):
        out.append("uses a blacklisted filler verb (shocks/stuns …)")
    if len(h) > hook_budget(series, 999) and len(short_title(999, h)) > TITLE_MAX:
        out.append(f"too long: {len(h)} characters (the short form allows {TITLE_MAX - len(short_title(999, ''))})")
    if re.search(r"(?i)\bchapter\s*\d", h):
        out.append("names a chapter — the hook is series-level (T4)")
    return out
