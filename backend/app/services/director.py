"""AI Director: finds ideas, keeps the content calendar full, never repeats itself.

Idea pipeline:  trend signals + performance digest + recent topics  ->  LLM  ->  validation
(fingerprint + similarity de-duplication, forbidden topics)  ->  scored `Idea` rows.
Planning:       every free publishing slot in the horizon gets the best unused idea.
"""
from __future__ import annotations

import re

from datetime import datetime, timedelta
from collections import Counter
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import scope
from ..events import log_event
from ..models import CANCELLED, Idea, Video, utcnow
from ..scheduling import next_slots
from ..settings_store import AppSettings, get_flag, get_settings, set_flag
from . import learning, llm, trends
from .text_utils import clamp, clean_tag, fingerprint, is_similar, normalize

IDEAS_PER_RUN = 10
MIN_IDEA_POOL = 4            # generate more ideas when fewer unused ones remain
IDEA_RETRY_MINUTES = 45      # don't hammer the LLM if generation keeps failing
SLOT_TOLERANCE = timedelta(minutes=20)

HOOK_STYLES = ["question", "shocking-fact", "myth-busting", "countdown", "story", "comparison", "challenge", "secret"]


def _system_prompt(s: AppSettings) -> str:
    return (
        "You are the creative director of a YouTube Shorts channel. You invent ORIGINAL, factual, engaging short-form "
        "video ideas that make people stop scrolling. You never copy existing videos, never invent facts, and avoid "
        f"these topics entirely: {s.forbidden_topics}. Reply with JSON only."
    )


def _overused_categories(db: Session, window: int = 60, min_count: int = 4, top: int = 4) -> list[str]:
    """Categories that already fill a big share of our latest ideas (so the channel does not become one-note)."""
    rows = db.execute(select(Idea.category).where(Idea.category != "").order_by(Idea.id.desc()).limit(window)).all()
    counts: dict[str, int] = {}
    for (c,) in rows:
        counts[c] = counts.get(c, 0) + 1
    return [c for c, k in sorted(counts.items(), key=lambda x: -x[1]) if k >= min_count][:top]


def _user_prompt(s: AppSettings, signals: list[dict], digest: str, recent: list[str], n: int,
                 overused: Optional[list[str]] = None) -> str:
    exploit = max(0, round(n * (1 - s.explore_ratio)))
    if "TOP PERFORMERS" in digest:  # we have winners: lean into them
        exploit = max(exploit, round(n * 0.7))
    explore = n - exploit
    sig = "\n".join(f"- {x['title']} ({x['source']}{', ' + x['signal'] if x.get('signal') else ''})"
                    for x in signals[:30]) or "- (no trend data available)"
    rec = "\n".join(f"- {t}" for t in recent[:60]) or "- (none yet)"
    lang = learning.language_name(s.language)
    title_examples = (
        '"Кота официально зачислили в МЧС", "Дворник залил идеальный каток из шланга", "Снеговика оформили в ДПС"'
        if s.language.lower().startswith("ru") else
        '"A cat was officially enrolled in the fire department", "A janitor built a perfect ice rink with a garden hose", '
        '"A snowman was issued a parking ticket"')
    not_english = ", never in English" if not s.language.lower().startswith("en") else ""
    return f"""Channel niche: {s.niche}
Audience: {s.audience}
Tone: {s.tone}
Language of the channel: {learning.language_name(s.language)}
IMPORTANT: write EVERY idea (topic, angle, hook, keywords) in {lang}{not_english},
even if the trend signals or examples below are in another language - translate and adapt them.
Video length: {s.min_video_seconds}-{s.max_video_seconds} seconds, vertical Shorts.

WHAT WE LEARNED FROM PAST VIDEOS:
{digest}

CURRENT TREND SIGNALS (inspiration only - do not copy titles, connect them to the niche when it fits):
{sig}

TOPICS ALREADY COVERED OR PLANNED (never repeat or paraphrase these):
{rec}

Top-performing format on similar channels (1-4M views per Short): a ~36-second absurd, heartwarming "official
bureaucracy meets everyday life" story. Titles are short, past tense, and combine an ordinary person/animal/object with an
official or unexpected outcome ({title_examples}). Stories are clearly fictional comedy: invented
characters, no real people, brands or claims of real news.
Another idea style that works for us: myth-busting and "hidden mechanics of everyday things" (why buildings fall, how a
dangerous job is really done, what happens inside familiar objects); every idea needs a hook that challenges a belief.
{('OVERUSED CATEGORIES AND WORDS (we already have too many of these - at most ONE idea in this batch may touch them, and only with a truly unusual angle): ' + ', '.join(overused)) if overused else ''}
DIFFERENTIATION: never pick the most common topics that thousands of channels already covered (for example "why do cats
purr", "why do dogs spin before lying down", "the secret life of office plants"). A new channel cannot win on them. Every
idea needs an unexpected, specific angle or an invented situation that a viewer has not seen yet, and a reason to send it
to a friend (it is funny, heartwarming or makes the viewer feel clever for knowing it).
SERIES: make about a third of the ideas recurring series with a fixed title pattern, so that viewers recognise the channel
and subscribe to get the next episode (for example "Officially Approved: <subject>" or "Hidden Mechanics: <object>").
Keep the same pattern across episodes and number them when it fits (Part 2, Part 3).
Create {n} new video ideas: {exploit} that build on what worked and {explore} that explore fresh themes within the niche.
If TOP PERFORMERS are listed above, at least half of the "build on what worked" ideas must be close relatives of them:
same category and hook style, the same kind of payoff, but a clearly different specific subject (a "part 2", the next
surprising fact, the opposite case, a related thing the audience will ask about). Never repeat or paraphrase a covered topic. Every idea must be a specific, surprising, verifiable topic - not a vague theme.

Return JSON: {{"ideas": [{{"topic": "specific topic, max 100 chars", "angle": "the unique angle / payoff in one sentence",
"hook": "first spoken sentence (max 15 words)", "keywords": ["3-6 search keywords, lowercase"],
"category": "one or two word content category, lowercase", "hook_style": "one of {', '.join(HOOK_STYLES)}",
"trend_signal": "the trend this connects to, or empty", "potential": 1-10}}]}}"""


