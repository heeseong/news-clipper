"""Align the cue sheet's scripts to the recording, item by item (spec 5.5-2, 5-3-1).

Ported from eval/poc/align_poc.py (golden sets 11-02, 11-04, 11-05, 11-11: 34/34 boundaries).
The constants and the order of decisions are the PoC's; change them only with a re-run of the
golden sets (plan M3.8).

Walk the rundown in order with a cursor. For each item with a spoken script (reports and briefs):
- the window starts at the previous item's last sentence, which is aligned again as a guard so
  this item's first sentence has an explicit left neighbour;
- window length = (planned length + planned length of script-less items skipped since the last
  aligned item [+ preamble allowance for the first item]) × 1.5 + 60 s;
- if the result fails the plausibility checks (LOW_CONFIDENCE / DURATION_MISMATCH), the window
  start is moved to each later scene cut in turn and the first plausible result is kept: with a
  long stretch of unrelated audio at the start of the window (another newscast, headlines,
  bridge VCR) ctc-segmentation crams the whole text into it (11-04: 727 syllables in 31 s);
- if it is still implausible, shorter windows are tried (SHORT_WINDOWS): ctc-segmentation can pin
  the text to the end of a window that ends in music (11-30 뉴스데스크, the closing bumper);
- if it is still implausible, the anchor may have read less than the script (11-30 뉴스데스크 14번:
  a phrase and the whole last sentence left out). Sentences aligned onto audio where the model
  hears (almost) nothing were not read: they are dropped and the rest aligned again. When the first
  sentence is clearly read and the rest is plausible, the item keeps an automatic range with
  SCRIPT_PARTIAL (a warning the reviewer acknowledges). Added 2026-12-01, not part of the PoC;
- if less audio than text is left, the item is NOT_FOUND (the recording ended).
Sentence times are the first and last character times: ctc-segmentation's utterance bounds are
padded by up to 0.5 s.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

import numpy as np
from ctc_segmentation import (
    CtcSegmentationParameters,
    ctc_segmentation,
    determine_utterance_segments,
    prepare_text,
)

from app.newsroom.models import ItemType, Sentence, SentenceKind

from .korean_text import to_spoken_hangul
from .logprobs import LogProbs

WINDOW_SLACK = 1.5  # window = (planned + extra) * slack + margin
WINDOW_MARGIN = 60.0
PREAMBLE_ALLOWANCE = 300.0  # recordings can start with another newscast before the title
DEFAULT_ITEM_SECONDS = 60.0  # neither planned nor estimated length
GUARD_LEAD = 1.0  # the window starts this long before the guard sentence's onset
RETRY_MIN_GAP = 3.0  # cuts closer than this to the previous retried cut are skipped
RETRY_BEFORE_CUT = 0.5
MIN_WINDOW_FRAMES = 8000  # ctc-segmentation search band (frames)
LOW_SCORE = -5.0  # LOW_CONFIDENCE: median < -5 or more than 30 % of sentences below -5
LOW_SHARE = 0.30
DURATION_TOLERANCE = 0.20  # DURATION_MISMATCH: aligned length off by more than ±20 %
# Partly read scripts (2026-12-01): share of a sentence's syllables the model hears where it was placed
UNREAD_HEARD = 0.3  # below: the sentence was not read (11-30 14번 last sentence: 0 of 52)
READ_HEARD = 0.5  # every kept sentence (11-30 14번 sentence 2, read without a phrase: 63 of 78)
FIRST_READ_HEARD = 0.7  # the first sentence, which sets the clip start (34 of 35)
# Heard check (2026-12-03): 11-23 뉴스데스크 13번 was placed on the closing bumper's music with a good
# score (median −2.2) and passed. Music comes out flat, so the text scores well there but is not
# heard: the median share of a sentence's syllables the model hears where it was placed must reach
# HEARD_MIN (correct alignments: 0.8–1.0; text on music or silence: about 0).
HEARD_MIN = 0.3
# No speech for this long (no syllable in the greedy decode) is music, silence or ambience, which a
# clip never needs (user, 2026-12-03): a window may be ended before it (NONSPEECH_*).
NONSPEECH_SECONDS = 8.0
NONSPEECH_AFTER = 0.5  # only stretches starting after start + this share of the planned length
# Shorter windows tried after the cut retries: end = start + planned × slack + margin (2026-12-01)
SHORT_WINDOWS = ((WINDOW_SLACK, 30.0), (WINDOW_SLACK, 15.0), (WINDOW_SLACK, 5.0), (1.2, 5.0))
PARTIAL_TAIL = 2.0  # seconds of recording left after the last read sentence (else the recording ended)


class Flag(StrEnum):
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    DURATION_MISMATCH = "DURATION_MISMATCH"
    NOT_FOUND = "NOT_FOUND"
    LEAD_ONSET_IN_SILENCE = "LEAD_ONSET_IN_SILENCE"
    NO_SIGNOFF = "NO_SIGNOFF"
    SCRIPT_PARTIAL = "SCRIPT_PARTIAL"  # some sentences were not read on air (range from what was read)


class AlignStatus(StrEnum):
    ALIGNED = "ALIGNED"
    NOT_FOUND = "NOT_FOUND"  # the recording ends before the item
    NO_SCRIPT = "NO_SCRIPT"  # nothing to align (no spoken text)


@dataclass
class AlignItem:
    """What the aligner needs from a cue sheet item."""

    order: int
    item_type: ItemType
    upload: bool
    planned_seconds: float | None
    estimated_seconds: float | None
    sentences: list[Sentence]  # spoken sentences in script order (may be empty)


@dataclass
class TimedSentence:
    index: int  # position in AlignItem.sentences
    sentence: Sentence
    onset: float  # first character (seconds from file start)
    offset: float  # last character
    score: float  # ctc-segmentation confidence (log-probability per character; 0 is best)


@dataclass
class ItemAlignment:
    order: int
    status: AlignStatus
    sentences: list[TimedSentence] = field(default_factory=list)
    window: tuple[float, float] | None = None
    retried_from_cut: float | None = None
    median_score: float | None = None
    low_share: float | None = None
    flags: list[Flag] = field(default_factory=list)
    unread: list[int] = field(default_factory=list)  # AlignItem.sentences indexes not read on air

    @property
    def onset(self) -> float | None:
        return self.sentences[0].onset if self.sentences else None

    @property
    def offset(self) -> float | None:
        return self.sentences[-1].offset if self.sentences else None


# --- checks (spec 5-3-1) -------------------------------------------------------------------------


def score_stats(scores: list[float]) -> tuple[float, float]:
    arr = np.asarray(scores, dtype=float)
    return float(np.median(arr)), float((arr < LOW_SCORE).mean())


def low_confidence(scores: list[float]) -> bool:
    median, share = score_stats(scores)
    return median < LOW_SCORE or share > LOW_SHARE


def duration_off(aligned: float, planned: float | None) -> bool:
    return bool(planned) and abs(aligned / planned - 1) > DURATION_TOLERANCE


def plausible(sentences: list[TimedSentence], planned: float | None) -> bool:
    return not low_confidence([s.score for s in sentences]) and not duration_off(
        sentences[-1].offset - sentences[0].onset, planned
    )


def heard(lp: LogProbs, sentences: list[TimedSentence], tokens: dict[int, str]) -> bool:
    """The text was placed where the model hears speech (see HEARD_MIN)."""
    shares = [heard_share(lp, s, tokens[s.index]) for s in sentences]
    return float(np.median(shares)) >= HEARD_MIN if shares else False


def nonspeech_start(lp: LogProbs, t0: float) -> float | None:
    """Start of the first stretch of at least NONSPEECH_SECONDS without a heard syllable after t0."""
    f0 = lp.frame(t0)
    ids = lp.lpz[f0:].argmax(axis=1)
    speech = ids != lp.blank
    if lp.vocab:
        bar = [k for k, v in enumerate(lp.vocab) if v == "|"]
        if bar:
            speech &= ids != bar[0]
    need = int(NONSPEECH_SECONDS / lp.frame_sec)
    run = 0
    for k, sp in enumerate(speech):
        run = 0 if sp else run + 1
        if run >= need:
            return lp.offset + (f0 + k - need + 1) * lp.frame_sec
    return None


def syllables(tokens: str) -> int:
    return sum(1 for ch in tokens if ch != "|")


def heard_share(lp: LogProbs, s: TimedSentence, tokens: str) -> float:
    """Share of the sentence's syllables the model hears where it was placed (greedy decode)."""
    n = syllables(tokens)
    return lp.syllables_between(s.onset, s.offset) / n if n else 1.0


