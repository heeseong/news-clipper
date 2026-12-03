# Alignment PoC results

## 2026-11-11 뉴스데스크 (golden set #1)

Recording: 20:04, 320x240, 29.97 fps, mono. The program starts at ~1:52 after
another news segment (title 1:59.9, headlines until 2:50, first anchor shot 2:50.4).
The recording ends before the program does (items 15+ are not in it).

Model: `kresnik/wav2vec2-large-xlsr-korean` (Hangul-syllable CTC), CPU, 4 threads.
Log-probs for 18.4 min of audio took 172 s (~6.4x real time).
Alignment: `ctc-segmentation`, item by item along the rundown, starting from
100 s with no explicit program-start detection; the headline section was skipped
correctly.

| Report | Lead start vs speech | Sign-off end vs speech | Clip start vs anchor cut | Clip end vs next cut |
|---|---|---|---|---|
| 2 | -0.48 s | +1.82 s | +1 frame | -½ frame |
| 3 | -0.48 s | -0.41 s | +1 frame | -½ frame |
| 4 | -0.49 s | +1.48 s | +1 frame | -½ frame |
| 6 | +0.04 s | +0.02 s | +1 frame | -½ frame |

(Speech start/end references come from silencedetect and are approximate, about ±0.3 s.)

Findings
- Lead start alignment is reliable. Snapping to the anchor-shot cut just before it
  gives the exact clip start.
