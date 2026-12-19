"""Routed multilingual ASR engine on top of sherpa-onnx.

Piper-style tiered catalog: a whisper-tiny spoken-language identifier routes
each audio segment to the best model for that language.

  tier 0  ja                   -> ReazonSpeech (auto; Parakeet ja selectable manually)
  tier 1  zh                   -> Paraformer-zh (best real-speech zh)
  tier 1  ko/yue               -> SenseVoice small
  tier 2  en                   -> Parakeet TDT v2 (en-only; --en-tier v3 for the
                                  multilingual model) / 24 EU langs -> v3
  tier 3  everything else      -> Omnilingual ASR 300M CTC (1600+ languages)

Models are loaded lazily on first use and, when `max_resident` is set, the
least-recently-used ones are unloaded so memory stays bounded no matter how
many languages a session wanders through.
"""
import gc
import glob
import os
import sys
import threading
import time

import numpy as np
import sherpa_onnx

import itn_cjk
from zh_digit import restore_zh_digits
from zh_space import normalize_zh_spaces

MODELS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models")
V3_MODEL_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8")
V2_MODEL_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8")
SV_MODEL_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17")
OMNI_MODEL_DIR = os.path.join(MODELS_DIR, "omnilingual-300m-ctc-int8")
WHISPER_TINY_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-whisper-tiny")
RZ_MODEL_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-zipformer-ja-en-reazonspeech-2025-01-17")
JA_PARAKEET_MODEL_DIR = os.path.join(
    MODELS_DIR, "sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8")
PJA_TIER = "pja"
AUTO_JA_TIER = "rz"
JA_FALLBACK_TIER = PJA_TIER
_STRIP_PJA_NATIVE_PUNCT = True
# paraformer-zh-2024-03-09: Mandarin bilingual (zh+en, vocab8358) int8 build
# -- fetched by scripts/download_models.py. The 2025-10-07 fine-tune was
# 四川话/川渝方言 and shredded unseen English into single spaced letters
# ("d e p c k") with digits as Chinese words ("4" -> 四); it has been
# REMOVED, do not reinstall it.
PARA_ZH_DIR = os.path.join(MODELS_DIR, "sherpa-onnx-paraformer-zh-2024-03-09")

# Japanese specialist coverage. Auto mode homes "ja" on ReazonSpeech ja-en
# zipformer (best measured real-broadcast Japanese model: CER 5.50-6.19% vs
# Parakeet ja 23.02% on the 15-clip A/B). Parakeet ja stays available as a
# manual tier and as fallback if ReazonSpeech is absent.
RZ_LANGS = {"ja"}

# Paraformer-zh beats SenseVoice on real Chinese (CER 5.6% vs 7.5%); the
# dedicated Korean zipformer is worse (30%), so ko stays on SenseVoice.
# See docs/EVAL_REAL_ZHKO.md.
PARA_LANGS = {"zh"}

# SenseVoice small coverage (built-in ITN and punctuation).
SV_LANGS = {"ko", "yue"}

# Languages covered by the Parakeet-TDT-0.6B-v3 multilingual model.
V3_LANGS = {
    "bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de", "el", "hu",
    "it", "lv", "lt", "mt", "pl", "pt", "ro", "sk", "sl", "es", "sv", "ru", "uk",
}

# Sentinel for "no specific language: keep the 1600-language omnilingual
# fallback" in the settings panel's manual model list. A real language
# code is never "omni", so it can't collide with LID output.
MANUAL_OMNI = "omni"

# Models the settings panel may pin manually. Codes are the internal tier
# names, shared by --model and POST /api/lang-mode; "omni" is the
# 1600-language generalist. Keep this next to the routing sets so a new
# tier shows up in one place.
MANUAL_MODELS = ("pz", "rz", PJA_TIER, "v2", "sv", "v3", MANUAL_OMNI)

# Language -> model migration for lid_mode.json files written by the
# earlier language-based panel (and for --mode single --lang, which stays
# supported). "en" homes on v2 by default, matching the CLI.
LEGACY_LANG_MODEL = {"zh": "pz", "ja": "rz", "en": "v2", "ko": "sv",
                     "yue": "sv", MANUAL_OMNI: MANUAL_OMNI}
LEGACY_LANG_MODEL.update({code: "v3" for code in V3_LANGS if code != "en"})


def guess_lang_from_text(text: str, default: str = "en") -> str:
    """Best-effort output-language tag for pinned models whose decoder
    doesn't report one (Parakeet v3 / Omnilingual).

    Only decides the tag used for ITN/translation routing; the transcript
    itself is unchanged. Kana wins over Han (Japanese mixes both); Han
    alone defaults to zh (yue/ja are indistinguishable without kana).
    """
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return default

    def frac(lo: str, hi: str) -> float:
        return sum(1 for c in letters if lo <= c <= hi) / len(letters)

    if frac("\u3040", "\u30ff") > 0.02:
        return "ja"
    if frac("\uac00", "\ud7af") > 0.3:
        return "ko"
    if frac("\u4e00", "\u9fff") > 0.3:
        return "zh"
    if frac("\u0400", "\u04ff") > 0.3:
        return "ru"
    if frac("\u0370", "\u03ff") > 0.3:
        return "el"
    return default


def tier_for_lang(lang: str, en_tier: str = "v2") -> str:
    """Model tier `RoutedASR._route` requests for `lang` -- pure, no model
    access (unit-testable, and used by the manual-mode residency policy to
    compute which model to keep BEFORE anything is loaded).

    "ja" homes on the auto Japanese tier (ReazonSpeech); Parakeet ja stays
    selectable manually and as a fallback when ReazonSpeech is missing. "en"
    homes on the en-only v2 by default; v3 keeps it on the multilingual model.
    A missing v2 degrades to v3 through _TIER_FALLBACK. The v2 check
    deliberately precedes the V3_LANGS membership test (en is in both sets).
    """
    if lang in RZ_LANGS:
        return AUTO_JA_TIER
    if lang in PARA_LANGS:
        return "pz"
    if lang in SV_LANGS:
        return "sv"
    if lang == "en" and en_tier == "v2":
        return "v2"
    if lang in V3_LANGS:
        return "v3"
    return "omni"

# Valid values for RoutedASR(en_tier=...) / --en-tier. "v2" (default) homes
# "en" on the en-only Parakeet TDT v2 (punctuation + capitalization built in;
# FLEURS en WER 6.6% vs v3's 10.0%, upstream #57). "v3" keeps "en" on the
# multilingual Parakeet TDT v3 model alongside the other V3_LANGS. A missing
# v2 directory degrades to v3 (see _TIER_FALLBACK), never to rz, so v2 can
# never take the en route down.
EN_TIERS = ("v3", "v2")


def resolve_en_tier(requested: str) -> str:
    """Validate an --en-tier / RoutedASR(en_tier=...) value.

    Pure function (no model access) so it's unit-testable without loading
    sherpa-onnx models."""
    if requested not in EN_TIERS:
        raise ValueError(f"unknown en_tier {requested!r}, must be one of {EN_TIERS}")
    return requested

LID_MAX_SECONDS = 4.0  # only feed the first N seconds of a segment to the LID model

# Never hand a zero-length or near-zero segment to a recognizer. Omnilingual's
# CTC graph crashes the native process on an empty waveform (0xC0000094 in
# _sherpa_onnx) and raises "Invalid input shape: {1}" on a few samples; a VAD
# flush can produce exactly such a segment during silence. 100 ms also keeps
# meaningless blips out of every other model.
MIN_DECODE_SECONDS = 0.1


def _find(model_dir: str, pattern: str) -> str:
    hits = glob.glob(os.path.join(model_dir, pattern))
    return hits[0] if hits else ""


def _strip_ja_native_punct(text: str) -> str:
    return text.translate({ord(ch): None for ch in "、。！？!?"})


def _build_parakeet_ja(threads: int):
    return sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
        model=_find(JA_PARAKEET_MODEL_DIR, "model*.onnx"),
        tokens=os.path.join(JA_PARAKEET_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
    )


def _build_reazon(threads: int, hotwords_file: str = "", hotwords_score: float = 2.0):
    # modified_beam_search: CER 8.6% -> 5.8% on real broadcast ja for +25%
    # decode time (still 37x realtime). v3/en showed no gain and stays greedy.
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=_find(RZ_MODEL_DIR, "encoder-*.int8.onnx"),
        decoder=_find(RZ_MODEL_DIR, "decoder-*.int8.onnx"),
        joiner=_find(RZ_MODEL_DIR, "joiner-*.int8.onnx"),
        tokens=os.path.join(RZ_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
        model_type="zipformer",
        decoding_method="modified_beam_search",
        hotwords_file=hotwords_file,
        hotwords_score=hotwords_score,
        modeling_unit="cjkchar",
    )


def _build_paraformer_zh(threads: int):
    return sherpa_onnx.OfflineRecognizer.from_paraformer(
        paraformer=_find(PARA_ZH_DIR, "model*.onnx"),
        tokens=os.path.join(PARA_ZH_DIR, "tokens.txt"),
        num_threads=threads,
    )


def _build_sense_voice(threads: int):
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=_find(SV_MODEL_DIR, "model*.onnx"),
        tokens=os.path.join(SV_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
        use_itn=True,
        language="",  # auto: SenseVoice has its own internal LID for its 5 langs
    )


def _build_v3_recognizer(threads: int):
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=_find(V3_MODEL_DIR, "encoder*.onnx"),
        decoder=_find(V3_MODEL_DIR, "decoder*.onnx"),
        joiner=_find(V3_MODEL_DIR, "joiner*.onnx"),
        tokens=os.path.join(V3_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
        model_type="nemo_transducer",
    )