_GENERIC_WORDS = {
    "science", "explained", "explain", "truth", "secret", "secrets", "surprising", "behind", "real", "really", "hidden",
    "reason", "reasons", "about", "their", "they", "them", "your", "that", "this", "with", "from", "what", "does", "into",
    "will", "make", "makes", "just", "like", "more", "than", "every", "never", "ever", "most", "only", "actually",
    "amazing", "strange", "weird", "everyday", "life", "world", "love", "loves", "really", "work", "works", "learn",
}


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") else word


def _saturated_words(db: Session, window: int = 40, share: float = 0.15) -> set[str]:
    """Subject words that fill a big share of our latest ideas (e.g. 'sound' in ten of fifty): the channel looks one-note."""
    topics = [t for (t,) in db.execute(select(Idea.topic).order_by(Idea.id.desc()).limit(window)).all()]
    if len(topics) < 12:
        return set()
    counts: Counter = Counter()
    for t in topics:
        for w in {_stem(w) for w in normalize(t).split() if len(w) >= 4 and w not in _GENERIC_WORDS}:
            counts[w] += 1
    limit = max(5, int(len(topics) * share))
    return {w for w, c in counts.items() if c >= limit}


def _kw_words(kws: list[str]) -> set[str]:
    return {w for k in kws for w in normalize(k).split() if len(w) > 2}


def _keyword_duplicate(kws: list[str], known: list[set[str]]) -> bool:
    """A paraphrased repeat of an old idea shares most of its search keywords even when the title differs."""
    mine = _kw_words(kws)
    if len(mine) < 3:
        return False
    for other in known:
        shared = len(mine & other)
        if shared >= 3 and shared / len(mine | other) >= 0.5:
            return True
    return False


def _forbidden_hit(text: str, forbidden: str) -> bool:
    t = normalize(text)
    for word in (w.strip() for w in forbidden.replace("\n", ",").split(",")):
        w = normalize(word)
        # only check single, specific words; multi-word phrases are enforced through the prompt
        if w and " " not in w and len(w) > 4 and w in t.split():
            return True
    return False