def partial_read(
    lp: LogProbs,
    sents: list[TimedSentence],
    spoken: list[tuple[int, Sentence, str]],
    window: tuple[float, float, tuple[str, float] | None],
    planned: float | None,
    full_search: bool,
) -> tuple[list[TimedSentence], list[int]] | None:
    """The anchor read less than the script: (sentences that were read, indexes of the unread ones).

    None unless the first sentence was clearly read, at least one later sentence was clearly not
    (aligned onto near silence), and the read sentences align plausibly on their own. Scores are
    judged on the median only: a sentence read with a phrase left out scores low by itself."""
    heard = [heard_share(lp, s, tok) for s, (_, _, tok) in zip(sents, spoken, strict=True)]
    keep = [k for k, h in enumerate(heard) if k == 0 or h >= UNREAD_HEARD]
    if len(keep) == len(spoken) or heard[0] < FIRST_READ_HEARD:
        return None
    kept = [spoken[k] for k in keep]
    w0, w1, guard = window
    try:
        raw = align_texts(lp, w0, w1, ([guard[0]] if guard else []) + [tok for _, _, tok in kept], full_search)
    except TooLittleAudio:
        return None
    raw = raw[1:] if guard else raw
    read = [TimedSentence(i, s, on, off, sc) for (i, s, _), (on, off, sc) in zip(kept, raw, strict=True)]
    median, _ = score_stats([s.score for s in read])
    if median < LOW_SCORE or read[0].score < LOW_SCORE:
        return None
    if heard_share(lp, read[0], kept[0][2]) < FIRST_READ_HEARD:
        return None
    if any(heard_share(lp, s, tok) < READ_HEARD for s, (_, _, tok) in zip(read, kept, strict=True)):
        return None
    length = read[-1].offset - read[0].onset
    if planned and length > planned * (1 + DURATION_TOLERANCE):
        return None
    if lp.end - read[-1].offset < PARTIAL_TAIL:
        return None  # the recording ends in the middle of the item, not the anchor leaving text out
    return read, [spoken[k][0] for k in range(len(spoken)) if k not in keep]