def _build_v2_recognizer(threads: int):
    # en-only tier, opt-in (--en-tier v2 / RoutedASR(en_tier="v2")). Same NeMo
    # TDT transducer export shape as v3, just a different model directory
    # (upstream #57); punctuation and capitalization come from the model.
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=_find(V2_MODEL_DIR, "encoder*.onnx"),
        decoder=_find(V2_MODEL_DIR, "decoder*.onnx"),
        joiner=_find(V2_MODEL_DIR, "joiner*.onnx"),
        tokens=os.path.join(V2_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
        model_type="nemo_transducer",
    )


def _build_omnilingual(threads: int):
    return sherpa_onnx.OfflineRecognizer.from_omnilingual_asr_ctc(
        model=_find(OMNI_MODEL_DIR, "model*.onnx"),
        tokens=os.path.join(OMNI_MODEL_DIR, "tokens.txt"),
        num_threads=threads,
    )


def _build_lid(threads: int):
    whisper_cfg = sherpa_onnx.SpokenLanguageIdentificationWhisperConfig(
        encoder=_find(WHISPER_TINY_DIR, "tiny-encoder.int8.onnx"),
        decoder=_find(WHISPER_TINY_DIR, "tiny-decoder.int8.onnx"),
    )
    cfg = sherpa_onnx.SpokenLanguageIdentificationConfig(whisper=whisper_cfg, num_threads=threads)
    return sherpa_onnx.SpokenLanguageIdentification(cfg)


def _has_kana(text: str) -> bool:
    return any("぀" <= c <= "ヿ" for c in text)


def _cjk_dominant(text: str) -> bool:
    """True when the text reads as a han script (same 0.3 threshold and
    range as script_corrected_lang) with no kana that would mark it
    Japanese."""
    if _has_kana(text):
        return False
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4:
        return False
    han = sum(1 for c in letters if "一" <= c <= "鿿")
    return han / len(letters) > 0.3


