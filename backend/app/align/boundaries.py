"""Report clip boundaries from the alignment (spec 5.5 5-2, 5-3).

Ported from eval/poc/align_poc.py. Start:
1. lead onset = first character of the lead's first sentence; if it falls inside a silence, the
   script's first words were not read as written: move it to the silence end (LEAD_ONSET_IN_SILENCE);
2. the latest scene cut in [onset - 3 s, onset + 0.5 s] (the anchor shot) + 1 frame (the detected
   cut frame can be a one-frame blend);
3. unless the acoustic model hears >= 4 syllables between that cut and the silence before the
   lead: a greeting, possibly begun over the studio wide shot (11-05, 11-11), so it is left out;
4. without a usable cut: inside the silence before the lead (silence end - 0.5 s), else onset - 0.3 s.
Briefs (straight items) use the same rules, ending at their last sentence instead of a sign-off.
A brief also ends at a next-item cut up to 10 s after its last sentence when the model hears no
speech in between (its footage runs on silently); a report keeps the ±3 s rule.
End: the cut that opens the next aligned item (found from that item's lead onset the same way)
- ½ frame, if it lies within ±3 s of the sign-off end; otherwise sign-off end + 0.4 s (the
sign-off, last in its window, can absorb up to ~2 s of the following audio).
A report without a sign-off (데스크대담: the script ends with the anchor's thanks, then the guest
answers off script) also ends at that cut up to NO_SIGNOFF_MAX_TAIL after its last sentence
(11-25 뉴스데스크 3번: last sentence 667.3 s, guest's "감사합니다", next anchor cut 670.7 s; the clip
ended at 667.7 s, mid-shot. 2026-12-10, not part of the PoC).
When the next spoken item was rejected (LOW_CONFIDENCE / DURATION_MISMATCH) or not found, its
aligned onset cannot be trusted: the next item is taken to start where speech resumes after the
silence that follows this item (within BRIEF_MAX_TAIL). 11-26 뉴스데스크 12번 was cut on air after
its first sentence and misaligned 20 s later, so 11번 ended at its last word, 2 s before the anchor
cut (2026-12-10, not part of the PoC).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .aligner import AlignStatus, Flag, ItemAlignment, duration_off, signoff_index
from .logprobs import LogProbs

START_SNAP = (-3.0, 0.5)  # cut search range around the lead onset
END_CUT_RANGE = 3.0  # next item's cut must be within this of the sign-off end
# Briefs (2026-11-20): their footage often runs on silently after the last sentence. The clip may
# reach a next-item cut further away if nothing is said in between (fewer syllables than a greeting).
BRIEF_MAX_TAIL = 10.0  # at most this long after the last sentence
NO_SIGNOFF_MAX_TAIL = 10.0  # a report without a sign-off may reach the next item's cut this far
TAIL_SPEECH_GUARD = 0.2
RESUME_SILENCE_START = (-0.3, 1.0)  # the silence after the last sentence starts within this of its end  # skip the very end of the last sentence when listening for speech
END_PAD = 0.4
GREETING_SYLLABLES = 4  # syllables between cut and lead that mean "a greeting"
SILENCE_BEFORE_LEAD = (-1.5, 0.7)  # silence end within [onset - 1.5, onset + 0.7]
SILENCE_START_BACKOFF = 0.5
NO_SILENCE_BACKOFF = 0.3
ONSET_IN_SILENCE_TOLERANCE = 0.05


@dataclass
class ClipBoundary:
    order: int
    start: float
    end: float
    start_snap: str  # scene | silence | align
    end_snap: str  # next_item_cut | align | tail_cut (a partly read item: the cut after its last words)
    lead_onset: float
    signoff_end: float
    flags: list[Flag] = field(default_factory=list)
    lead_score: float | None = None
    signoff_score: float | None = None


def refine_onset(t: float, silences: list[tuple[float, float]]) -> tuple[float, bool]:
    for a, b in silences:
        if a - ONSET_IN_SILENCE_TOLERANCE <= t < b - ONSET_IN_SILENCE_TOLERANCE:
            return b, True
    return t, False


def snap_before(t: float, cuts: np.ndarray) -> float | None:
    """Latest cut in [t - 3 s, t + 0.5 s]."""
    cand = cuts[(cuts >= t + START_SNAP[0]) & (cuts <= t + START_SNAP[1])]
    return float(cand.max()) if len(cand) else None


def clip_start(
    lead_onset: float, cuts: np.ndarray, silences: list[tuple[float, float]], lp: LogProbs, fps: float
) -> tuple[float, str]:
    cut = snap_before(lead_onset, cuts)
    gap = [
        (a, b)
        for a, b in silences
        if lead_onset + SILENCE_BEFORE_LEAD[0] <= b <= lead_onset + SILENCE_BEFORE_LEAD[1]
    ]
    if cut is not None and gap and lp.syllables_between(cut, gap[-1][0]) >= GREETING_SYLLABLES:
        cut = None  # the anchor said something else (a greeting) between the cut and the lead
    if cut is not None:
        return cut + 1.0 / fps, "scene"
    if gap:
        a, b = gap[-1]
        return max(a, b - SILENCE_START_BACKOFF), "silence"
    return lead_onset - NO_SILENCE_BACKOFF, "align"


def silent_tail(last_offset: float, cut: float, next_onset: float, lp: LogProbs) -> bool:
    """Nothing is said between a brief's last sentence and the next item's cut."""
    if not (last_offset < cut <= last_offset + BRIEF_MAX_TAIL):
        return False
    heard = lp.syllables_between(last_offset + TAIL_SPEECH_GUARD, min(cut, next_onset))
    return heard < GREETING_SYLLABLES


def speech_resumes(last_offset: float, silences: list[tuple[float, float]]) -> float | None:
    """End of the silence right after `last_offset`, if speech resumes within BRIEF_MAX_TAIL."""
    for a, b in silences:
        if last_offset + RESUME_SILENCE_START[0] <= a <= last_offset + RESUME_SILENCE_START[1]:
            return b if b <= last_offset + BRIEF_MAX_TAIL else None
    return None


def _rejected(a: ItemAlignment) -> bool:
    return a.status != AlignStatus.ALIGNED or Flag.LOW_CONFIDENCE in a.flags or Flag.DURATION_MISMATCH in a.flags


def decide_boundaries(
    alignments: list[ItemAlignment],
    upload_orders: set[int],
    report_orders: set[int],
    planned: dict[int, float | None],
    cuts: list[float],
    silences: list[tuple[float, float]],
    lp: LogProbs,
    fps: float,
) -> list[ClipBoundary]:
    """Boundaries for the aligned upload items (reports and briefs; the rest are only anchors).
    A brief has no sign-off: it ends with its last sentence (NO_SIGNOFF is for reports only)."""
    cut_arr = np.asarray(sorted(cuts), dtype=float)
    # Lead onset of every aligned item (after the silence correction): the next item's start.
    item_starts = [
        (a.order, refine_onset(a.onset, silences)[0])
        for a in alignments
        if a.status == AlignStatus.ALIGNED and a.sentences
    ]
    out: list[ClipBoundary] = []
    for a in alignments:
        if a.order not in upload_orders or a.status != AlignStatus.ALIGNED or not a.sentences:
            continue
        flags: list[Flag] = []
        lead_onset, moved = refine_onset(a.sentences[0].onset, silences)
        if moved:
            flags.append(Flag.LEAD_ONSET_IN_SILENCE)
        if Flag.LOW_CONFIDENCE in a.flags:
            flags.append(Flag.LOW_CONFIDENCE)
        partial = Flag.SCRIPT_PARTIAL in a.flags  # the read part was checked by the aligner
        if partial:
            flags.append(Flag.SCRIPT_PARTIAL)
        k = signoff_index(a.sentences)
        if k is None:
            if a.order in report_orders:
                flags.append(Flag.NO_SIGNOFF)
            k = len(a.sentences) - 1
        signoff = a.sentences[k]
        start, start_snap = clip_start(lead_onset, cut_arr, silences, lp, fps)
        end, end_snap = signoff.offset + END_PAD, "align"
        nxt = next((t for o, t in item_starts if o > a.order), None)
        following = next((x for x in alignments if x.order > a.order and x.status != AlignStatus.NO_SCRIPT), None)
        if following is not None and _rejected(following):
            nxt = speech_resumes(signoff.offset, silences) or nxt
        if nxt is not None:
            cut = snap_before(nxt, cut_arr)
            if cut is not None and (
                abs(cut - signoff.offset) <= END_CUT_RANGE
                or (a.order not in report_orders and silent_tail(signoff.offset, cut, nxt, lp))
                or (Flag.NO_SIGNOFF in flags and signoff.offset < cut <= signoff.offset + NO_SIGNOFF_MAX_TAIL)
            ):
                end, end_snap = cut - 0.5 / fps, "next_item_cut"  # stop before the blended cut frame
        if partial and end_snap == "align":
            # The last read sentence's end is often stretched over the silence after it (11-30 14번:
            # speech ends 1111.4 s, the cut to the closing bumper at 1113.9 s, aligned end 1116.6 s).
            # A cut in that stretch with nothing said after it ends the clip.
            tail_cuts = cut_arr[(cut_arr > signoff.onset) & (cut_arr < signoff.offset)]
            for cut in tail_cuts[::-1]:
                if lp.syllables_between(float(cut), signoff.offset) < GREETING_SYLLABLES:
                    end, end_snap = float(cut) - 0.5 / fps, "tail_cut"
                else:
                    break
        # A brief's length is checked on its spoken part: the silent footage tail is not counted;
        # nor the off-script tail of a report without a sign-off.
        spoken_only = a.order not in report_orders or Flag.NO_SIGNOFF in flags
        measured_end = min(end, signoff.offset + END_PAD) if spoken_only else end
        if not partial and duration_off(measured_end - start, planned.get(a.order)):
            flags.append(Flag.DURATION_MISMATCH)
        out.append(
            ClipBoundary(
                order=a.order,
                start=round(start, 3),
                end=round(end, 3),
                start_snap=start_snap,
                end_snap=end_snap,
                lead_onset=round(lead_onset, 3),
                signoff_end=round(signoff.offset, 3),
                flags=flags,
                lead_score=a.sentences[0].score,
                signoff_score=signoff.score,
            )
        )
    return out
