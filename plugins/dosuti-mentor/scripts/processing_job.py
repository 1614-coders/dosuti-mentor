"""Checkpointed processing in a private job folder, serialized by an OS lock."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid
import wave
from worker_io import current as job_io
import speech_adapter


def atomic_json(path, value):
    job_io(path.parent).json(path.name, value)


def atomic_text(path, value):
    job_io(path.parent).text(path.name, value)

from model_readiness import inspect_model, model_lock
from source_integrity import file_hash, source_matches, evidence_hashes, verify_evidence, verification_session, SourceDrift
from storage_lock import file_lock
from screen_evidence import extract_frames
from media_input import PIPELINE_VERSION, probe_media, extract_audio, timeline_end

MANAGED = ('audio.wav', 'frames', 'manifest.json', 'transcript.json', 'transcript.md',
           'tutor_packet.json', 'tutor_context.md', 'TUTOR_RULES.md', 'visual_notes.json', 'progress.json')
USER_FILES = ('progress.json', 'visual_notes.json')
# Windows st_ctime is creation time, so retain full source rehashes there.
CACHE_SOURCE_HASHES = os.name != 'nt'


def pcm_duration(path):
    with wave.open(str(path), 'rb') as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000) or audio.getnframes() == 0:
            raise ValueError('Expected nonempty mono 16-bit PCM at 16 kHz')
        return audio.getnframes() / 16000


def persist(folder, state):
    atomic_json(folder / 'checkpoint.json', state)


def quarantine_attempt(out, preserved):
    """Preserve failed derived files through anchored copies, never rename/delete them."""
    job_io(out).quarantine(preserved)


def process_with_retry(args, ffmpeg, out, report):
    from mac_source_retry import capture, retry_proof, require_same
    before = capture(args.video)
    # Another chat may create these during preparation; they are never worker cache.
    preserved = set(USER_FILES)
    try:
        return process(args, ffmpeg, out, report)
    except SourceDrift as error:
        # The job lock stays at its original inode while its working set is retired.
        quarantine_attempt(out, preserved)
        proof = retry_proof(args.video, before, error)
        if proof is None: raise
        checksum = error.checksum
    require_same(args.video, proof, checksum)
    report('verify')
    try:
        state = process(args, ffmpeg, out, report)
    except SourceDrift:
        quarantine_attempt(out, preserved)
        raise
    try:
        require_same(args.video, proof, checksum)
        if state['source_sha256'] != checksum: raise ValueError('Retry source does not match the original attempt')
    except BaseException:
        quarantine_attempt(out, preserved)
        raise
    return state


def run_job(args, ffmpeg):
    from worker_io import session
    with session(args.output) as io:
        out = io.out
        with file_lock(out / '.processing.lock', directory_fd=io.fd):
            io.enroll()
            state = None
            from processing_status import Reporter
            report = Reporter(out, writer=lambda value: io.json('processing-status.json', value))
            report.set('verify')
            try:
                state = process_with_retry(args, ffmpeg, out, report.set)
                if 'packet' in state['stages']:
                    io.initialize_user_files()
                    state['status'] = 'complete'
                    persist(out, state)
                terminal = ('complete' if state.get('status') == 'complete' else
                            'recognized' if 'recognition' in state['stages'] else 'prepared')
                io.check(); report.set(terminal, 'complete')
                io.owner.published = True
                return state
            except BaseException as error:
                try:
                    io.owner.guard.check()
                    report.set(report.data['stage'], 'interrupted' if isinstance(error, (KeyboardInterrupt, SystemExit)) else 'failed', error)
                    if (out / 'checkpoint.json').is_file():
                        state = io.read_json('checkpoint.json')
                        if io.force_fresh:
                            state['stages'] = {}; state.pop('media', None); state['status'] = 'unverified'
                        state['last_error'] = type(error).__name__ + ': ' + str(error)[:300]
                        persist(out, state)
                except Exception as failure:
                    error.add_note('Worker error metadata preserved without unsafe retry: ' + str(failure))
                raise


@verification_session(paths=lambda args, ffmpeg, out, report=None: [args.video] if CACHE_SOURCE_HASHES else [])
def process(args, ffmpeg, out, report=lambda stage, **details: None):
    from cpu_policy import policy
    limits = policy(getattr(args, 'cpu_mode', 'standard'))
    experimental = getattr(args, 'experimental_asr', None)
    extraction_options = dict(threads=limits['ffmpeg_threads']) if limits['ffmpeg_threads'] else {}
    if experimental:
        from preparation_thermal import ffmpeg_threads
        extraction_options = dict(threads=ffmpeg_threads())
    if experimental:
        print(f"Parakeet CPU+ANE, FFmpeg threads: {extraction_options['threads']}", flush=True)
    else:
        print(f"CPU mode: {limits['mode']} ({limits['asr_threads']} ASR threads); completed stages are reused", flush=True)
    checksum = file_hash(args.video)
    inputs = dict(start=args.start, duration=args.duration, frame_every=args.frame_every,
                  audio_track=getattr(args, 'audio_track', None), audio_channel=getattr(args, 'audio_channel', None))
    io = job_io(out)
    fresh = io.force_fresh
    io.force_fresh = False
    checkpoint = out / 'checkpoint.json'
    if checkpoint.exists() and not fresh:
        if not args.resume:
            raise ValueError('Use --resume for this existing job, or a fresh output directory')
        state = io.read_json('checkpoint.json')
        source_matches(state, checksum)
        if state.get('pipeline_version') != PIPELINE_VERSION:
            raise ValueError('Legacy processing timeline; use a fresh output or course.py prepare --rebuild')
        if state.get('inputs') != inputs:
            raise ValueError('Resume arguments or frame interval differ; use a fresh output directory')
    else:
        state = dict(schema_version=2, pipeline_version=PIPELINE_VERSION, source_sha256=checksum, inputs=inputs, stages={})
        manifest = out / 'manifest.json'
        if manifest.exists() and not fresh:
            if not args.resume:
                raise ValueError('Use a fresh output directory or --resume')
            old = json.loads(manifest.read_text())
            source_matches(old, checksum)
            if old.get('pipeline_version') != PIPELINE_VERSION:
                raise ValueError('Legacy processing timeline; use a fresh output or course.py prepare --rebuild')
            verify_evidence(out, old, transcript='transcript.json' in old.get('evidence_sha256', {}), audio=True)
            if (old['start'], old['requested_duration'], old.get('extraction', {}).get('frame_every')) != (args.start, args.duration, args.frame_every):
                raise ValueError('Resume arguments or frame interval differ; use a fresh output directory')
            if old.get('recognition') and not args.prepare_only:
                raise ValueError('Legacy recognition has no checkpoint; use a fresh output directory')
            state['media'] = old['media']
            state['stages']['audio'] = dict(sha256=old['audio_sha256'], duration=pcm_duration(out / 'audio.wav'), quality=old['audio_quality'])
            state['stages']['frames'] = dict(items=old['frames'], hashes={f['file']: old['evidence_sha256'][f['file']] for f in old['frames']})
        elif not fresh and any((out / name).exists() for name in MANAGED if name not in USER_FILES):
            if not args.resume:
                raise ValueError('Unfinished files without a checkpoint; use --resume to preserve and rebuild them')
            quarantine_attempt(out, set(USER_FILES))
            io.force_fresh = False
            print('Preserved unverified old files; rebuilding from pinned source', flush=True)
        persist(out, state)
    stages = state['stages']
    if 'media' not in state:
        report('probe')
        state['media'] = probe_media(args.video)
        persist(out, state)
    media = state['media']
    duration = min(args.duration, timeline_end(media) - args.start)
    if duration <= 0:
        raise ValueError('No audio/video in requested interval')
    from resource_preflight import inspect as inspect_resources, enforce
    recognition_needed = not args.prepare_only and 'recognition' not in stages
    pending = any(name not in stages for name in ('audio', 'frames')) or (
        not args.prepare_only and 'packet' not in stages)
    resources = inspect_resources(out, duration, audio_needed='audio' not in stages,
                                  recognition_needed=recognition_needed, pending=pending)
    report('resources', resources=resources)
    enforce(resources)
    if 'audio' not in stages:
        report('audio')
        print('Extracting audio…', flush=True)
        with nullcontext():
            temporary, quality = extract_audio(args.video.resolve(), out, args.start, duration, media, ffmpeg,
                audio_track=inputs['audio_track'], audio_channel=inputs['audio_channel'], storage=io, **extraction_options)
            pcm_duration(temporary)
            if file_hash(args.video) != checksum:
                raise ValueError('Video changed during extraction; use a fresh output directory')
            io.publish_audio(temporary)
            stages['audio'] = dict(sha256=file_hash(out / 'audio.wav'), duration=duration, quality=quality,
                                   execution=limits)
            persist(out, state)
    elif not (out / 'audio.wav').is_file() or file_hash(out / 'audio.wav') != stages['audio']['sha256']:
        raise ValueError('Prepared audio integrity changed; use course.py prepare --rebuild')
    if 'frames' not in stages:
        report('frames')
        staging = io.frames_folder()
        print('Extracting screen frames…', flush=True)
        visual_gaps = []
        if experimental and media.get('video'):
            from screen_evidence import recover_frames
            from preparation_thermal import ffmpeg_threads
            frames, visual_gaps = recover_frames(args.video,staging,args.start,stages['audio']['duration'],
                args.frame_every,ffmpeg,scene_changes=True,storage=io,threads=ffmpeg_threads())
        else:
            frames=(extract_frames(args.video,staging,args.start,stages['audio']['duration'],args.frame_every,ffmpeg,
                scene_changes=True,storage=io,**extraction_options) if media.get('video') else [])
        io.check()
        if file_hash(args.video) != checksum:
            raise ValueError('Video changed during extraction; use a fresh output directory')
        prefix = staging.relative_to(out).as_posix()
        for frame in frames: frame['file']=prefix+'/'+frame['file']
        stages['frames'] = dict(items=frames, hashes=evidence_hashes(out, dict(frames=frames)), execution=limits,
            selection='scene_or_periodic_v1' if media.get('video') else 'audio_only')
        if experimental:
            stages['frames']['visual_gaps'] = visual_gaps
        persist(out, state)
    metadata = dict(source=args.video.name, source_path=str(args.video.resolve()), source_size=args.video.stat().st_size,
        source_sha256=checksum, source_revision='sha256:' + checksum, start=args.start,
        requested_duration=args.duration, actual_duration=stages['audio']['duration'],
        pipeline_version=PIPELINE_VERSION, media=media, audio_quality=stages['audio']['quality'],
        extraction=dict(frame_every=args.frame_every,frame_selection=stages['frames'].get('selection','legacy_periodic')), audio_sha256=stages['audio']['sha256'],
        frames=stages['frames']['items'], evidence_sha256=dict(stages['frames']['hashes']),
        limitations=['Periodic frames may miss brief code changes.', 'Speech and code require verification.'])
    if stages['frames'].get('selection')=='scene_or_periodic_v1':
        metadata['limitations'].append('Scene candidates are pixel changes, not verified slide/code/table interpretations.')
    if not media.get('video'):
        metadata['limitations'].append('Audio-only source; no visual evidence.')
    if experimental:
        metadata['visual_gaps'] = stages['frames']['visual_gaps']
        if metadata['visual_gaps']:
            metadata['limitations'].append('Unresolved video intervals; visual evidence is incomplete.')
    verify_evidence(out, metadata, transcript=False, audio=True)
    if args.prepare_only:
        # A completed recognition must never be downgraded by a prepare-only call.
        if 'recognition' not in stages:
            atomic_json(out / 'manifest.json', metadata)
        state.pop('last_error', None)
        persist(out, state)
        print(f'Prepared audio/frames: {out}', flush=True)
        return state
    model_path = Path(args.model)
    if not model_path.is_dir():
        raise ValueError('A complete local --model folder is required; use course.py prepare to install it')
    if experimental:
        from parakeet_profile import fingerprint
        settings = dict(model=fingerprint(experimental.identity), asr=experimental.identity)
        previous = stages.get('recognition')
        if previous and (previous['settings'] != settings or
                         file_hash(out / 'transcript.json') != previous['sha256']):
            raise ValueError('Experimental transcript identity changed')
    else:
        with model_lock(model_path):
            identity = inspect_model(model_path)
            settings = speech_adapter.settings(identity['fingerprint'], args.language, args.prompt)
            previous = stages.get('recognition')
            if previous and previous['settings'] != settings:
                raise ValueError('Recognition settings changed; use a fresh output directory')
            if previous:
                if not (out / 'transcript.json').is_file() or file_hash(out / 'transcript.json') != previous['sha256']:
                    raise ValueError('Transcript integrity changed; use course.py prepare --rebuild')
            else:
                report('model_load')
                import onnxruntime
                onnxruntime.disable_telemetry_events()
                from faster_whisper import WhisperModel
                print(f'Loading local model {model_path}…', flush=True)
                with nullcontext():
                    model = WhisperModel(str(model_path), device='cpu', compute_type='int8', cpu_threads=limits['asr_threads'])
                    from bounded_features import BoundedFeatureExtractor
                    model.feature_extractor = BoundedFeatureExtractor(model.feature_extractor)
    if not previous:
        report('asr')
        with nullcontext():
            if experimental:
                silent = metadata['audio_quality']['status'] in ('silent','no_audio_track')
                records, assessment = experimental.recognize(out/'audio.wav',args.start,
                    metadata['actual_duration'],silent=silent)
            else:
                from pcm_audio import read_pcm
                audio = read_pcm(out / 'audio.wav')
                from bounded_vad import install as install_bounded_vad
                silent = metadata['audio_quality']['status'] in ('silent','no_audio_track')
                if not silent:
                    install_bounded_vad()
                records, assessment = speech_adapter.recognize(
                    model, audio, args.start, metadata['actual_duration'], args.language,
                    args.prompt, silent=silent)
                del audio, model
            for record in records:
                print(f"ASR source time: {record['end']:.2f}", flush=True)
            if file_hash(args.video) != checksum:
                raise ValueError('Video changed during recognition; use a fresh output directory')
            verify_evidence(out, metadata, transcript=False, audio=True)
            records.sort(key=lambda r:(r['start'],r['end']))
            atomic_json(out / 'transcript.json', records)
            atomic_text(out / 'transcript.md', '# Автоматическое распознавание; требует проверки\n\n' +
                        '\n\n'.join(f'[{r["start"]:.2f}–{r["end"]:.2f}] {r["text"]}' for r in records))
            stages['recognition'] = dict(settings=settings, sha256=file_hash(out / 'transcript.json'),
                info=dict(model=str(model_path), language=args.language, segments=len(records),
                          assessment=assessment,
                          **(dict(profile='parakeet', device='cpuAndNeuralEngine',
                                 ffmpeg_threads=extraction_options['threads']) if experimental else
                             dict(cpu_mode=limits['mode'], cpu_threads=limits['asr_threads'], feature_extraction='bounded_logmel_v1', vad_batch_frames=512,
                                  speech_collection='original_pcm_groups_v1')),
                          discarded_zero_or_outside_segments=len(assessment['excluded_hypotheses'])))
            persist(out, state)
    metadata['recognition'] = stages['recognition']['info']
    if not metadata['recognition']['segments']:
        metadata['audio_quality'] = dict(metadata['audio_quality'],
            warnings=metadata['audio_quality']['warnings'] + ['no_speech_recognized_requires_review'])
    if metadata['recognition'].get('discarded_zero_or_outside_segments'):
        metadata['audio_quality']=dict(metadata['audio_quality'],
            warnings=metadata['audio_quality']['warnings']+['asr_segments_outside_coverage_require_review'])
    if metadata['recognition']['assessment']['review_intervals']:
        metadata['audio_quality'] = dict(metadata['audio_quality'],
            warnings=metadata['audio_quality']['warnings'] + ['asr_intervals_require_review'])
    metadata['run_settings'] = stages['recognition']['settings']
    metadata['evidence_sha256']['transcript.json'] = stages['recognition']['sha256']
    verify_evidence(out, metadata, audio=True)
    if 'packet' in stages:
        if not (out / 'tutor_packet.json').is_file() or file_hash(out / 'tutor_packet.json') != stages['packet']['sha256']:
            raise ValueError('Packet integrity changed; use course.py prepare --rebuild')
        print(f'Reusing completed job: {out}', flush=True)
    else:
        report('packet')
        atomic_json(out / 'manifest.json', metadata)
        from tutor_packet import build_packet
        build_packet(out, initialize=False, writer=lambda path, text: io.text(path.name, text))
        stages['packet'] = dict(sha256=file_hash(out / 'tutor_packet.json'))
    state.pop('last_error', None)
    persist(out, state)
    return state