# --- text ----------------------------------------------------------------------------------------


def to_tokens(text: str, vocab: set[str], pronunciations: dict[str, str] | None = None) -> str:
    """Spoken Hangul with `|` for word gaps, keeping only tokens the model knows."""
    spoken = to_spoken_hangul(text, pronunciations)
    return "".join(ch for ch in spoken.replace(" ", "|") if ch in vocab)


# --- ctc-segmentation ----------------------------------------------------------------------------


class TooLittleAudio(Exception):
    """The window holds less audio than the text needs."""


def align_texts(lp: LogProbs, t0: float, t1: float, texts: list[str], full_search: bool) -> list[tuple[float, float, float]]:
    """(onset, offset, score) per text inside [t0, t1)."""
    rows, start = lp.window(t0, t1)
    cfg = CtcSegmentationParameters()
    cfg.char_list = list(lp.vocab)
    cfg.index_duration = lp.frame_sec
    cfg.blank = lp.blank
    cfg.space = "|"
    # ctc-segmentation searches a band around the evenly spread diagonal. With a long unrelated
    # stretch before the text (first item) the band must cover the whole window.
    cfg.min_window_size = max(MIN_WINDOW_FRAMES, rows.shape[0]) if full_search else MIN_WINDOW_FRAMES
    gt_mat, utt_begin = prepare_text(cfg, texts)
    try:
        timings, char_probs, _ = ctc_segmentation(cfg, rows, gt_mat)
    except AssertionError as e:  # "Audio is shorter than text!"
        raise TooLittleAudio(str(e)) from e
    segs = determine_utterance_segments(cfg, utt_begin, char_probs, timings, texts)
    out = []
    for i, (_a, _b, score) in enumerate(segs):
        onset = float(timings[utt_begin[i] + 1])
        offset = float(timings[utt_begin[i + 1] - 1])
        out.append((start + onset, start + offset, float(score)))
    return out


# --- the walk ------------------------------------------------------------------------------------


