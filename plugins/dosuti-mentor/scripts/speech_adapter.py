"""One PCM clock per extraction. VAD proposes pauses, never a compressed clock."""
from copy import deepcopy
from functools import lru_cache
from importlib.metadata import version
import re

from lecture_context import number

RATE = 16000
VAD = dict(threshold=0.5, min_silence_duration_ms=500, speech_pad_ms=120)
JOIN = 10400  # 650 ms after VAD padding
PAD = 4000    # 250 ms, less than half the minimum inter-group gap
SWITCH = .65
DECODE = dict(beam_size=5, best_of=5, condition_on_previous_text=True,
              temperature=[0., .2, .4, .6, .8, 1.], prompt_reset_on_temperature=.5,
              compression_ratio_threshold=2.4, log_prob_threshold=-1.,
              no_speech_threshold=.6, vad_filter=False)


@lru_cache(maxsize=1)
def runtime():
    return {name: version(name) for name in ('faster-whisper', 'ctranslate2', 'onnxruntime')}


def policy():
    return dict(adapter='speech-v1', engine='faster-whisper', runtime=dict(runtime()),
                device='cpu', compute_type='int8', rate=RATE, vad=dict(VAD),
                join_samples=JOIN, pad_samples=PAD, switch=SWITCH, decode=deepcopy(DECODE))


def settings(fingerprint, language, prompt):
    return dict(model_fingerprint=fingerprint, language=language, prompt=prompt, asr=policy())


def plan(samples, intervals):
    """Preserve every detected sample in exactly one padded decoder input."""
    groups = []
    for item in intervals:
        a, b = item['start'], item['end']
        if (type(a) is not int or type(b) is not int or not 0 <= a < b <= samples
                or (groups and a < groups[-1][1])):
            raise ValueError('Invalid VAD interval')
        if groups and a - groups[-1][1] <= JOIN:
            groups[-1][1] = b
        else:
            groups.append([a, b])
    return [(max(0, a-PAD), min(samples, b+PAD)) for a, b in groups]


def detect(audio):
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    return get_speech_timestamps(audio, VadOptions(**VAD))


def select_language(model, pcm, preferred):
    if preferred not in ('ru', 'en') or len(pcm) <= 2*RATE:
        return preferred, None, None
    candidate, confidence, _ = model.detect_language(audio=pcm)
    confidence = number(float(confidence), 'Language probability')
    if not 0 <= confidence <= 1:
        raise ValueError('Invalid language probability')
    selected = candidate if candidate in ('ru', 'en') and confidence >= SWITCH else preferred
    return selected, candidate, confidence


def recognize(model, audio, origin, duration, language, prompt, *, silent=False):
    """Return original hypotheses plus review intervals, never verified learning."""
    origin = number(origin, 'Extraction start')
    duration = number(duration, 'Extraction duration')
    if origin < 0 or duration <= 0 or not len(audio):
        raise ValueError('Invalid audio coverage')
    n = len(audio)
    # Very short edge clips cannot provide useful pause context. Keep them intact.
    spans = [] if silent else ([(0, n)] if n <= 2*RATE else plan(n, detect(audio)))
    rows, review, rejected = [], [], []
    def flag(kind, start, end):
        review.append(dict(reason=kind, start=start, end=end))

    def absolute(sample):
        return origin + min(duration, sample/RATE)

    cursor = ordinal = 0
    last_text = None
    seen_runs = set()
    for a, b in spans:
        left, right = absolute(a), absolute(b)
        if right <= left:
            raise ValueError('Speech outside extraction')
        if cursor < a:
            flag('vad_excluded_unverified', absolute(cursor), left)
        cursor = b
        pcm = audio[a:b]
        selected, candidate, probability = select_language(model, pcm, language)
        warnings = []
        if candidate and (candidate != selected or probability < SWITCH):
            warnings.append('uncertain_language')
        if selected != language:
            warnings.append('language_switch')
        if len(pcm) > 30*RATE:
            warnings.append('long_group_check_language_and_coverage')
        segments, _ = model.transcribe(pcm, language=selected, initial_prompt=prompt or None, **DECODE)
        covered = left
        count = 0
        for segment in segments:
            ordinal += 1
            u = number(segment.start, 'ASR start')
            v = number(segment.end, 'ASR end')
            if v < u or not isinstance(segment.text, str):
                raise ValueError('Invalid ASR segment')
            raw_start, raw_end = left + u, left + v
            start, end = max(left, raw_start), min(right, raw_end)
            if end <= start:
                rejected.append(dict(asr_segment_index=ordinal, text=segment.text,
                                     asr_start=raw_start, asr_end=raw_end,
                                     samples=[a,b], reason='outside_or_zero'))
                continue
            flags = warnings.copy()
            if start - covered > 1:
                flag('possible_speech_gap', covered, start)
                flags.append('possible_speech_gap')
            if start < covered - .25:
                flags.append('overlapping_hypotheses')
            if start <= origin+.1 or end >= origin+duration-.1:
                flags.append('check_range_boundary')
            covered = max(covered, end)
            words = re.findall(r'\w+', segment.text.casefold())
            triples = list(zip(words, words[1:], words[2:]))
            # Never collapse observations. A repeated phrase can be intentional.
            repeated = len(words) >= 5 and tuple(words) in seen_runs
            if repeated or (words and words == last_text) or len(set(triples)) < len(triples):
                flags.append('possible_repetition')
            seen_runs.add(tuple(words))
            last_text = words
            lp = number(segment.avg_logprob, 'ASR log probability')
            ns = number(segment.no_speech_prob, 'ASR silence')
            cr = number(segment.compression_ratio, 'ASR compression')
            if selected == 'en' and re.search('[а-яё]', segment.text.casefold()):
                flags.append('check_mixed_language')
            if selected == 'ru' and len(re.findall(r'[A-Za-z]+', segment.text)) >= 3:
                flags.append('check_mixed_language')
            if lp < -1 or ns > .6 or cr > 2.4 or not words:
                flags.append('check_possible_hallucination')
            rows.append(dict(start=start, end=end, text=segment.text.strip(),
                             asr_segment_index=ordinal, asr_start=raw_start, asr_end=raw_end,
                             avg_logprob=lp, no_speech_prob=ns, compression_ratio=cr,
                             asr_samples=[a,b], asr_language=selected,
                             detected_language=candidate, language_probability=probability,
                             asr_warnings=flags))
            count += 1
        if not count:
            flag('speech_without_transcript', left, right)
        elif right - covered > 1:
            flag('possible_speech_gap', covered, right)
    if cursor < n or absolute(n) < origin + duration:
        flag('vad_excluded_unverified' if spans else 'no_speech_unverified',
             absolute(cursor), origin+duration)
    rows.sort(key=lambda r: (r['start'], r['end']))
    return rows, dict(meaning_verified=False, review_intervals=review,
                      excluded_hypotheses=rejected, groups=len(spans))