- The sign-off end can overrun into the next item by up to ~2 s (CTC segmentation
  lets a window's last sentence absorb trailing audio). Ending the clip at the
  next item's anchor-shot cut, found from the next item's lead start, is exact.
- Scene threshold 0.3 missed 2 of 8 anchor cuts; 0.1 found all of them.
- The detected cut frame can be a one-frame blend: start = cut + 1 frame,
  end = cut - ½ frame.
- Frame-accurate rendering needs an output-side duration (`-ss A -i IN -t D`);
  input-side `-to` kept one extra frame.
- Sentence scores for correct alignments ranged from -1.2 to -4.0. A
  LOW_CONFIDENCE threshold needs negative examples (deliberately wrong scripts)
  before it can be set.

## 2026-11-02 뉴스데스크 (golden set #2)

Recording: 17:21, same format. It starts directly with the title (no preceding
news). Different (male) anchor. 27 rundown items; the cue sheet print-out spans
two pages. Reports: 2, 3, 5, 6 (6 is a 광주MBC package). Reference cuts were
labelled frame by frame before running the aligner. Log-probs: 228 s for 17.4 min.

First run (method as of golden set #1): 2 of 4 reports correct at both ends.

| Problem | Cause | Fix |
|---|---|---|
| Report 2 start 3.4 s after the anchor cut | Anchor greeted viewers (53.9-56.4 s) before the lead; greeting is not in the script | No cut right before the lead: start in the silence before the lead. Reference corrected to that point |
| Report 6 start 2.9 s early; report 5 end 3 s early | Anchor did not read the lead's first words as written; the aligner parked them in the 1.8 s silence before the lead (sentence score -2.9, not flagged) | If the first-character onset is inside a silence, move it to the silence end and flag `LEAD_ONSET_IN_SILENCE` |
| Leads ~0.5 s early (also on #1) | ctc-segmentation pads sentence bounds (first char - 0.5 s) and lets the first sentence of a window absorb leftover audio | Use first/last character timestamps; align the previous item's last sentence as a guard |
| `KIA` read as 케이아이에이 | Spelled letter by letter | Pronunciation dictionary (KIA -> 기아, …) |
| `[영상] 홈런` kept as a sentence | 광주MBC script uses bracket directives | Parser strips `[...]` |

After the fixes, both golden sets:

| Broadcast | Report | Clip start | Clip end |
|---|---|---|---|
| 11-02 | 2 | lead silence (greeting skipped) | next anchor cut -½ frame |
| 11-02 | 3, 5 | anchor cut +1 frame | next anchor cut -½ frame |
| 11-02 | 6 | anchor cut +1 frame (flag: LEAD_ONSET_IN_SILENCE) | next anchor cut -½ frame |
| 11-11 | 2, 3, 4, 6 | anchor cut +1 frame | next anchor cut -½ frame |

16/16 boundaries match the reference. On 11-11, lead onsets are now within
0.02 s of the speech start for 3 of 4 reports (+0.54 s for one).
Caveat: 11-02 is no longer an unseen test; the fixes were made after seeing it.

### Wrong-script test (detecting misalignment)

Each 11-02 report window aligned with its own script vs. each 11-11 report script:

| | Median sentence score | Sentences below -5 |
|---|---|---|
| Correct script (4) | -2.7 to -3.1 | 0-10% |
| Wrong script (16) | -7.2 to -10.8 | 88-100% |

The minimum sentence score does not separate them (a correct script reached
-9.6 on a mis-transcribed interview line). Proposed rule: `LOW_CONFIDENCE`
when the median is below -5 or more than 30% of sentences are below -5.

## 2026-11-03 큐시트 + 2026-11-04 녹화본 (mismatched pair)

The supplied recording (`…20261104…mp4`) was the 11-04 broadcast; its headlines
and reports do not appear in the 11-03 cue sheet. Used as a real-world test of
mismatch detection, with no tuning.

| Item | Median score | Below -5 | Aligned / planned length | Flags |
|---|---|---|---|---|
| R2 | -4.30 | 32% | 0.34 | LOW_CONFIDENCE, DURATION_MISMATCH |
| R3 | -8.11 | 100% | 0.21 | LOW_CONFIDENCE, DURATION_MISMATCH |
| R4 | -7.50 | 96% | 0.48 | LOW_CONFIDENCE, DURATION_MISMATCH |
| R5 | -8.25 | 100% | 0.40 | LOW_CONFIDENCE, DURATION_MISMATCH |
| S18 | -3.62 | 0% | ~0.5 | DURATION_MISMATCH only (aligned over a recap card) |

- All 4 reports were rejected; no wrong clip would reach upload.
- The score rule alone was marginal for R2 (32% vs. the 30% limit) and missed
  S18. The length ratio separates far better: correct reports on 11-02/11-11
  are 0.98-1.04 of the planned length, mismatched ones 0.21-0.48.
- Both checks together: 0 false accepts among reports here, 0 false rejects
  among the 7 correct reports of 11-02/11-11 (short briefs at the very end of
  a truncated recording are flagged, which is correct).

## 2026-11-04 뉴스데스크 (golden set #3, blind)

Same recording as the mismatched pair above, now with its own cue sheet.
~110 s of another newscast, title, headlines, then a 65 s script-less bridge
VCR (의대 타임라인 브릿지) before the first report. 5 reports (3, 4, 6, 7, 8);
report 3 opens with an anchor greeting. Reference cuts labelled before running.

Blind run (code unchanged since golden set #2): **8/10 boundaries correct**.
Report 3 was placed over the headlines/bridge (172-228 s instead of 239-344 s)
but flagged DURATION_MISMATCH, so no wrong clip would have been produced.

Cause: when a window starts well before the item, ctc-segmentation crams the
whole text into the audio that comes first (727 characters into 31 s). Starting
the window at 230 s gives the right answer. Sentence scores did not show it;
the duration check did. The headlines also repeat the lead's first sentence
almost verbatim.

Fix: when an alignment fails the plausibility checks (LOW_CONFIDENCE or
DURATION_MISMATCH), retry with the window starting at each later scene cut and
keep the first plausible result. Script-less items (title, bridge) also widen
the next window by their planned length.

After the fix: 10/10 on 11-04 (report 3 starts in the silence after the
greeting, 238.993 s vs. 238.99 s), no change on 11-02 and 11-11, and the
mismatched pair is still fully rejected (the retries did not produce a false
accept).

## 2026-11-05 뉴스데스크 (golden set #4, blind)

~125 s of another newscast, title, headlines, studio wide shot, then the first
report; the anchor's greeting starts over the wide shot. 5 reports (2, 3, 5, 6, 7).
Reference labelled before running; code unchanged since golden set #3.

Blind run: **9/10 boundaries correct, 1 wrong and not flagged.** Report 2's lead
onset was exact (188.45 s), but the clip start snapped to the anchor cut 1.8 s
earlier, which falls inside the greeting, so the clip would open with ~1.3 s of
"…뉴스데스크입니다".

Fix: after choosing the anchor cut, check whether the acoustic model hears speech
(>= 4 syllables) between the cut and the silence before the lead; if so it is a
greeting, so start in that silence instead. A loudness-only check was tried first
and is not enough (music would count as speech).

This also showed that **11-11 report 2 had the same greeting tail** ("…뉴스…습니다"
between the cut and the lead); its reference had been set to the anchor cut before
the greeting rule existed and was corrected to the silence before the lead.

### Totals (after all fixes)

| Golden set | Upload reports | Boundaries correct | First run |
|---|---|---|---|
| 11-11 | 4 | 8/8 | 8/8 (reference later corrected for a greeting tail) |
| 11-02 | 3 (+1 other-station, excluded) | 6/6 | 2 of 4 reports wrong; fixed after seeing it |
| 11-04 | 5 | 10/10 | blind 8/10, both errors flagged |
| 11-05 | 5 | 10/10 | blind 9/10, 1 error not flagged (greeting) |
| 11-03 cue + 11-04 video | 4 | all rejected | mismatch detection |

Every broadcast so far opened its first report with an anchor greeting; that is
the case that broke the rules most often.

## Real MARS-L API scripts (2026-11-04)

The 11-04 golden set was re-run with the real IF_MARSL_003 response instead of
scripts converted from the PDF print-out (no title/bridge items in the API, so
item numbers shift by 2). Planned lengths came from the API
(`ancMentCttTime + artclCttTime + artclExtTime`, which matches the print-out's
시간 column for 22/22 items). Result: 10/10 boundaries, identical to the PDF run.

Reproduce (data under eval/data/ is not committed):

```bash
python eval/poc/compute_logits.py DATA/align.wav DATA/lpz_kresnik.npz --start 100
ffmpeg -i DATA/recording.mp4 -an -vf "select='gt(scene,0.1)',showinfo" -f null - 2>&1 \
  | grep -o "pts_time:[0-9.]*" | cut -d: -f2 > DATA/scenes_ff10.txt
python eval/poc/align_poc.py DATA
```

## 2026-11-16 뉴스데스크 (golden set #5, blind, service code)

First broadcast run through the service alignment (`backend/app/align`, M3) instead of the PoC
script, with the real MARS-L API cue sheet (#2087663, 25 items) and no tuning.
Recording 20:12, 320x240, 29.97 fps; it starts with ~98 s of another newscast, then headlines
(~98-160 s), and ends during item 14 (the cue sheet plans 22:15). 5 upload reports (1, 3, 4, 5, 6).
Log-probs: 252 s for 20.2 min of audio (4 cores).

Reference labelled before running (`ground_truth.json`): scene cuts checked on frames, lead and
sign-off positions from the model's greedy transcript (no script) and silencedetect. Report 1's
greeting ("…목포MBC 뉴스데스크입니다", 161.4-163.6 s) starts over the studio wide shot and the anchor
cut (162.46 s) falls inside it, as on 11-05: its reference is a range, the silence between the
greeting and the lead (163.606-164.582 s). `score_alignment.py` gained range references for this.

| Report | Clip start | Clip end | Verdict |
|---|---|---|---|
| 1 | 164.082 (in the silence after the greeting) | S2 anchor cut -½ frame | ok |
| 3, 4, 5, 6 | anchor cut +1 frame | next anchor cut -½ frame | ok |

**10/10 boundaries correct on the first (blind) run**; sentence-score medians -2.6 to -3.0 for the
reports. Distracting cuts next to the right ones were handled (292.8 inside the previous brief's
footage, 409.8 and 737.4 footage cuts around the sign-off).

Observations (briefs only, no clip affected; rules not changed):
- Brief 12: LOW_CONFIDENCE (median -4.2, 50 % below -5) on number-heavy sentences. `5.8%` is
  spelled 오점팔, the anchor reads [오쩜팔] (the model hears 쩜). A decimal-point reading rule may help.
- Brief 13 was placed in the last 10 s of the recording (flagged LOW_CONFIDENCE + DURATION_MISMATCH)
  though it is at 1127-1157 s; aligned alone in [1124, 1160] it scores -2.6 to -3.0. Its window
  runs past the program into ~25 s of unrelated audio at the end of the recording (1186-1212 s),
  and the text is crammed there: the same effect as the headline cramming of 11-04, at the end of
  the window. Brief 14 (in the recording, 1161-1183 s) became NOT_FOUND after it. The retry from
  later cuts does not help here because every retry window also reaches the end of the recording.

## 2026-11-19 뉴스데스크 (golden set #6, blind, service code)

Same procedure as 11-16. Cue sheet #2087976 (2판, 23 items) from the API; recording 21:13,
~98 s of another newscast, headlines until ~151 s, ends after item 15. 5 upload reports
(1, 2, 4, 5, 6). Log-probs: 182 s for 21.2 min.

- Report 1: again a greeting begun over the studio wide shot with the anchor cut (153.52 s)
  inside it; reference = silence between greeting and lead (154.215-155.152 s).
- Report 4's script has no ◀리포트▶/◀END▶ markers (parse warning NO_REPORT_SECTION); the sign-off
  is still found and the alignment is unaffected.
- Footage cuts just before each sign-off (725.99, 840.57, 946.85) and inside the previous brief's
  footage (506.37) were not taken.

**10/10 boundaries correct on the first (blind) run** (start: silence / anchor cut +1 frame,
end: next anchor cut -½ frame); report sentence medians -2.4 to -2.8.

Observation (briefs only): brief 14 (weather, at 1199-1228 s) was aligned into the unrelated audio
at the end of the recording (1256-1272 s) and flagged, and brief 15 (in the recording) after it:
the same end-of-window cramming as 11-16, now seen twice. It would matter only for a report near
the end of a truncated recording.

Parser: the title prefix `대체)` (desk mark, replacement version) was read as a station name
(source "대체" on brief 12); added to the editorial prefixes.

### Totals with the service code

| Golden set | Upload reports | Boundaries correct (blind first run) |
|---|---|---|
| 11-16 | 5 | 10/10 |
| 11-19 | 5 | 10/10 |

## Straight briefs added to the upload targets (2026-11-20)

The user extended the upload targets to own-station straight briefs (형식 S); the boundary rules
are the same as for reports, ending at the last sentence instead of a sign-off. 11-16 and 11-19
re-scored: reports unchanged (10/10 each). Briefs had no reference fixed beforehand, so they were
checked after seeing the result (**not blind**): of the 14 briefs inside the recordings that got an
automatic range, all start and end inside a silence (no speech cut), 14/14 start on the anchor-shot
cut (+1 frame) and 12/14 end on the next anchor cut (-½ frame), checked on frames. The other two
(11-19 S12, S13) end at last sentence + 0.4 s in the middle of the brief's footage: the next anchor
cut is more than 3 s after the speech (S12: 2.6 s of silent footage after the speech; S13: the next
item was not aligned). Briefs near the end of a truncated recording were rejected as before.

Follow-up (user decision): a brief now also ends at the next anchor cut when it is more than 3 s
(up to 10 s) after the last sentence and the model hears no speech in between (< 4 syllables);
its length check stops at the last sentence + 0.4 s. Reports keep the ±3 s rule. Re-scored: reports
10/10 on 11-16 and 11-19 (unchanged); 11-19 S12 now ends on the next anchor cut (1165.213 s,
S13 starts at 1165.263 s). S13 still ends at its last sentence + 0.4 s because item 14 was not aligned.

## 2026-11-30 뉴스데스크 (production server, first HD run, not blind)

First recording on the production server (Mac Pro 2013, Ivy Bridge, no AVX2; `ALIGN_THREADS=10`):
`20261130_뉴스데스크 녹화(…).mxf`, 1080i 29.97, 18:50, 7.9 GB. No ground truth was written beforehand;
the reviewer checks the ranges in the editor (plan.md M9 method (가)).

- Times: proxy + scenes 4:13, alignment audio 7.6 s, cue sheet 0.6 s, alignment 10:36 (includes the
  first download of the 1.2 GB model), metadata 0.4 s, thumbnails 2:27 → review ready 17:16 after upload.
- Cue sheet 2088756 (version 1): 22 items, all own R/S (4 reports incl. a pre-produced 데스크 대담, 18 briefs).
- Items 1–12 ALIGNED with normal scores (median −2.3 … −3.5) and no duration mismatch; every range was
  set automatically (start: silence/scene, end: next item's anchor cut; 12 ends on its last sentence).
- Items 13–22: the user confirmed **13 and 14 aired** (17:40–18:34), 15–22 did not (spare briefs).
  13 and 14 were squeezed into the last 8 s (scores −5.3, −9.9, LOW_CONFIDENCE + DURATION_MISMATCH) and
  15–22 NOT_FOUND: none was cut automatically, but 13 should have been.
  - `eval/tools/hear.py` on the server (greedy transcript of the cached log-probs): 13 and 14 are clearly
    heard at 17:40–18:08 and 18:10–18:33, then near silence to the end (18:50).
  - Cause: log-probs are computed in 20 s chunks and the last chunk (1120–1130 s) was only 10 s of
    near silence. The model normalises each input on its own, so that chunk came out flat (best
    non-blank log-prob about −4 per frame against −15…−24 in the quiet frames just before) and
    ctc-segmentation found it cheaper to put item 13's text there than on its speech. Reproduced in
    the session with the server's log-probs from 1050 s (`lp1_tail.npz`): window ending ≤ 1120 s →
    13 at 1064–1091 s, window ending past 1120 s → 1122–1130 s exactly as on the server.
  - Fix (`align/acoustic.py`, METHOD_VERSION 2): the last chunk reaches back so the model always hears a
    full chunk; caches made by the old method are recomputed. Simulated by giving the tail the values of
    the quiet frames before it: 13 aligns at 1064.2–1090.8 s (median −3.74, plausible), 14 stays
    LOW_CONFIDENCE (median −6.35) because the anchor read it differently from the script — skipped
    "강진군 282곳, 진도군 102곳" and the whole third sentence — so its unread sentence lands in silence
    (−10.1). The user decided (2026-12-01) that such items should be cut by what was read, with the
    description left as the script: `aligner.partial_read` drops sentences the model hears < 30 % of
    where they were placed and re-aligns the rest (flag SCRIPT_PARTIAL). On the simulated tail: 13
    ALIGNED (1064.2–1090.8), 14 SCRIPT_PARTIAL, unread = [2], 1091.3–1116.6 s (median −4.65), 15 and
    16 still rejected. To check on the server after deploying: upload the recording again.
  - Golden set: only the last < 20 s of each recording changes (after the closing), so item
    boundaries are not expected to move; not re-run (recordings not in the session).
- Script parsing found two problems, fixed in `newsroom/script_parser.py` (2026-12-01):
  - Item 1 (리포트) has no ◀리포트▶ marker: the reporter's text follows "박영훈 기자가 취재했습니다."
    directly, so it was a brief (brief thumbnail). Now: with ◀앵커▶ but no ◀리포트▶, everything after
    the intro is the report when a sign-off follows (warning `REPORT_MARKER_MISSING`).
  - CG directives the prefix pattern missed: `통c.g]`, `통c/g]`, `c g]`, `반투명 CG]` (space), `그래픽1]`,
    and the closing `]` at the end of a CG block. They were read as "씨지" syllables (item 4's lowest
    sentence score, −4.67, is one of them).
  - Golden set impact, checked by parsing every 뉴스데스크/뉴스투데이 script of the golden dates with the
    old and new parser (MARS-L API): sentence text changes only in 11-05 ND #5 (`반투명 CG]` removed) and
    11-19 ND #4 (`c g]`), #5 (`그래픽1]`, `그래픽2]`) — non-spoken prefixes inside the report body, not the
    lead or the sign-off that set the boundaries. Report section inferred for 11-19 ND #4, 11-16 NT #2,
    11-19 NT #3 (all reports). The golden set was **not** re-run (recordings not in the session).

### Brief thumbnails on HD frames (2026-12-01)

The user saw a brief (11-30 #10) whose "first caption" thumbnail had no caption. The 72 candidate
frames of job 1 (1280×720 from the HD original) were labelled by eye (title caption / interview
subtitle / none) and the caption score re-measured. The edge/stroke score (tuned on 320×240 copies)
gave 1.0 to frames with grass, a ploughed field or a graphic and no caption, 0.76 to #10's frame
(lawn + sign-language inset), and < 0.5 to 8 frames with the caption. The station's title caption is
a white plate with dark navy text whose top ~12 rows (of 720) are plain white, left of the
sign-language inset. `thumbnails.candidates.title_plate` looks for that plate: on the 71 frames,
title caption 54/54 found, no-title-caption 17/17 (5 interview subtitles among them) not found.
The stroke score now only orders candidates (× 0.45, below CAPTION_ON). If the station changes its
caption graphic, the plate constants (`PLATE_*`) are what to re-measure. Not yet checked on a new run
(the brief scan needs the recording): upload again and look at the first candidate of each brief.

### Items 13–14 on the server after the chunk fix: still wrong — the real cause (2026-12-01)

Job 4 (same recording, new code, log-probs METHOD_VERSION 2) still put 13 and 14 at 1122–1129 s.
The full-length last chunk did not help: the session's simulation had replaced the tail with the
values of quiet frames, but the tail is **music** (the closing bumper "잠시 후 계속됩니다 / 오늘의
주요뉴스", −34 dB against −32…−33 dB for speech, greedy decode blank). The model's output there stays
flat (best non-blank about −4 per frame). On job 4's log-probs: item 13's window ending ≤ 1125 s →
1064.2–1090.8 s (median −3.74); ending at ≥ 1126 s (inside the music) → the text is pinned to the
window end (1120–1129 s). Why ctc-segmentation does this was not worked out: a synthetic uniform flat
stretch does not reproduce it.

Fix: after the cut retries, implausible items are aligned again in shorter windows
(`aligner.SHORT_WINDOWS`: start + planned × 1.5 + 30/15/5 s, then × 1.2 + 5 s), and partial_read
tries every attempt. On job 4's log-probs: 13 ALIGNED 1064.2–1090.8 s, 14 SCRIPT_PARTIAL (third
sentence unread) 1091.3–1116.6 s, 15 rejected. The chunk change (METHOD_VERSION 2) stays; it is
harmless but was not the cause. Open: 13's lead was read as "지난 9일 KDC인프라와…" instead of
"신안군이 KDC인프라와…", so its first matched word is at 1064.2 s; whether the clip start reaches back to
the anchor cut (~1060 s) depends on the scene cuts (START_SNAP −3 s) — to check with job 4's scenes.

With job 4's scene cuts and silences (`plan_clips` on the log-probs from 1050 s): 13 = 1063.43–1090.34 s
(start at the cut 1063.40; the audio is silent 1060.1–1064.3 s, so nothing is cut off; end before 14's
anchor cut), 14 = 1090.39–1113.90 s. 14's last read sentence was stretched to 1116.6 s over the silence
(speech ends 1111.4 s, cut to the closing bumper at 1113.91 s): for SCRIPT_PARTIAL items a cut inside
the last sentence with nothing said after it now ends the clip (`end_snap = tail_cut`).

## 2026-11-23 뉴스데스크 (production server, job 9): a brief placed on the bumper music passed

Recording 23:18. Items 1–12 aligned. Item 13's first window reached into the closing bumper
(1337.6–1395.6 s: "잠시 후 계속됩니다", music, no scene cut) and failed; a cut retry then put it on the
music at 1341–1373 s with median −2.2, which passed the score and length checks: an automatic range
on the bumper. 14 followed at 1381–1394 s (DURATION_MISMATCH). From the cuts and silences, 13 most
likely aired 1267–1302 s and 14 1306–1334 s (silences of 3.7 s and 3.2 s after them; to confirm).
Music comes out flat, so text placed on it scores well but is not heard. User (2026-12-03):
music-only stretches are never needed in a clip.
- Fix (`aligner`): an alignment must also be heard (median share of syllables heard where each
  sentence was placed ≥ HEARD_MIN 0.3; correct alignments 0.8–1.0, music ≈ 0), else it is rejected;
  after the cut retries, a window ending before the first stretch of ≥ 8 s with no heard syllable
  (starting after half the planned length) is tried, then the shorter windows.
- On job 4's log-probs (11-30) the results stay the same (13 aligned, 14 SCRIPT_PARTIAL, 15 rejected).
  Job 9 on its own log-probs (from 1215 s), cuts and silences (`plan_clips`, item 12 onwards):
  12 = 1228.1–1266.1 s, **13 = 1266.2–1304.7 s** (anchor cut → 14's anchor cut; aligned 1267.1–1302.1,
  median −3.00), **14 = 1304.7–1334.6 s** (aligned 1305.8–1334.2, median −3.92), 15 (did not air)
  rejected: placed on the music with median −2.11 but not heard. Matches the estimate from cuts and
  silences (13 ≈ 1267–1302, 14 ≈ 1306–1334); the aired times are still to be confirmed by the user.