def script_corrected_lang(tagged: str, text: str) -> str:
    """Correct an LID tag that contradicts the script of the decoded text."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return tagged
    cjk = sum(1 for c in letters if "぀" <= c <= "ヿ" or "一" <= c <= "鿿")
    hangul = sum(1 for c in letters if "가" <= c <= "힯")
    if hangul / len(letters) > 0.3 and tagged != "ko":
        return "ko"
    if tagged == "ko" and hangul == 0 and len(letters) >= 4:
        # SenseVoice Korean output is hangul; hangul-free "ko" is a mislabel
        return "zh" if cjk / len(letters) > 0.3 else "en"
    frac = cjk / len(letters)
    if frac > 0.3 and tagged not in ("ja", "zh", "yue", "ko"):
        return "ja"
    if frac < 0.05 and tagged == "ja" and len(letters) >= 8:
        return "en"
    return tagged



# The 5 languages SenseVoice's own internal LID can arbitrate (its model
# directory name: zh-en-ja-ko-yue). whisper-tiny can never actually emit
# "yue" as a candidate (see the zh/yue arbitration in transcribe() below),
# but it's listed here for documentation symmetry with docs/LID.md.
DUAL_CONFIRM_LANGS = {"ja", "en", "zh", "ko", "yue"}

# A whisper-tiny candidate shorter than this is presumed non-speech noise
# (jingle/SFX/misfire) and never confirms a switch even if SenseVoice agrees.
MIN_PROBE_S = 0.5

_SV_LID_CODES = ("ja", "en", "zh", "ko", "yue")


def sv_lid_tag(sv_tag: str) -> str:
    """Normalize SenseVoice's raw '<|xx|>'-style language tag to a bare code
    ("ja"/"en"/"zh"/"ko"/"yue"), or "" if none of the 5 codes appear."""
    for code in _SV_LID_CODES:
        if code in sv_tag:
            return code
    return ""


def resolve_dual_confirm(
    lang: str, last_lang: str | None, speech_s: float | None, sv_lang: str,
) -> tuple[str, bool]:
    """Dual-LID switch confirmation for the 5 SenseVoice-covered languages.

    docs/LID.md measured whisper-tiny alone at only 59-65% LID accuracy at
    2 seconds (far worse under babble noise -- 59%), but whisper-tiny AND
    SenseVoice's own internal LID AGREEING on the same language hits
    85-98% accuracy at the same length ("一致時正解率" in the LID.md
    tables, which beats "単独LID全体正解率" at every measured length in
    both clean and babble_snr10). So instead of gating a switch on segment
    length or repeat-count (the old resolve_sticky_lang hysteresis), gate
    it on the two independent LID signals agreeing: length and repeat-count
    add nothing once both models agree, and agreement is available from the
    very first segment.

    `sv_lang` is the caller's already-computed SenseVoice LID tag for this
    exact audio (via sv_lid_tag() on its decode's .lang field) -- this
    function is pure and makes no model calls itself.

    Session bootstrap (last_lang is None) has no current language to hold
    at while waiting for agreement, so it resolves directly to `sv_lang`:
    SenseVoice's own LID is already more accurate alone than whisper-tiny
    alone (docs/LID.md table 2 vs table 1), and this is confirmed by
    agreement whenever sv_lang == lang too (this is the case tests exercise
    where whisper-tiny misfires "zh" but SenseVoice correctly says "ja" --
    the first segment must decode as "ja", not "zh", not silence).

    A candidate shorter than MIN_PROBE_S is presumed non-speech noise and
    never confirms a switch, even on agreement. This still applies at
    bootstrap: this function still returns a best-effort `resolved` for the
    caller to decode THIS segment with, but callers must not treat a
    too-short bootstrap resolution as the session's confirmed language --
    RoutedASR.transcribe() checks `speech_s < MIN_PROBE_S` on the same
    bootstrap call and skips seeding self.last_lang from it, so a lone
    jingle/SFX misfire on segment 1 can't lock the whole session onto
    whatever it happened to guess.

    Returns (resolved_lang, switched) -- `switched` is True only when this
    call is the reason the session's language changed (both LIDs agreed on
    something new), so callers can clear any stale hysteresis state or
    count corrections.
    """
    if lang == last_lang:
        return lang, False
    too_short = speech_s is not None and speech_s < MIN_PROBE_S
    if last_lang is None:
        # no current language to hold at: trust the probe's own judgment
        resolved = sv_lang or lang
        return resolved, (not too_short and sv_lang == lang)
    if too_short:
        return last_lang, False
    if sv_lang == lang:
        return lang, True
    if lang == "zh" and sv_lang == "yue":
        # whisper-tiny cannot emit "yue" as a candidate -- it folds Cantonese
        # into "zh" (see DUAL_CONFIRM_LANGS docstring above). When SenseVoice's
        # own LID says "yue" on the same audio, that's whisper's only possible
        # spelling of agreement, so treat it as a confirmed switch to "yue"
        # rather than "zh".
        return "yue", True
    return last_lang, False


# The refine pass re-runs whisper-tiny LID on a merged utterance group,
# trusting it more than the fast path's per-segment vote because the group
# is (usually) longer. But a Refiner "group" can be a single short segment
# sitting alone between silence gaps -- not a real multi-segment utterance
# -- so that assumption doesn't automatically hold. docs/LID.md's table 1
# shows whisper-tiny-ALONE accuracy hasn't clearly separated from chance for
# several languages below ~2.5s (babble_snr10 overall: 44% at 1.5s, 59% at
# 2.0s, 65% at 2.5s); below that, a lone re-judgment is a coin flip that can
# undo a live decision the dual-LID-confirmed bootstrap path already got
# right. Real-mic incident: a 1.9s segment correctly resolved live as "ko"
# (bootstrap dual-confirm) sat alone in its own refine group and got
# whisper-tiny-alone re-judged back to "ru", reproducing the exact garbled
# collapse the bootstrap fix exists to prevent.
REFINE_MIN_REGROUP_S = 2.5


def resolve_refine_lang(
    current_lang: str, whisper_lang: str, sv_lang: str, group_duration_s: float,
) -> tuple[str, bool]:
    """Decide whether the refine pass's LID re-judgment should override the
    fast path's per-segment language for this utterance group.

    Applies the same dual-LID confirmation as the live path
    (resolve_dual_confirm): a whisper-tiny re-judgment that disagrees with
    the group's current language is only accepted when SenseVoice's own
    probe on the SAME merged audio agrees with whisper-tiny. Below
    REFINE_MIN_REGROUP_S total group duration, the re-judgment is skipped
    outright regardless of agreement -- callers should not even bother
    running the SenseVoice probe in that case.

    `sv_lang` is the caller's SenseVoice LID tag for the merged group audio
    (via sv_lid_tag() on its decode's .lang field); this function is pure
    and makes no model calls itself.

    Returns (resolved_lang, changed).
    """
    if whisper_lang == current_lang:
        return current_lang, False
    if group_duration_s < REFINE_MIN_REGROUP_S:
        return current_lang, False
    if sv_lang == whisper_lang:
        return whisper_lang, True
    return current_lang, False


def resolve_sticky_lang(
    lang: str, last_lang: str | None, speech_s: float | None,
    min_switch_s: float, switch_confirm: int,
    pending_lang: str | None, pending_count: int,
    bootstrap_probe_lang: str | None = None,
) -> tuple[str, bool, str | None, int]:
    """Sticky-LID hysteresis: decide whether to accept a new LID detection
    as a real language switch, or hold the session's current language.

    A single new-language detection can be a babble-noise misfire
    (docs/NOISE.md -- whisper-tiny LID exposes no confidence score to
    threshold on) or a jingle/SFX blip (docs/VIDEO_TEST.md) rather than a
    genuine switch. A real switch -- the speaker changing language, or a new
    speaker -- repeats the SAME new language on the next detection, while a
    misfire lands on a random one. `switch_confirm` CONSECUTIVE detections
    of one new language are required before switching; staying on the
    current language needs no confirmation (asymmetric, so noise can't lock
    the session onto a wrong language). This costs a genuine switch at most
    `switch_confirm - 1` segments of latency.

    `min_switch_s` (--lang-switch-guard) is the noise filter on each
    individual candidate detection: a new-language segment shorter than this
    is presumed non-speech (jingle/SFX/misfire) and does NOT advance the
    switch_confirm counter at all -- it neither starts nor extends a
    pending candidate, and it doesn't reset one either, since a real
    candidate already accumulating shouldn't be wiped out by an unrelated
    short blip. This is what makes --lang-switch-guard actually control
    switch stickiness (GitHub issue #2): only detections at or above the
    guard length can ever confirm a switch. It also suppresses the
    omnilingual fallback for that segment, so a held language's empty
    decode isn't resurrected by it.

    Session bootstrap (last_lang is None) used to instant-accept the very
    first detection unconditionally. That let a single whisper-tiny
    misfire to a language SenseVoice can't arbitrate (e.g. "ru") seed the
    whole session with a collapsed decode, bypassing the dual-LID
    confirmation used for the 5 SenseVoice-covered languages entirely (a
    real-mic incident: whisper-tiny said "ru" on the first segment of a
    Japanese session and the session never recovered). Bootstrap now goes
    through the SAME switch_confirm accumulation as any other switch --
    `lang` must repeat `switch_confirm` times (each >= min_switch_s) before
    it becomes the session's language. `bootstrap_probe_lang` is the
    caller's SenseVoice probe result for THIS exact audio (only meaningful
    at bootstrap, since a probe is always cheap enough to run on the very
    first segment): while no candidate has accumulated switch_confirm
    detections, segments decode using bootstrap_probe_lang instead of
    blindly trusting whisper-tiny's possibly-wrong candidate, since
    SenseVoice alone already measures more accurate than whisper-tiny alone
    (docs/LID.md table 2 vs table 1). If no probe was available
    (bootstrap_probe_lang falsy, e.g. --minimal install), this falls back
    to whisper-tiny's own candidate, same as before.

    Returns (resolved_lang, suppress_fallback, new_pending_lang, new_pending_count).
    """
    if last_lang is not None and lang == last_lang:
        return lang, False, None, 0

    # while nothing has been confirmed yet, decode with the best available
    # guess: the established session language, or (at bootstrap) the
    # SenseVoice probe's own judgment if the caller has one
    fallback = last_lang if last_lang is not None else (bootstrap_probe_lang or lang)

    is_short = speech_s is not None and speech_s < min_switch_s
    if is_short:
        return fallback, True, pending_lang, pending_count

    if lang == pending_lang:
        pending_count += 1
    else:
        pending_lang, pending_count = lang, 1

    if pending_count < switch_confirm:
        # Hold the session language for this segment; it's a genuine-speech
        # candidate (>= min_switch_s) merely decoded under the wrong tier's
        # model, so let the omni fallback have a shot if that specialist
        # draws a blank.
        return fallback, False, pending_lang, pending_count

    return lang, False, None, 0


def _cjkchar_units(phrase: str) -> list[str]:
    """Split a hotword phrase the way sherpa-onnx's cjkchar modeling_unit
    encodes it: each CJK character becomes its own lookup unit, and runs of
    non-CJK, non-whitespace characters are grouped into whole-word units
    (matches the "屈 足 湖" / "GANKE FES" splits seen in sherpa-onnx's own
    "Cannot find ID for token" warnings)."""
    units: list[str] = []
    buf: list[str] = []

    def flush():
        if buf:
            units.append("".join(buf))
            buf.clear()

    for ch in phrase:
        if ch.isspace():
            flush()
            continue
        if "一" <= ch <= "鿿" or "぀" <= ch <= "ヿ" or "가" <= ch <= "힯":
            flush()
            units.append(ch)
        else:
            buf.append(ch)
    flush()
    return units


def _load_token_vocab(tokens_path: str) -> set[str]:
    vocab: set[str] = set()
    if not os.path.isfile(tokens_path):
        return vocab
    with open(tokens_path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            # "<token> <id>"; rsplit so a token that itself contains a
            # literal space (rare) still separates cleanly from the id.
            parts = line.rsplit(None, 1)
            if len(parts) == 2:
                vocab.add(parts[0])
    return vocab


def check_hotwords_encodable(hotwords_path: str, tokens_path: str) -> tuple[int, int]:
    """Return (total_hotwords, num_unencodable) for the cjkchar modeling_unit
    used by the ja (ReazonSpeech) tier.

    sherpa-onnx encodes each hotword by looking up its cjkchar units
    (see `_cjkchar_units`) directly against tokens.txt. ReazonSpeech's
    tokens.txt is byte-level BPE, not a cjkchar vocabulary, so every lookup
    normally misses -- sherpa-onnx only reports this as stderr warnings and
    still exits 0 (GitHub issue #1). This lets callers surface that loudly
    instead of leaving it buried in stderr.
    """
    if not hotwords_path or not os.path.isfile(hotwords_path):
        return 0, 0
    vocab = _load_token_vocab(tokens_path)
    total = 0
    bad = 0
    with open(hotwords_path, encoding="utf-8") as f:
        for line in f:
            phrase = line.strip()
            if not phrase or phrase.startswith("#"):
                continue
            total += 1
            units = _cjkchar_units(phrase)
            if not units or any(u not in vocab for u in units):
                bad += 1
    return total, bad


def _load_replacements(path: str) -> list[tuple[str, str]]:
    """User dictionary: one "wrong=right" (or tab/arrow-separated) pair per line."""
    if not path:
        return []
    pairs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for sep in ("=", "	", "→"):
                if sep in line:
                    wrong, right = line.split(sep, 1)
                    pairs.append((wrong.strip(), right.strip()))
                    break
    return pairs


# a key file per model: checked BEFORE building, because sherpa-onnx's C++
# layer exits the process (not a catchable exception) on an empty model path
_KEY_FILES = {
    "rz": (RZ_MODEL_DIR, "encoder-*.int8.onnx"),
    PJA_TIER: (JA_PARAKEET_MODEL_DIR, "model*.onnx"),
    "pz": (PARA_ZH_DIR, "model*.onnx"),
    "sv": (SV_MODEL_DIR, "model*.onnx"),
    "v3": (V3_MODEL_DIR, "encoder*.onnx"),
    "v2": (V2_MODEL_DIR, "encoder*.onnx"),
    "omni": (OMNI_MODEL_DIR, "model*.onnx"),
}


def _model_present(name: str) -> bool:
    d, pat = _KEY_FILES[name]
    return bool(_find(d, pat))


_BUILDERS = {
    "rz": _build_reazon,
    PJA_TIER: _build_parakeet_ja,
    "pz": _build_paraformer_zh,
    "sv": _build_sense_voice,
    "v3": _build_v3_recognizer,
    "v2": _build_v2_recognizer,
    "omni": _build_omnilingual,
}

# preload priority when a residency cap is in effect. "v2" lazy-loads on
# first English utterance (keeping preload bounded under max_resident).
_PRELOAD_ORDER = ("pz", "sv", "v3", "omni")

# Tier-specific fallbacks consulted by _get_with_fallback before the generic
# chain. Register every alternative/opt-in tier here.
_TIER_FALLBACK: dict[str, tuple[str, ...]] = {
    "v2": ("v3",),
    "rz": (PJA_TIER,),
    PJA_TIER: ("rz",),
}


class ModelUnavailable(RuntimeError):
    """Raised when a model tier is not present on disk (--minimal install)."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class RoutedASR:
    """Lazily loads catalog models and routes each segment by detected language.

    max_resident bounds how many recognizers besides auto mode's Japanese
    tier-0 (ReazonSpeech, or Parakeet ja when rz is missing) stay in memory;
    the least recently used one is dropped when the cap would be exceeded.
    """

    def __init__(self, threads: int = 4, warmup: bool = True, preload: bool = True,
                 max_resident: int | None = None, punctuate: bool = True,
                 hotwords_file: str = "", replace_file: str = "",
                 lid_switch_confirm: int = 2, dual_confirm: bool = True,
                 forced_lang: str | None = None, en_tier: str = "v2",
                 forced_model: str | None = None):
        if forced_model is not None and forced_model not in MANUAL_MODELS:
            raise ValueError(f"unknown model '{forced_model}' "
                             f"(choose from {', '.join(MANUAL_MODELS)})")
        self._threads = threads
        self.dual_confirm = dual_confirm  # --mode balanced (default); False = --mode fast
        self.en_tier = resolve_en_tier(en_tier)  # defaults to v2; opt-out is --en-tier v3
        self.forced_lang = forced_lang    # legacy --mode single --lang: skip all LID/switch logic
        self.forced_model = forced_model  # --mode single --model / panel: pin one model
        self._models: dict[str, object] = {}
        self._last_used: dict[str, float] = {}
        self._max_resident = max_resident
        self._punctuate = punctuate
        self._punct_ja_ok = bool(punctuate)
        self._punct_zh_ok = bool(punctuate)
        self._punct = None
        self._punct_zh = None
        self._ko_spacer = None
        self._ko_spacer_ok = True
        self._hotwords_file = hotwords_file
        self._warn_hotwords_encodability(hotwords_file)
        self._replacements = _load_replacements(replace_file)
        self._itn_overrides = itn_cjk.EMPTY_OVERRIDES
        self._load_lock = threading.Lock()  # punct + registry bookkeeping
        self._model_locks = {name: threading.Lock() for name in _BUILDERS}
        # close() bookkeeping. Set before ANY thread is started below (the
        # preload thread at the end of this constructor) so _spawn_bg() and
        # close() can never see them half-built.
        self._closed = False
        self._bg_threads: list[threading.Thread] = []
        self._bg_lock = threading.Lock()  # guards _closed + _bg_threads
        self._fallback_warned: set[str] = set()  # once-per-tier degradation stderr
        self.last_lang = None  # sticky language from the most recent final
        self.last_partial_source = None  # tier/source used by the latest draft
        self._unavailable: set[str] = set()  # models missing on disk (--minimal installs)
        self._pending_lang = None   # candidate new language awaiting confirmation
        self._pending_count = 0
        self._auto_ja_tier = (
            AUTO_JA_TIER if _model_present(AUTO_JA_TIER) else JA_FALLBACK_TIER)
        self.lid_switch_confirm = lid_switch_confirm  # consecutive detections to accept a switch
        # Bumped whenever the manual-mode residency policy releases models;
        # a load that started before the bump must not re-install its tier
        # afterwards (see _get's install step).
        self._residency_epoch = 0
        # Forced single-model start (CLI --mode single / a saved panel
        # choice): skip the LID model and the all-tier preload entirely --
        # a session that can only route to one model never needs them.
        pinned = self.pinned_tier
        self.lid = None if pinned is not None else _build_lid(threads)
        if warmup:
            # pay one-time kernel/allocation costs for whatever THIS mode
            # can actually route to, so the first real segment isn't
            # penalized.
            silence = np.zeros(16000, dtype=np.float32)
            if self.lid is not None:
                self._identify_lang(silence, 16000)
            if pinned is not None:
                try:
                    self._decode(self._get_with_fallback(pinned)[0],
                                 silence, 16000)
                except ModelUnavailable:
                    pass  # --minimal install: first real segment retries the chain
            else:
                self._decode(self._get_with_fallback(AUTO_JA_TIER)[0], silence, 16000)
            if pinned is not None:
                # Load the pin's punctuation/spacing helper at startup too:
                # otherwise the first final pays its lazy load (Kiwi ~2.5s,
                # measured on --model sv with Korean audio). _warm_pinned
                # already gates on pinned_tier, so a concurrent switch is safe.
                self._warm_pinned(pinned)
        if preload and pinned is None:
            # pull the other tiers in on a daemon thread so the first
            # non-tier-0 utterance doesn't pay the ~2s model-load cost.
            # Registered with _spawn_bg so close() can wait for it: this
            # thread holds a reference to `self` for as long as it runs,
            # and through self to every recognizer loaded so far, so a
            # RoutedASR whose preload is still in flight is not
            # collectable no matter what the caller drops.
            self._spawn_bg(self._preload_rest)

    @property
    def pinned_tier(self) -> str | None:
        """The model this session is pinned to (--mode single / panel), or
        None in auto mode. forced_model (a model picked in the panel) takes
        precedence; forced_lang is the legacy language-level pin and maps
        through tier_for_lang. Both stubs and the real engine can use this,
        so every residency/LID check reads one attribute."""
        model = getattr(self, "forced_model", None)
        if model:
            return model
        lang = getattr(self, "forced_lang", None)
        if lang:
            return LEGACY_LANG_MODEL.get(
                lang, tier_for_lang(lang, getattr(self, "en_tier", "v2")))
        return None

    def _spawn_bg(self, target, *args) -> "threading.Thread | None":
        """Start a daemon worker and remember it, so close() can join it.

        Every background thread this class starts keeps `self` alive (its
        frame holds the bound method), and `self` keeps the sherpa-onnx
        recognizers -- several GB of native allocation -- alive with it.
        Untracked, those threads made a RoutedASR permanently
        uncollectable. Tracking them here is what lets close() actually
        end an engine's life.

        Finished threads are pruned on every call so a long session's
        per-utterance prefetches (identify()) don't grow this list without
        bound. Returns None if the engine is already closed -- no new
        background work is started after close().
        """
        with self._bg_lock:
            if self._closed:
                return None
            self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
            thread = threading.Thread(target=target, args=args, daemon=True)
            # started under the lock so close() can never join() a thread
            # that has been registered but not yet started (join() on an
            # unstarted Thread raises RuntimeError).
            thread.start()
            self._bg_threads.append(thread)
            return thread

    def close(self) -> None:
        """End this engine's life: stop its background threads, then drop
        every model it holds. Idempotent; safe to call from any thread.

        Order matters, and the wait is deliberate:

          1. mark closed, so _spawn_bg() starts nothing new and
             _preload_rest() stops at its next tier boundary;
          2. JOIN the background threads. A model load already inside
             sherpa-onnx's C++ constructor cannot be interrupted, so
             close() waits for it rather than pretending it isn't running
             -- worst case one tier (~2s) -- and that makes step 3 the
             only writer of self._models;
          3. drop the recognizers, punctuator, ko_spacer and LID. This is
             the step that actually returns the memory: with no Python
             reference left, onnxruntime frees the native arenas on those
             objects' destructors.

        After this, transcribe()/partial()/identify() raise RuntimeError
        rather than silently rebuilding what was just released (see
        _check_open()); build a new RoutedASR to transcribe again. The
        registry is left empty rather than repopulated, so
        resident_models is [] and _evict_if_needed has nothing to do.
        """
        with self._bg_lock:
            if self._closed:
                return
            self._closed = True
            threads = self._bg_threads
            self._bg_threads = []
        for thread in threads:
            thread.join()
        # _load_lock is the same lock _get() takes around registry
        # bookkeeping, so this cannot race a load that slipped in just
        # before _closed was set.
        with self._load_lock:
            self._models.clear()
            self._last_used.clear()
            self._punct = None
            self._punct_zh = None
            self._punctuate = False     # stops the punct properties rebuilding them
            self._punct_ja_ok = False
            self._punct_zh_ok = False
            self._ko_spacer = None
            self._ko_spacer_ok = False  # ditto for ko_spacer
        self.lid = None

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError(
                "this RoutedASR is closed (close() released its models); "
                "build a new RoutedASR to transcribe again")

    def __enter__(self) -> "RoutedASR":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @staticmethod
    def _warn_hotwords_encodability(hotwords_file: str):
        """Print a loud, hard-to-miss warning if --hotwords entries can't be
        encoded against the ja (ReazonSpeech) tier's tokens.txt.

        sherpa-onnx only reports failed encodes as stderr warnings and still
        exits 0 with a normal-looking transcript, so this was silently doing
        nothing for every ReazonSpeech user until they happened to read
        stderr closely (GitHub issue #1). ReazonSpeech ships a byte-level
        BPE tokens.txt with no bpe.model, so there is currently no
        modeling_unit that encodes cjkchar-style hotwords against it; until
        that's fixed upstream (or hayamimi ships its own bpe.model), the
        best we can do is make the failure visible and point at --replace.
        """
        if not hotwords_file:
            return
        tokens_path = os.path.join(RZ_MODEL_DIR, "tokens.txt")
        total, bad = check_hotwords_encodable(hotwords_file, tokens_path)
        if bad == 0:
            return
        if bad == total:
            print(f"[hayamimi] WARNING: 0/{total} hotwords could be encoded for the ja "
                  f"tier (ReazonSpeech uses byte-level BPE tokens, incompatible with "
                  f"modeling_unit=cjkchar) -- --hotwords will have NO EFFECT on ja "
                  f"output. Use --replace for post-hoc find/replace instead.")
        else:
            print(f"[hayamimi] warning: {bad}/{total} hotwords cannot be encoded for "
                  f"the ja tier (ReazonSpeech uses byte-level BPE tokens); --hotwords "
                  f"will have no effect for these. Consider --replace instead.")

    def _preload_rest(self):
        # self._closed is re-read at every step so close() doesn't have to
        # wait out the whole preload, only whatever single load is already
        # inside sherpa-onnx's C++ constructor. A plain bool read needs no
        # lock (one pointer store under the GIL). pinned_tier is checked the
        # same way: a manual-mode switch mid-preload means "stop bringing in
        # models this session can no longer route to".
        if self._closed or self.pinned_tier is not None:
            return
        if self._punctuate and not self._closed:
            self.punct  # first: ja finals need this almost immediately
        if self._closed or self.pinned_tier is not None:
            return
        self.ko_spacer  # cheap (~1s); fixes SenseVoice's over-split Korean
        silence = np.zeros(16000, dtype=np.float32)
        budget = None if self._max_resident is None else self._max_resident
        for name in _PRELOAD_ORDER:
            if self._closed or self.pinned_tier is not None:
                break
            if budget is not None and budget <= 0:
                break
            try:
                self._decode(self._get(name), silence, 16000)
            except ModelUnavailable:
                continue  # --minimal install: this tier simply isn't there
            if self.pinned_tier is not None:
                # A manual switch landed while this tier was loading: the
                # registry may now hold a model the pinned language can't
                # route to (the epoch guard only covers loads that STARTED
                # before the switch).
                self._drop_stale(name)
                break
            if budget is not None:
                budget -= 1

    def _drop_stale(self, name: str) -> bool:
        """Background warmers install through _get() like any decode; if a
        manual switch happened while the load was in flight, undo it unless
        it is the newly pinned tier. Returns True when it removed the tier."""
        pinned = self.pinned_tier
        if pinned is None or not name:
            return False
        if name == pinned:
            return False
        with self._load_lock:
            self._models.pop(name, None)
            self._last_used.pop(name, None)
        return True

    def set_forced_lang(self, lang: str | None) -> None:
        """Legacy language-level pin (--mode single --lang, old panel
        payloads). Maps the language to the model it routes to and pins that
        model; the decode still reports `lang` as the output-language tag."""
        if lang is None:
            self.set_forced_model(None)
            return
        lang = str(lang).lower()
        tier = LEGACY_LANG_MODEL.get(lang) or tier_for_lang(lang, self.en_tier)
        self._apply_pinned(tier, lang=lang)

    def set_forced_model(self, model: str | None) -> None:
        """Runtime auto/manual model switch (settings panel / --model).
        Thread-safe against the transcribe thread; see the class docstring.

        manual (model set):
          * forced_model first -- in-flight/live decodes immediately route
            to the pinned model instead of touching LID or SenseVoice probes;
          * release every recognizer that is not the pinned tier (the
            auto-mode Japanese model included: a forced session never drafts
            through it), plus the LID model and
            any punctuation/spacing helper the pinned model cannot use;
          * warm the pinned tier on a background thread so the first
            utterance doesn't pay the load.

        auto (None):
          * rebuild LID BEFORE clearing the pin, so a concurrent transcribe
            that sees pinned_tier=None can never find self.lid missing
            mid-_identify_lang;
          * reload the default residency set in the background (the auto
            Japanese tier first, then the regular preload tiers + zh
            punctuation).

        Memory note: dropping the dict reference is what reclaims the native
        allocations (same mechanism as _evict_if_needed/close); gc.collect()
        just helps break any Python-side cycles promptly. ONNX Runtime may
        hand arenas back to the OS lazily, so Task Manager can lag.
        """
        if model is None:
            self._apply_pinned(None)
            return
        model = str(model).lower()
        if model not in MANUAL_MODELS:
            raise ValueError(f"unknown model '{model}' "
                             f"(choose from {', '.join(MANUAL_MODELS)})")
        self._apply_pinned(model, model=model)

    def _apply_pinned(self, tier: str | None, lang: str | None = None,
                      model: str | None = None) -> None:
        current = self.pinned_tier
        if tier is None:
            if current is None:
                return
            if self.lid is None:
                self.lid = _build_lid(self._threads)
            self.forced_lang = None
            self.forced_model = None
            self._pending_lang, self._pending_count = None, 0
            self.last_lang = None
            self._spawn_bg(self._reload_for_auto)
            print("[models] auto: reloading the default model set in the "
                  "background", file=sys.stderr)
            return

        if current == tier and (
                (model is not None and self.forced_model == model)
                or (lang is not None and self.forced_lang == lang)):
            return  # already pinned to exactly this choice: keep the warm state

        # zh punctuation also restores CJK-dominant omnilingual drafts, so
        # the omnilingual model keeps it too.
        keep_punct_zh = tier in ("pz", MANUAL_OMNI)
        keep_punct_ja = tier in ("rz", PJA_TIER)
        # Kiwi only matters for ko output: a SenseVoice model pin can produce
        # ko (keep it), but the legacy yue pin routes to sv without ever
        # emitting ko (release it).
        keep_ko_spacer = tier == "sv" and (model == "sv" or lang == "ko")
        self.forced_lang = lang  # first: no new LID/SV-probe decodes from now on
        self.forced_model = model
        self._pending_lang, self._pending_count = None, 0
        self.last_lang = None
        released = []
        with self._load_lock:
            self._residency_epoch += 1
            for name in list(self._models):
                if name != tier:
                    del self._models[name]
                    self._last_used.pop(name, None)
                    released.append(name)
            if not keep_punct_ja:
                self._punct = None
            if not keep_punct_zh:
                self._punct_zh = None
            if not keep_ko_spacer:
                self._ko_spacer = None
        self.lid = None
        gc.collect()
        label = f"model={model}" if model is not None else f"lang={lang}"
        print(f"[models] manual {label} tier={tier} "
              f"released={sorted(released)} resident={self.resident_models}",
              file=sys.stderr)
        self._spawn_bg(self._warm_pinned, tier)

    def _warm_pinned(self, tier: str) -> None:
        """Load the pinned tier (and its punctuation helper) off the decode
        thread so the first utterance after a manual switch is fast."""
        if self._closed or self.pinned_tier != tier:
            return
        silence = np.zeros(16000, dtype=np.float32)
        loaded = ""
        try:
            rec, loaded = self._get_with_fallback(tier)
            self._decode(rec, silence, 16000)
        except ModelUnavailable:
            return
        if self.pinned_tier != tier:
            # another switch won while the model was loading: undo the load
            self._drop_stale(loaded)
            return
        if tier in ("rz", PJA_TIER):
            self.punct
        elif tier in ("pz", MANUAL_OMNI):
            self.punct_zh
        elif tier == "sv":
            self.ko_spacer  # property gate skips it for a legacy yue pin
        print(f"[models] manual warm tier={tier} "
              f"resident={self.resident_models}", file=sys.stderr)

    def _reload_for_auto(self) -> None:
        """Restore the auto-mode residency set after a manual session."""
        if self._closed or self.pinned_tier is not None:
            return
        silence = np.zeros(16000, dtype=np.float32)
        loaded = ""
        try:
            rec, loaded = self._get_with_fallback(self._auto_ja_tier)
            self._decode(rec, silence, 16000)
        except ModelUnavailable:
            pass
        if self._closed or self.pinned_tier is not None:
            self._drop_stale(loaded)
            return
        self._preload_rest()
        if self._closed or self.pinned_tier is not None:
            return
        if self._punctuate:
            self.punct_zh  # not part of _preload_rest; zh finals want it hot
        print(f"[models] auto reload done: resident={self.resident_models} "
              f"(ja={self._auto_ja_tier})", file=sys.stderr)

    @property
    def punct(self):
        """Japanese punctuation restorer (BERT ONNX); None if unavailable."""
        # Manual residency gate: a pinned non-ja session must not lazily
        # rebuild what the switch just released.
        pinned = self.pinned_tier
        if pinned is not None and pinned not in ("rz", PJA_TIER):
            return None
        if self._punct is None and self._punctuate and getattr(self, "_punct_ja_ok", True):
            with self._load_lock:
                if self._punct is None and self._punctuate and getattr(self, "_punct_ja_ok", True):
                    try:
                        # the 4-class restorer (、。？！ from one modernbert
                        # model, ~37MB int8, ~3.4ms/line) replaces the old
                        # fp32 mojicast BERT (、。 only, 364MB, ~44ms) --
                        # upstream #58. Missing model/deps degrade quietly.
                        from punct_ja import PunctuatorJa4Class

                        self._punct = PunctuatorJa4Class()
                    except Exception:
                        self._punct_ja_ok = False  # missing model/deps: only disable ja punct
        return self._punct

    @property
    def punct_zh(self):
        """Chinese/English punctuation restorer (CT-Transformer ONNX);
        None if unavailable."""
        pinned = self.pinned_tier
        if pinned is not None and pinned not in ("pz", MANUAL_OMNI):
            return None
        if self._punct_zh is None and self._punctuate and getattr(self, "_punct_zh_ok", True):
            with self._load_lock:
                if self._punct_zh is None and self._punctuate and getattr(self, "_punct_zh_ok", True):
                    try:
                        from punct_zh import PunctuatorZh

                        self._punct_zh = PunctuatorZh()
                    except Exception:
                        self._punct_zh_ok = False  # missing model/deps: only disable zh punct
        return self._punct_zh

    @property
    def ko_spacer(self):
        """Kiwi morphological analyzer used to re-space Korean output."""
        pinned = self.pinned_tier
        if pinned is not None:
            if pinned != "sv":
                return None
            if self.forced_model is None and self.forced_lang != "ko":
                return None  # legacy yue pin: SenseVoice can't emit ko
        if self._ko_spacer is None and self._ko_spacer_ok:
            with self._load_lock:
                if self._ko_spacer is None and self._ko_spacer_ok:
                    try:
                        from kiwipiepy import Kiwi

                        spacer = Kiwi()
                        spacer.space("한 국", reset_whitespace=True)  # warmup
                        self._ko_spacer = spacer
                    except Exception:
                        self._ko_spacer_ok = False  # missing dep: degrade quietly
        return self._ko_spacer

    def _get(self, name: str):
        if name in self._unavailable:
            raise ModelUnavailable(name)
        if name not in self._models and not _model_present(name):
            self._unavailable.add(name)
            print(f"[hayamimi] model '{name}' not found under models/ "
                  f"(minimal install?): routing falls back", file=sys.stderr)
            raise ModelUnavailable(name)
        rec = self._models.get(name)
        if rec is None:
            # per-model lock: loading v3 must not block a prefetch of omni
            with self._model_locks[name]:
                rec = self._models.get(name)
                if rec is None:
                    # A load already in flight when a manual switch releases
                    # the registry must not re-install its tier afterwards.
                    epoch = self._residency_epoch
                    try:
                        if name == "rz":
                            rec = _build_reazon(self._threads, self._hotwords_file)
                        else:
                            rec = _BUILDERS[name](self._threads)
                    except Exception as exc:
                        # a --minimal install ships only some models: degrade
                        self._unavailable.add(name)
                        print(f"[hayamimi] model '{name}' unavailable "
                              f"(minimal install?): routing falls back",
                              file=sys.stderr)
                        raise ModelUnavailable(name) from exc
                    with self._load_lock:
                        if epoch != self._residency_epoch:
                            # still usable for the caller that needed it,
                            # just not retained
                            return rec
                        self._evict_if_needed(incoming=name)
                        self._models[name] = rec
        self._last_used[name] = time.monotonic()
        return rec

    def _get_with_fallback(self, name: str) -> tuple[object, str]:
        # An opt-in tier that is a strict alternative to a default tier must
        # degrade to THAT default before the generic ja-first chain (v2 -> v3,
        # not v2 -> rz whose English is unpunctuated ALL-CAPS). The table is
        # consulted here, not at the call site, so a future opt-in tier only
        # has to register its default in _TIER_FALLBACK to get this right.
        chain = [name]
        for cand in (*_TIER_FALLBACK.get(name, ()), "rz", "sv", "v3", "pz", "omni"):
            if cand not in chain:
                chain.append(cand)
        for cand in chain:
            try:
                rec = self._get(cand)
            except ModelUnavailable:
                continue
            if cand != name and name not in self._fallback_warned:
                # once per distinct requested name per session -- a whole
                # missing tier would otherwise warn on every single segment
                # for the rest of the session
                self._fallback_warned.add(name)
                print(f"[hayamimi] model tier '{name}' unavailable; falling "
                      f"back to '{cand}' for the rest of the session "
                      f"(see scripts/download_models.py)", file=sys.stderr)
            return rec, cand
        raise RuntimeError(
            "no ASR models found under models/ -- run scripts/download_models.py")

    def _evict_if_needed(self, incoming: str):
        auto_ja = getattr(self, "_auto_ja_tier", AUTO_JA_TIER)
        if self._max_resident is None or incoming == auto_ja:
            return
        resident = [n for n in self._models if n != auto_ja]
        if len(resident) < self._max_resident:
            return
        victim = min(resident, key=lambda n: self._last_used.get(n, 0.0))
        del self._models[victim]

    @property
    def resident_models(self) -> list[str]:
        return sorted(self._models)

    def _identify_lang(self, samples: np.ndarray, sample_rate: int) -> str:
        if self.lid is None:
            # Manual/forced mode releases whisper-tiny; identify() should
            # never be reached there, but never crash a live stream if it is.
            return ""
        clip = samples
        # skip the leading quiet (preroll padding): it eats into the 4s LID
        # window and cost the demo capture its first-utterance language
        loud = np.flatnonzero(np.abs(clip) > 0.015)
        if len(loud) and loud[0] > sample_rate // 10:
            clip = clip[max(loud[0] - sample_rate // 20, 0):]
        max_len = int(LID_MAX_SECONDS * sample_rate)
        if len(clip) > max_len:
            clip = clip[:max_len]
        stream = self.lid.create_stream()
        stream.accept_waveform(sample_rate, clip)
        return self.lid.compute(stream)

    @staticmethod
    def _decode_full_meta(
            rec, samples: np.ndarray,
            sample_rate: int) -> tuple[str, str, list[float]]:
        if samples is None or len(samples) < int(MIN_DECODE_SECONDS * sample_rate):
            return "", "", []
        stream = rec.create_stream()
        stream.accept_waveform(sample_rate, samples)
        rec.decode_stream(stream)
        result = stream.result
        text = result.text
        # ReazonSpeech models emit TV-subtitle annotation brackets around
        # boundary words; they carry no speech content.
        for junk in ("［", "］", "〈", "〉"):
            text = text.replace(junk, "")
        # SenseVoice exposes token times; pz returns an empty list. Keep only
        # Python floats here -- never retain the native result/stream.
        timestamps = [float(t) for t in (getattr(result, "timestamps", None) or [])]
        return text, getattr(result, "lang", "") or "", timestamps

    @classmethod
    def _decode_full(cls, rec, samples: np.ndarray,
                     sample_rate: int) -> tuple[str, str]:
        text, lang, _timestamps = cls._decode_full_meta(rec, samples, sample_rate)
        return text, lang

    @classmethod
    def _decode(cls, rec, samples: np.ndarray, sample_rate: int) -> str:
        return cls._decode_full(rec, samples, sample_rate)[0]

    def _sv_probe(self, cached, samples: np.ndarray, sample_rate: int):
        """Run SenseVoice's confirmation-probe decode on `samples`, memoized
        across the (up to three) call sites in transcribe() that may need it
        for the same segment: session bootstrap, dual-LID switch
        confirmation, and zh/yue arbitration.

        `cached` is whatever a previous call for this exact segment already
        returned (or None if none has run yet / the previous attempt failed).
        A non-None `cached` is reused as-is with zero elapsed time -- this is
        the memoization. A None `cached` always triggers a fresh decode
        attempt, so a failed probe (ModelUnavailable) is retried on every
        call site rather than being cached as a permanent failure, matching
        the pre-refactor behavior.

        Returns (probe_result, elapsed_ms) where probe_result is a
        (text, tag, timestamps) triple, or None if the probe hasn't run
        (cached was None and unavailable) or ran but the sv model is
        unavailable (minimal install). The timestamps are the ones the
        same SenseVoice decode already returned; retaining them costs no
        extra model pass.
        """
        if cached is not None:
            return cached, 0.0
        t0 = time.perf_counter()
        result = None
        try:
            rec = self._get("sv")
            meta = getattr(self, "_decode_full_meta", None)
            if meta is not None:
                result = meta(rec, samples, sample_rate)
            else:
                # Test stubs / older hosts only provide the two-value
                # decoder; keep the probe usable without timestamps.
                text, tag = self._decode_full(rec, samples, sample_rate)
                result = (text, tag, [])
        except ModelUnavailable:
            pass  # minimal install: no probe possible
        return result, (time.perf_counter() - t0) * 1000

    def _route(self, lang: str) -> tuple[object, str]:
        # Language->tier lives in the pure tier_for_lang() helper, shared
        # with the manual-residency policy (which must know the tier
        # WITHOUT loading it).
        return self._get_with_fallback(tier_for_lang(lang, self.en_tier))

    def _decode_pinned(self, samples: np.ndarray, sample_rate: int) -> tuple[str, str, str]:
        """Decode with the panel-pinned model and derive the output-language
        tag from what that model actually produced.

        A language pin (legacy --lang) already knows its tag and takes the
        old route-by-language path; a model pin only forces the decoder, so
        pz/v2 imply zh/en; rz/pja imply ja, while Sv/V3/Omni self-detect (SenseVoice's
        <|xx|> tag, or a script guess for V3/Omni). The tag only drives
        ITN/translation/postprocessing; choosing SenseVoice for Chinese is
        therefore valid and keeps SenseVoice's own punctuation.
        """
        tier = self.pinned_tier
        if tier is None:
            raise RuntimeError("_decode_pinned called in auto mode")
        rec, actual = self._get_with_fallback(tier)
        if actual in ("sv", "v3", MANUAL_OMNI):
            text, reported = self._decode_full(rec, samples, sample_rate)
            if actual == "sv":
                lang = sv_lid_tag(reported) or guess_lang_from_text(text, "en")
            else:
                lang = guess_lang_from_text(text, "en")
            return text, lang, actual
        lang = {"pz": "zh", "rz": "ja", PJA_TIER: "ja", "v2": "en"}.get(actual)
        if lang is None:
            # requested tier was missing and fell back to a multilingual one
            text, _reported = self._decode_full(rec, samples, sample_rate)
            return text, guess_lang_from_text(text, "en"), actual
        return self._decode(rec, samples, sample_rate), lang, actual

    def _draft_punct(self, text: str, lang: str | None, tier: str) -> str:
        """Draft-text punctuation for the tiers that emit bare text.

        pz (Paraformer-zh), rz (ReazonSpeech ja) and pja (Parakeet ja)
        produce unpunctuated output after pja's native marks are stripped;
        SenseVoice / V3 do their own. Finals get punctuation restored in
        transcribe(); drafts did not -- a pauseless speaker watched a
        punctuation-free pile grow for the whole segment. Only the
        known-language pz/rz/pja draft paths are restored here (the generic
        fallback path's language is unknown, so its text is left alone).
        The trailing end-mark a punctuator appends to unfinished text is
        stripped by run_stream's strip_draft_tail_marks() -- one place for
        the display, the draft translation and the boundary detector.

        Exception: a draft decoded by the omnilingual fallback under an
        obviously wrong early-LID tag (e.g. a Mandarin segment whose
        English-name opening whisper-tiny labeled "ru") carries no
        punctuation AND skipped the zh transformations, so the boundary
        flush could never fire and the card showed one bare run-on for the
        whole segment while the final came out fine via transcribe()'s
        script-correction re-decode (2026-10-18 report). Han-dominant,
        kana-free omni text is treated as a zh draft: converted and
        punctuated like any other."""
        if not text.strip():
            return text
        try:
            if lang == "zh" and tier == "pz" and self.punct_zh is not None:
                return normalize_zh_spaces(self.punct_zh.restore(text))
            if lang == "ja" and tier in ("rz", PJA_TIER) and self.punct is not None:
                if tier == PJA_TIER and _STRIP_PJA_NATIVE_PUNCT:
                    text = _strip_ja_native_punct(text)
                return self.punct.restore(text)
            if (tier == "omni" and self.punct_zh is not None
                    and _cjk_dominant(text)):
                return normalize_zh_spaces(
                    self.punct_zh.restore(self._replace(text, zh=True)))
        except Exception:
            pass  # a punctuation failure must never lose the draft
        return text

    def partial(self, samples: np.ndarray, sample_rate: int,
                lang_hint: str | None = None) -> str:
        """Fast draft transcription of an in-progress utterance.

        Prefers the caller's early-LID hint for THIS utterance (so drafts
        switch language as soon as the mid-utterance LID fires, ~2s in);
        otherwise falls back to the session's sticky language. Without
        either, the tier-0 Japanese model drafts. Fixes Korean drafts staying
        blank after an English section (the sticky en model returns nothing
        for Korean speech).

        --mode single (pinned_tier set) skips all of the above: the draft
        always routes straight to the pinned model/language, same as
        transcribe(), with no LID/SenseVoice probing at all.
        """
        self._check_open()
        pinned = self.pinned_tier
        if pinned is not None:
            if getattr(self, "forced_model", None) is not None:
                text, lang, tier = self._decode_pinned(samples, sample_rate)
            else:
                lang = self.forced_lang or ""
                rec, tier = self._route(lang)
                text = self._decode(rec, samples, sample_rate)
            text = self._replace(text, zh=lang == "zh")
            self.last_partial_source = tier
            return self._draft_punct(text, lang, tier)

        if lang_hint is not None:
            # this utterance's language is confirmed: use its specialist
            rec, tier = self._route(lang_hint)
            text = self._replace(self._decode(rec, samples, sample_rate),
                                 zh=lang_hint == "zh")
            self.last_partial_source = tier
            return self._draft_punct(text, lang_hint, tier)

        sticky = self.last_lang
        if sticky in V3_LANGS and sticky != "en":
            # EU languages: SenseVoice can't probe these; trust the session
            rec, tier = self._route(sticky)
            self.last_partial_source = tier
            return self._replace(self._decode(rec, samples, sample_rate),
                                 zh=sticky == "zh")

        # Before the early LID lands, never show the previous language's
        # guesswork (an English model romanizing Korean reads as garbage --
        # user feedback). SenseVoice runs its own per-utterance LID over
        # ja/zh/ko/yue/en, so probe with it and follow its tag: the very
        # first draft comes out in the right language.
        try:
            sv_text, sv_tag = self._decode_full(self._get("sv"), samples, sample_rate)
        except ModelUnavailable:
            rec, actual = self._get_with_fallback(AUTO_JA_TIER)
            self.last_partial_source = actual
            return self._draft_punct(
                self._replace(self._decode(rec, samples, sample_rate)), "ja", actual)
        if "ja" in sv_tag:
            try:
                rec, actual = self._get_with_fallback(AUTO_JA_TIER)
                ja_text = self._decode(rec, samples, sample_rate)
                if ja_text.strip():
                    self.last_partial_source = actual
                    return self._draft_punct(
                        self._replace(ja_text), "ja", actual)
            except ModelUnavailable:
                pass
        self.last_partial_source = "sv"
        return self._replace(sv_text, zh="zh" in (sv_tag or ""))

    def _replace(self, text: str, zh: bool = False) -> str:
        """User dictionary (--replace), then -- for Chinese output only --
        restore Chinese digit words to Arabic digits (zh_digit.py): the
        Paraformer-zh family writes 百分之十七/三十五点八/版本四四零 where
        FunASR's ITN would emit 17%/35.8/版本440 -- and normalize its
        ASCII token spacing (zh_space.py): letters read out one by one
        come back as "g l m" -> "glm", "4 . 1" -> "4.1". Never applied to
        ja/en/ko/yue text (Japanese uses the same digit chars
        idiomatically)."""
        for wrong, right in self._replacements:
            text = text.replace(wrong, right)
        if zh:
            text = restore_zh_digits(text)
            text = normalize_zh_spaces(text)
        return text

    def set_replacements(self, mapping: dict) -> None:
        """Replace the postprocessing find/replace dictionary at runtime.

        Thread-safe via a single atomic swap: the incoming dict is
        converted to a tuple of pairs and assigned wholesale, so any
        in-flight _replace() call sees either the old list or the new one,
        never a partially-updated one (plain attribute assignment is a
        single pointer store under the GIL -- no lock needed). Callers pass
        the FULL desired mapping; this is a replace, not a merge, matching
        how the --replace file is loaded once at init.

        User replacements are always applied LAST in the postprocessing
        order -- see the docstring in itn_cjk.py and the ordering comment
        in transcribe() -- so this can override anything ITN or
        punctuation restoration produced.
        """
        self._replacements = tuple(mapping.items())

    def set_itn_overrides(self, exclude: set | None = None,
                          force: dict | None = None) -> None:
        """Replace the user-level CJK ITN overrides at runtime.

        Same atomic-swap pattern as set_replacements: a fresh itn_cjk
        override snapshot is built and assigned in one step. `exclude` is
        ADDED to itn_cjk's built-in idiom/proper-noun exclusions (never
        replaces them); `force` mappings win over rule-based ITN output
        for any matching literal text. Precedence overall: user
        force/exclude > built-in ITN rules > punctuation > user
        --replace/set_replacements (applied last of all).
        """
        self._itn_overrides = itn_cjk.ITNOverrides(
            exclude=frozenset(exclude or ()),
            force=dict(force or {}),
        )

    def identify(self, samples: np.ndarray, sample_rate: int) -> str:
        """Public LID hook so callers can identify the language mid-utterance.

        Also kicks off a background prefetch of that language's model, so by
        the time the utterance finalizes the recognizer is already resident.
        """
        self._check_open()
        lang = self._identify_lang(samples, sample_rate)
        # tracked (see _spawn_bg): short-lived, but it holds `self` while
        # it loads a model, so close() has to be able to wait for it
        # before dropping the registry out from under it.
        self._spawn_bg(self._route, lang)
        return lang

    min_switch_s = 2.0  # a shorter utterance can't establish a new language

    def reset_session(self):
        """Clear the sticky/pending language state.

        Call this between unrelated audio streams (a new recording, a new
        speaker with no continuity from the last one, an eval harness moving
        to the next independent clip set). Without it, the sticky-LID
        hysteresis in transcribe() would treat the first utterance of the
        new stream as a language SWITCH away from whatever the previous,
        unrelated stream last said -- costing it an extra confirmation
        segment for no reason, since there was never a real session to
        switch away from.
        """
        self.last_lang = None
        self._pending_lang = None
        self._pending_count = 0

    def transcribe(self, samples: np.ndarray, sample_rate: int,
                   known_lang: str | None = None, speech_s: float | None = None,
                   live: bool = True) -> dict:
        """live=False (e.g. the refine pass re-decoding past audio) must not
        touch the sticky/pending language state of the live stream."""
        self._check_open()
        if samples is None or len(samples) < int(MIN_DECODE_SECONDS * sample_rate):
            # An empty/short VAD flush is not speech. In particular, Omni's
            # native CTC decoder crashes the whole process on an empty
            # waveform, so this must happen before any routing/probe/decode.
            tier = getattr(self, "pinned_tier", None) or ""
            lang = getattr(self, "forced_lang", None) or known_lang or ""
            return {"text": "", "lang": lang, "tier": tier,
                    "lid_ms": 0.0, "decode_ms": 0.0, "probe_ms": 0.0,
                    "text_source": tier, "sv_timestamps": []}
        pinned = self.pinned_tier
        if pinned is not None:
            # --mode single / pinned model: no LID, no switch logic, ever.
            # A model pin derives the output-language tag after decoding
            # (_decode_pinned); a legacy language pin already knows it.
            lang, lid_ms = "", 0.0
        elif known_lang is not None and (speech_s is None or speech_s < 4.0):
            # trust the mid-utterance early LID only for short utterances; a
            # long one gives the full 4s window a chance to overrule the
            # guess made from its first 2 seconds (first-clip-per-language
            # errors in the demo capture came from exactly this)
            lang, lid_ms = known_lang, 0.0
        else:
            t0 = time.perf_counter()
            lang = self._identify_lang(samples, sample_rate)
            lid_ms = (time.perf_counter() - t0) * 1000

        suppress_fallback = False
        probe_ms = 0.0
        sv_probe = None  # (text, raw_tag) if a SenseVoice confirmation probe already ran
        bootstrap_probe_lang = None  # SenseVoice's tag for THIS audio, bootstrap only
        # True only for a too-short (<MIN_PROBE_S) segment that opens a brand
        # new session: this decode is a best-effort guess for THIS segment
        # only, not a confirmed session language, so it must not seed
        # self.last_lang below (see the docstring note on resolve_dual_confirm's
        # too_short handling -- a jingle/SFX misfire on segment 1 must not
        # lock the whole session onto whatever it happened to guess).
        suppress_bootstrap_seed = False
        was_bootstrap = self.last_lang is None
        if pinned is not None or not live:
            pass  # out-of-band decode / pinned model: no switch resolution
        else:
            if self.last_lang is None and self.dual_confirm:
                # session bootstrap: whisper-tiny alone is unreliable at short
                # lengths (docs/LID.md) and can guess a language SenseVoice
                # can't even arbitrate (a real-mic incident: whisper-tiny said
                # "ru" on segment 1 of a Japanese session and it collapsed
                # from there). Always confirm the very first segment against
                # SenseVoice's own LID, whatever whisper-tiny said.
                sv_probe, elapsed_ms = self._sv_probe(sv_probe, samples, sample_rate)
                if sv_probe is not None:
                    bootstrap_probe_lang = sv_lid_tag(sv_probe[1])
                probe_ms = elapsed_ms

            if self.dual_confirm and lang in DUAL_CONFIRM_LANGS:
                if lang != self.last_lang:
                    # docs/LID.md: for the 5 SenseVoice-covered languages,
                    # confirm a candidate switch with SenseVoice's own LID
                    # instead of the old length/repeat-count hysteresis (see
                    # resolve_dual_confirm). Reuse the bootstrap probe above
                    # if it already decoded this exact audio.
                    sv_lang = bootstrap_probe_lang
                    if sv_probe is None:
                        sv_lang = ""
                        sv_probe, elapsed_ms = self._sv_probe(sv_probe, samples, sample_rate)
                        if sv_probe is not None:
                            sv_lang = sv_lid_tag(sv_probe[1])
                        probe_ms += elapsed_ms
                    lang, switched = resolve_dual_confirm(lang, self.last_lang, speech_s, sv_lang)
                    suppress_fallback = speech_s is not None and speech_s < MIN_PROBE_S
                    if was_bootstrap and suppress_fallback:
                        suppress_bootstrap_seed = True
                    if switched:
                        # a confirmed dual-LID switch supersedes any hysteresis
                        # candidate the fallback (non-SV) path was accumulating
                        self._pending_lang, self._pending_count = None, 0
                # lang == last_lang: already the session language, nothing to resolve
            else:
                # European/other languages SenseVoice can't arbitrate: fall
                # back to the length + consecutive-detection hysteresis. At
                # bootstrap, decode via the SenseVoice probe above until
                # whisper-tiny's own candidate repeats lid_switch_confirm
                # times (see resolve_sticky_lang's bootstrap_probe_lang).
                lang, suppress_fallback, self._pending_lang, self._pending_count = resolve_sticky_lang(
                    lang, self.last_lang, speech_s, self.min_switch_s, self.lid_switch_confirm,
                    self._pending_lang, self._pending_count,
                    bootstrap_probe_lang=bootstrap_probe_lang,
                )

        t0 = time.perf_counter()
        sv_text = sv_probe[0] if sv_probe is not None else None
        sv_lang2 = sv_probe[1] if sv_probe is not None else None
        sv_timestamps = (sv_probe[2] if sv_probe is not None
                         and len(sv_probe) > 2 else [])
        text_source = ""
        if pinned is not None:
            # --mode single: route straight to the pinned model, no zh/yue
            # arbitration and no script-based re-decode below.
            if getattr(self, "forced_model", None) is not None:
                text, lang, tier = self._decode_pinned(samples, sample_rate)
            else:
                lang = self.forced_lang or ""
                rec, tier = self._route(lang)
                text = self._decode(rec, samples, sample_rate)
            text_source = tier
        elif lang == "zh":
            # whisper-tiny LID labels Cantonese as "zh" (measured 0/12 correct
            # on FLEURS yue), so let SenseVoice's internal LID arbitrate: keep
            # its transcript for yue, re-decode with Paraformer for true zh.
            # Reuse the switch-confirmation probe above if it already decoded
            # this exact audio through SenseVoice instead of a second pass.
            if sv_text is None:
                sv_probe, _elapsed_ms = self._sv_probe(sv_probe, samples, sample_rate)
                sv_text = sv_probe[0] if sv_probe is not None else None
                sv_lang2 = sv_probe[1] if sv_probe is not None else None
                sv_timestamps = (sv_probe[2] if sv_probe is not None
                                 and len(sv_probe) > 2 else [])
            if sv_text is not None:
                text = sv_text
                text_source = "sv"
                if "yue" in sv_lang2:
                    lang, tier = "yue", "sv"
                else:
                    rec, tier = self._get_with_fallback("pz")
                    text2 = self._decode(rec, samples, sample_rate)
                    if text2.strip():
                        text = text2
                        text_source = "pz"
            else:
                rec, tier = self._route(lang)
                text = self._decode(rec, samples, sample_rate)
                text_source = tier
        elif lang in ("ko", "yue") and sv_text is not None and sv_lid_tag(sv_lang2) == lang:
            # the switch-confirmation probe already decoded this exact audio
            # through the tier "ko"/"yue" routes to anyway; reuse it instead
            # of a second SenseVoice pass over the same samples.
            text, tier = sv_text, "sv"
            text_source = "sv"
        else:
            rec, tier = self._route(lang)
            text = self._decode(rec, samples, sample_rate)
            text_source = tier
        if (not text.strip() and tier != "omni" and not suppress_fallback
                and pinned is None):
            # safety net: the specialist came back empty (likely LID mistake);
            # the 1600-language generalist gets the last word. On a minimal
            # install (no omni model) the empty result stands: every other
            # _get() caller already tolerates ModelUnavailable, and letting
            # it escape here killed the whole live process mid-stream.
            # Manual mode pins ONE language: an empty decode (music, silence,
            # background noise) must stay empty instead of loading the
            # generalist that set_forced_lang just released.
            try:
                omni = self._get("omni")
            except ModelUnavailable:
                omni = None
            if omni is not None:
                text = self._decode(omni, samples, sample_rate)
                tier = "omni"
                text_source = "omni"
        corrected = script_corrected_lang(lang, text)
        if pinned is None and live and text.strip() and corrected != lang:
            # the decoded script contradicts the LID tag (romaji-mangled
            # English under a ja tag, CJK under a non-CJK tag): re-decode
            # with the right model before anyone sees the final.
            if corrected == "ja" and not _has_kana(text) and "sv" not in self._unavailable:
                # han-only text is just as likely zh/yue as ja; let
                # SenseVoice's internal LID arbitrate instead of assuming
                # (assuming ja here cost yue 7.4% -> 24% CER, iteration 27)
                try:
                    sv2 = self._get("sv")
                except ModelUnavailable:
                    sv2 = None
                text2, sv_lang = (self._decode_full(sv2, samples, sample_rate)
                                  if sv2 is not None else ("", ""))
                if text2.strip():
                    if "yue" in sv_lang:
                        lang, tier, text = "yue", "sv", text2
                        text_source = "sv"
                    elif "zh" in sv_lang:
                        text3 = self._decode(self._get_with_fallback("pz")[0], samples, sample_rate)
                        lang, tier, text = "zh", "pz", (text3 if text3.strip() else text2)
                        text_source = "pz" if text3.strip() else "sv"
                    elif "ja" in sv_lang:
                        rec3, actual = self._get_with_fallback(AUTO_JA_TIER)
                        text3 = self._decode(rec3, samples, sample_rate)
                        lang, tier, text = "ja", actual, (text3 if text3.strip() else text2)
                        text_source = actual if text3.strip() else "sv"
                    elif "ko" in sv_lang:
                        lang, tier, text = "ko", "sv", text2
                        text_source = "sv"
            else:
                rec2, tier2 = self._route(corrected)
                text2 = self._decode(rec2, samples, sample_rate)
                if text2.strip():
                    lang, tier, text = corrected, tier2, text2
                    text_source = tier2

        # Fixed postprocessing order (see itn_cjk.py's module docstring):
        #   CJK ITN -> punctuation restore (ja/zh) -> user --replace, applied
        # LAST so it can always override anything the earlier stages produced
        # (the zh branch of _replace also runs zh_digit + zh_space).
        if lang in itn_cjk.APPLICABLE_LANGS and text.strip():
            overrides = self._itn_overrides
            text = itn_cjk.convert(text, lang, exclude=overrides.exclude,
                                   force=overrides.force)
        if lang == "ko" and text.strip() and self.ko_spacer is not None:
            try:
                # SenseVoice emits a space between every token; Kiwi restores
                # real Korean word spacing (docs/BENCHMARKS.md iteration 20)
                text = self.ko_spacer.space(text, reset_whitespace=True)
            except Exception:
                pass
        # Keep the pre-punctuation text for the sentence buffer: when the
        # held tail and the next segment are re-punctuated together, CT must
        # see raw text, not a string with a terminal period already appended.
        if (text_source == PJA_TIER and _STRIP_PJA_NATIVE_PUNCT
                and lang == "ja" and self.punct is not None):
            text = _strip_ja_native_punct(text)
        raw_text = text
        if lang == "ja" and text.strip() and self.punct is not None:
            try:
                text = self.punct.restore(text)
            except Exception:
                pass  # a punctuation failure must never lose the transcription
        if (lang == "zh" and text.strip() and self.punct_zh is not None
                and text_source != "sv"):
            try:
                # Paraformer-zh emits no punctuation; restore 、。？！ like
                # SenseVoice's partial drafts do (user report: finals lost
                # the punctuation the 0-2s draft had). When pz came back
                # empty and this text is SenseVoice's, its own punctuation
                # is authoritative -- running CT again would mix two
                # punctuation models on one line.
                text = self.punct_zh.restore(text)
            except Exception:
                pass  # a punctuation failure must never lose the transcription
        elif lang == "zh" and text.strip() and text_source == "sv":
            # Manual SenseVoice (or the pz-empty fallback) carries native
            # punctuation. CT is deliberately not loaded here, but the
            # model-free phrase-cut rules still apply (今天的。主要内容 /
            # 新版。模型); real terminal sentence ends are left alone.
            try:
                from punct_zh import PunctuatorZh

                text = PunctuatorZh._repair_false_periods(text)
            except Exception:
                pass
        text = self._replace(text, lang == "zh")
        decode_ms = (time.perf_counter() - t0) * 1000

        if live and text.strip() and not suppress_bootstrap_seed:
            # empty results must not poison the sticky language; neither
            # must a too-short bootstrap noise blip (suppress_bootstrap_seed)
            self.last_lang = lang
        return {"text": text, "raw_text": raw_text,
                "lang": lang, "tier": tier, "lid_ms": lid_ms,
                "decode_ms": decode_ms, "probe_ms": probe_ms,
                "text_source": text_source or tier,
                "sv_timestamps": sv_timestamps}