def generate_ideas(db: Session, n: int = IDEAS_PER_RUN) -> int:
    """Research + create new ideas. Returns how many were stored."""
    if get_settings(db).chess_mode:   # a chess channel only makes chess games, never LLM/trend topics
        from . import chess_video

        return chess_video.make_ideas(db, n)
    if not llm.is_configured():
        log_event("director", "idea generation skipped: LLM_API_KEY is not configured", level="WARNING")
        return 0
    reject_wrong_language(db)
    s = get_settings(db)
    saturated = _saturated_words(db)
    signals = trends.collect_signals(db, s.trend_regions)
    digest = learning.digest(db)
    recent = learning.recent_topics(db)
    data = llm.chat_json(
        [{"role": "system", "content": _system_prompt(s)}, {"role": "user", "content": _user_prompt(s, signals, digest, recent, n, _overused_categories(db) + sorted(saturated))}],
        temperature=0.95, max_tokens=3500,
    )
    raw = data.get("ideas") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise llm.TransientLLMError("Director answer has no 'ideas' list")

    existing = recent + [t for (t,) in db.execute(select(Idea.topic)).all()][:500]
    existing_fp = {fp for (fp,) in db.execute(select(Idea.fingerprint)).all()}
    known_kw = [_kw_words(list(k or [])) for (k,) in db.execute(
        select(Idea.keywords).order_by(Idea.id.desc()).limit(300)).all()]
    created = 0
    saturated_used = 0
    for it in raw:
        if not isinstance(it, dict):
            continue
        topic = clamp(str(it.get("topic", "")), 120)
        if len(topic) < 8:
            continue
        if _forbidden_hit(topic + " " + str(it.get("angle", "")), s.forbidden_topics):
            continue
        fp = scope.salt_fingerprint(fingerprint(topic))
        if fp in existing_fp or is_similar(topic, existing, 0.6):
            continue
        kws = [normalize(clean_tag(str(k))) for k in (it.get("keywords") or []) if str(k).strip()][:8]
        if _keyword_duplicate(kws, known_kw):
            continue
        if {_stem(w) for w in normalize(topic).split()} & saturated:
            if saturated_used >= 1:  # one idea per batch may still touch an overused subject
                continue
            saturated_used += 1
        category = normalize(str(it.get("category", "")))[:80]
        style = str(it.get("hook_style", "")).strip().lower()
        style = style if style in HOOK_STYLES else ""
        try:
            potential = max(1.0, min(10.0, float(it.get("potential", 5))))
        except (TypeError, ValueError):
            potential = 5.0
        signal = str(it.get("trend_signal", "")).strip()[:300]
        score = 40.0 + potential * 3.5 + (8.0 if signal else 0.0) + learning.idea_boost(db, category, kws, style)
        idea = Idea(topic=topic, angle=clamp(str(it.get("angle", "")), 600), hook=clamp(str(it.get("hook", "")), 300),
                    keywords=kws, category=category, hook_style=style, source="trend" if signal else "director",
                    trend_signal=signal, score=round(score, 2), status="new", fingerprint=fp)
        db.add(idea)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        existing.append(topic)
        known_kw.append(_kw_words(kws))
        existing_fp.add(fp)
        created += 1
    log_event("director", f"Director created {created} new ideas ({len(raw)} proposed)", signals=len(signals))
    return created


# --------------------------------------------------------------------------- planning
def reject_wrong_language(db: Session) -> int:
    """Unused ideas in the wrong script are rejected: a Russian channel needs Cyrillic, an English one must have none."""
    lang = get_settings(db).language.lower().split("-")[0]
    if lang not in ("ru", "en"):
        return 0
    rows = db.execute(select(Idea).where(Idea.status == "new")).scalars().all()
    has_cyr = lambda t: bool(re.search(r"[а-яА-ЯёЁ]", t or ""))  # noqa: E731
    bad = [i for i in rows if (not has_cyr(i.topic) if lang == "ru" else has_cyr(i.topic))]
    for i in bad:
        i.status = "rejected"
    if bad:
        db.commit()
        log_event("director", f"rejected {len(bad)} ideas that are not in the channel language")
    return len(bad)


def _free_idea(db: Session) -> Optional[Idea]:
    """Owner-approved ideas first, then the highest score."""
    if not get_settings(db).chess_mode:
        reject_wrong_language(db)
    only_chess = get_settings(db).chess_mode  # a chess channel never takes leftover AI ideas about other things
    extra = [Idea.source == "chess"] if only_chess else []
    approved = db.execute(
        select(Idea).where(Idea.status == "approved", *extra).order_by(Idea.score.desc(), Idea.created_at).limit(1)
    ).scalar_one_or_none()
    if approved:
        return approved
    return db.execute(
        select(Idea).where(Idea.status == "new", *extra).order_by(Idea.score.desc(), Idea.created_at).limit(1)
    ).scalar_one_or_none()