def align_rundown(
    lp: LogProbs,
    items: list[AlignItem],
    cuts: list[float],
    *,
    start: float | None = None,
    pronunciations: dict[str, str] | None = None,
) -> list[ItemAlignment]:
    """Align every item in rundown order. `cuts` are scene-cut times (seconds)."""
    vocab = set(lp.vocab)
    cut_arr = np.asarray(sorted(cuts), dtype=float)
    cursor = lp.offset if start is None else max(lp.offset, start)
    guard: tuple[str, float] | None = None  # previous item's last sentence (tokens, onset)
    skipped = 0.0  # planned seconds of script-less items since the last aligned item
    results: list[ItemAlignment] = []

    for it in items:
        spoken = [(i, s, to_tokens(s.text, vocab, pronunciations)) for i, s in enumerate(it.sentences)]
        spoken = [x for x in spoken if x[2]]
        if not spoken:
            # Title, headlines, bridge VCR: no script but air time. Widen the next window.
            skipped += it.planned_seconds or 0
            results.append(ItemAlignment(it.order, AlignStatus.NO_SCRIPT))
            continue
        texts = [x[2] for x in spoken]
        dur = it.planned_seconds or it.estimated_seconds or DEFAULT_ITEM_SECONDS
        w0 = max(lp.offset, guard[1] - GUARD_LEAD) if guard else cursor
        extra = skipped + (PREAMBLE_ALLOWANCE if guard is None else 0.0)
        w1 = w0 + (dur + extra) * WINDOW_SLACK + WINDOW_MARGIN
        skipped = 0.0
        first = guard is None

        def timed(raw: list[tuple[float, float, float]], spoken=spoken) -> list[TimedSentence]:
            return [TimedSentence(i, s, on, off, sc) for (i, s, _), (on, off, sc) in zip(spoken, raw, strict=True)]

        tokens = {i: tok for i, _, tok in spoken}

        def ok(cand: list[TimedSentence], planned=it.planned_seconds, tokens=tokens) -> bool:
            return plausible(cand, planned) and heard(lp, cand, tokens)

        try:
            wt = ([guard[0]] if guard else []) + texts
            raw = align_texts(lp, w0, w1, wt, full_search=first)
            sents = timed(raw[1:] if guard else raw)
        except TooLittleAudio:
            results.append(ItemAlignment(it.order, AlignStatus.NOT_FOUND, window=(w0, w1), flags=[Flag.NOT_FOUND]))
            continue

        retried = None
        window = (w0, w1, guard)  # where `sents` came from
        if not ok(sents):
            last = -1e9
            for c in cut_arr[(cut_arr > w0) & (cut_arr < w1 - dur)]:
                if c - last < RETRY_MIN_GAP:
                    continue
                last = float(c)
                try:
                    cand = timed(
                        align_texts(
                            lp, c - RETRY_BEFORE_CUT, c + dur * WINDOW_SLACK + WINDOW_MARGIN, texts, full_search=first
                        )
                    )
                except TooLittleAudio:
                    break
                if ok(cand):
                    sents, retried = cand, float(c)
                    window = (c - RETRY_BEFORE_CUT, c + dur * WINDOW_SLACK + WINDOW_MARGIN, None)
                    break

        # Shorter windows (2026-12-01): ctc-segmentation can pin the text to the end of a window that
        # ends in music (11-30 뉴스데스크: the bumper after the last brief; window end ≤ 1125 s → item 13
        # at 1064–1091 s, end in the music → 1122–1129 s). Only for items still implausible.
        attempts = [(sents, window)]
        ends: list[float] = []
        if not ok(sents):
            # The window ended before music or other stretch without speech (2026-12-03), then shorter ones
            quiet = nonspeech_start(lp, w0 + dur * NONSPEECH_AFTER)
            if quiet is not None:
                ends.append(quiet + 1.0)
            ends += [w0 + dur * slack + margin for slack, margin in SHORT_WINDOWS]
            for w1s in ends:
                if w1s >= w1 or w1s <= w0 + dur * NONSPEECH_AFTER:
                    continue
                try:
                    raw = align_texts(lp, w0, w1s, wt, full_search=first)
                except TooLittleAudio:
                    continue
                cand = timed(raw[1:] if guard else raw)
                attempts.append((cand, (w0, w1s, guard)))
                if ok(cand):
                    sents, window = cand, (w0, w1s, guard)
                    break

        unread: list[int] = []
        if not ok(sents):
            for cand, win in attempts:  # longest window first
                part = partial_read(lp, cand, spoken, win, it.planned_seconds, first)
                if part is not None:
                    sents, unread = part
                    break

        cursor = sents[-1].offset
        last_tokens = next(tok for i, _, tok in spoken if i == sents[-1].index)  # last read sentence
        guard = (last_tokens, sents[-1].onset)
        median, share = score_stats([s.score for s in sents])
        flags = []
        if unread:
            flags.append(Flag.SCRIPT_PARTIAL)  # partial_read checked the scores and the length
        else:
            if median < LOW_SCORE or share > LOW_SHARE or not heard(lp, sents, tokens):
                flags.append(Flag.LOW_CONFIDENCE)
            if duration_off(sents[-1].offset - sents[0].onset, it.planned_seconds):
                flags.append(Flag.DURATION_MISMATCH)
        results.append(
            ItemAlignment(
                it.order,
                AlignStatus.ALIGNED,
                sentences=sents,
                window=(w0, w1),
                retried_from_cut=retried,
                median_score=median,
                low_share=share,
                flags=flags,
                unread=unread,
            )
        )
    return results


def signoff_index(sentences: list[TimedSentence]) -> int | None:
    for k in range(len(sentences) - 1, -1, -1):
        if sentences[k].sentence.kind == SentenceKind.SIGNOFF:
            return k
    return None