def _pool_size(db: Session) -> int:
    extra = [Idea.source == "chess"] if get_settings(db).chess_mode else []
    return len(db.execute(select(Idea.id).where(Idea.status.in_(["new", "approved"]), *extra)).all())


def _taken_times(db: Session, horizon_end: datetime) -> list[datetime]:
    rows = db.execute(
        select(Video.scheduled_at).where(Video.scheduled_at.is_not(None), Video.status != CANCELLED,
                                         Video.format != "long",  # long videos have their own schedule
                                         Video.scheduled_at < horizon_end + timedelta(days=1),
                                         Video.scheduled_at > utcnow() - timedelta(hours=1))
    ).all()
    return [r[0] for r in rows if r[0]]


def _slot_is_taken(slot: datetime, taken: list[datetime]) -> bool:
    return any(abs(slot - t) <= SLOT_TOLERANCE for t in taken)


def create_video_for_idea(db: Session, idea: Idea, scheduled_at: Optional[datetime] = None) -> Video:
    s = get_settings(db)
    if scheduled_at is None:
        now = utcnow()
        taken = _taken_times(db, now + timedelta(days=30))
        for slot in next_slots(now, 30, s.publish_times, s.timezone, min_lead_minutes=45):
            if not _slot_is_taken(slot, taken):
                scheduled_at = slot
                break
    video = Video(idea_id=idea.id, title=idea.topic[:300], scheduled_at=scheduled_at)
    idea.status = "used"
    idea.used_at = utcnow()
    db.add(video)
    db.commit()  # Video.idea_id is UNIQUE -> a concurrent planner cannot create a second video for the idea
    log_event("director", f"planned video for '{idea.topic}'", video_id=video.id,
              scheduled_at=scheduled_at.isoformat() if scheduled_at else None)
    return video


LONG_FROM_IDEA_LEAD = timedelta(minutes=40)  # a long video takes 15-25 minutes to make


def create_long_video_for_idea(db: Session, idea: Idea) -> Video:
    """A 16:9 video made straight from an idea (the owner pressed the button). It does not use the idea's Short."""
    now = utcnow()
    video = Video(format="long", source_idea_id=idea.id, title=idea.topic[:300], approved=True,
                  scheduled_at=now + LONG_FROM_IDEA_LEAD)
    if idea.status != "used":
        idea.status, idea.used_at = "used", now
    db.add(video)
    db.commit()
    log_event("director", f"planned a long video for '{idea.topic}'", video_id=video.id)
    return video


def plan_content(db: Session) -> list[int]:
    """Fill every free slot in the planning horizon. Returns ids of newly created videos."""
    s = get_settings(db)
    if not llm.is_configured() and not s.chess_mode:
        return []
    now = utcnow()
    slots = next_slots(now, s.plan_horizon_days, s.publish_times, s.timezone, min_lead_minutes=45)
    taken = _taken_times(db, now + timedelta(days=s.plan_horizon_days))
    free = [sl for sl in slots if not _slot_is_taken(sl, taken)]
    if not free:
        return []

    if _pool_size(db) < max(MIN_IDEA_POOL, len(free)):
        last = get_flag(db, "last_idea_attempt")
        recent_try = False
        if last:
            try:
                recent_try = datetime.fromisoformat(last) > now - timedelta(minutes=IDEA_RETRY_MINUTES)
            except ValueError:
                pass
        if not recent_try:
            set_flag(db, "last_idea_attempt", now.isoformat())
            try:
                if s.chess_mode:
                    from . import chess_video

                    chess_video.make_ideas(db, 2)
                else:
                    generate_ideas(db)
            except Exception as e:  # LLM hiccup must not stop planning with the ideas we already have
                log_event("director", f"idea generation failed: {e}", level="WARNING")

    created: list[int] = []
    for slot in free[:4]:
        idea = _free_idea(db)
        if idea is None:
            break
        try:
            video = create_video_for_idea(db, idea, slot)
        except IntegrityError:
            db.rollback()
            continue
        created.append(video.id)
    return created
