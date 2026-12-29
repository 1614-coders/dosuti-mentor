"""Resumable technical preparation of a registered local lecture on Apple Silicon."""
import argparse
from contextlib import redirect_stdout, nullcontext
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import course
import speech_adapter
import parakeet_profile
from preparation_thermal import ThermalPause
from lecture_snapshot import Fence
from evidence_intake import Reads, asset, paths
from evidence_layer import Conflict, encoded, sha
from evidence_store import open_catalog
from lecture_context import coverage, interval, number
from media_input import PIPELINE_VERSION, probe_media, timeline_end
from preparation_status import describe
from source_integrity import digest
from storage_lock import file_lock
from safe_zip_import import identity

MIB = 1024**2
FRAME_BYTES = 40*MIB
MAX_SPAN = 300
MIN_CORE = 4


@dataclass(frozen=True)
class Span:
    a: float
    b: float
    total: float

    @property
    def start(self):
        return max(0., self.a-1.)

    @property
    def stop(self):
        return min(self.total, self.b+1.)

    @property
    def window(self):
        # Intake retains the COMPLETE intersecting packet, including its halo.
        # Exclude adjoining packets from this catalogue, not from the source.
        return (self.a+1.25 if self.a else 0.,
                self.b-1.25 if self.b < self.total else self.total)

    def owns(self, t):
        return self.a <= t < self.b

    def split(self):
        mid = (self.a+self.b)/2
        if min(mid-self.a, self.b-mid) < MIN_CORE:
            raise ValueError('Frame budget exceeded at minimum range; preserve evidence')
        return Span(self.a, mid, self.total), Span(mid, self.b, self.total)


def plan(duration):
    if number(duration, 'Video duration') <= 0:
        raise ValueError('Video duration must be positive')
    count = math.ceil(duration/MAX_SPAN)
    left = 0.
    for i in range(1, count+1):
        right = duration if i == count else duration*i/count
        yield Span(left, right, duration)
        left = right


class SplitRequired(ValueError):
    range_split = True


@dataclass(frozen=True)
class Guard:
    identity: tuple

    def worker_failure(self, folder):
        with Reads() as reads:
            try:
                state, _ = reads.json(folder/'checkpoint.json')
            except FileNotFoundError:
                return
        if (state.get('source_sha256') == self.identity[1] and
                state.get('last_error') == 'ValueError: Frame stream exceeds 256 MiB'):
            raise SplitRequired('Worker frame stream limit')

    def before_publish(self, folder):
        with Reads() as reads:
            manifest, _ = reads.json(folder/'manifest.json')
            total = 0
            for row in manifest['frames']:
                name = row['file']
                path = asset(folder, name)
                reads.read(path, expected=digest(manifest['evidence_sha256'][name]), retain=False)
                size = reads.observed[str(path)][0][2]
                if size > 8*MIB:
                    raise ValueError('One frame exceeds the Evidence object limit')
                total += size
                if total > FRAME_BYTES:
                    raise SplitRequired('Split before range publication')


def job_usage(directory):
    # Check only private worker files, never follow course links or prune jobs.
    def fail(error):
        raise error
    total = 0
    with Reads() as reads:
        try:
            fd = reads.guard.pin(directory/'.jobs')
        except FileNotFoundError:
            return 0
        for _, _, files, parent in os.fwalk('.', dir_fd=fd, onerror=fail, follow_symlinks=False):
            for name in files:
                entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISREG(entry.st_mode):
                    total += entry.st_size
    if total > 16*1024*MIB:
        raise OSError('Worker cache high-water mark; review completed jobs before resuming')
    return total


def capacity(directory, cache):
    # Admission thresholds between bounded operations, never an eviction policy.
    for path in (directory, cache.parent, Path(tempfile.gettempdir())):
        if shutil.disk_usage(path).free < 1024*MIB:
            raise OSError('Less than 1 GiB free; preserve checkpoints and free space')
    total = wal = 0
    if cache.is_symlink():
        raise ValueError('Linked Evidence cache')
    if cache.exists():
        with os.scandir(cache) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('Unexpected Evidence cache entry')
                if (info.st_uid != os.getuid() or info.st_nlink != 1
                        or not os.access(entry.path, os.R_OK | os.W_OK)):
                    if not entry.is_symlink() and not os.path.lexists(entry.path):
                        continue
                    raise ValueError('Unsafe or inaccessible cache entry')
                total += info.st_size
                if entry.name.endswith('-wal'):
                    wal += info.st_size
    if total > 16*1024*MIB or wal > 256*MIB:
        raise OSError('Evidence cache or WAL high-water mark; release readers and inspect storage')
    return dict(cache_bytes=total, wal_bytes=wal)


def registry(directory):
    with Reads() as reads:
        raw, revision = reads.json(directory/'lesson.json')
    if raw['id'] != directory.name:
        raise ValueError('Lesson identity changed')
    return paths(raw, directory.parent.parent), revision


def job(data, settings):
    base = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    row = data.get('processing_jobs', {}).get(base)
    if row is None:
        return 'missing', None
    if not re.fullmatch(re.escape(base) + r'(?:-[0-9a-f]{8})?', row['job_key']):
        raise ValueError('Unsafe range job identity')
    if row['settings'] != settings:
        raise ValueError('Range settings mismatch')
    if row.get('range_split') is True and row['status'] == 'failed':
        return 'split', None
    # A delivery failure can follow the registry commit. Never rerun that
    # worker if its activated fragment is present and passes full validation.
    if row['status'] != 'complete' and row.get('activation_status') != 'active':
        return row['status'], None
    active = [f for f in data['prepared_fragments']
              if f.get('job_base') == base and f.get('job_key') == row['job_key']]
    if row.get('activation_status') != 'active' or len(active) != 1:
        raise ValueError('Range inactive or ambiguous; preserve explicit selection')
    return 'registered', active[0]


def verify(directory, fragment, settings, span):
    folder = Path(fragment['folder'])
    if folder.parent != directory/'prepared':
        raise ValueError('Unexpected preparation directory')
    with Reads() as reads:
        marker, _ = reads.json(folder/'publication.json')
        manifest, _ = reads.json(folder/'manifest.json')
        packet, _ = reads.json(folder/'tutor_packet.json', digest(fragment['packet_sha256']))
        speech = json.loads(reads.read(folder/'transcript.json',
                                      expected=digest(manifest['evidence_sha256']['transcript.json'])))
        reads.read(folder/'audio.wav', expected=digest(manifest['audio_sha256']), retain=False)
    if (marker.get('job_key') != fragment['job_key'] or
            marker.get('packet_sha256') != fragment['packet_sha256'] or
            any(x.get('source_sha256') != settings['source_sha256'] for x in (fragment, manifest, packet))):
        raise ValueError('Publication identity mismatch')
    bounds = interval(packet['coverage'], 'Packet coverage')
    if (bounds != interval(fragment['coverage'], 'Registration') or bounds[0] != span.start
            or abs(bounds[1]-span.stop) > math.ulp(span.stop)
            or manifest['start'] != span.start or manifest['actual_duration'] != settings['duration']
            or manifest['requested_duration'] != settings['duration']):
        raise ValueError('Incomplete range coverage')
    expected = parakeet_profile.run_settings(settings)
    if (manifest.get('run_settings') != expected or manifest.get('pipeline_version') != PIPELINE_VERSION
            or packet.get('pipeline_version') != PIPELINE_VERSION
            or manifest['extraction']['frame_every'] != settings['frame_every']
            or not manifest.get('recognition') or packet.get('recognition') != manifest['recognition']
            or manifest['recognition']['segments'] != len(packet['speech'])
            or not isinstance(speech, list)
            or [(r['start'], r['end'], r['text']) for r in packet['speech']] !=
            [(r['start'], r['end'], r['text']) for r in speech]
            or (not packet['frames'] and not manifest.get('visual_gaps'))
            or packet.get('visual_gaps') != manifest.get('visual_gaps')
            or [(r['file'],r['approx_seconds']) for r in packet['frames']] !=
            [(r['file'],r['approx_seconds']) for r in manifest['frames']]):
        raise ValueError('Incomplete range stages')
    issues = packet.get('visual_gaps', [])
    if not isinstance(issues,list) or any(
            not span.start <= item['start'] < item['end'] <= span.stop for item in issues):
        raise ValueError('Invalid visual gap record')
    return issues


def parse_inputs(description, *, search=False):
    # Preserve explicit options until mode admission, including explicit defaults.
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False,
                                     argument_default=argparse.SUPPRESS)
    def path(value):
        if not value.strip():
            raise argparse.ArgumentTypeError('Empty path')
        return Path(value)

    parser.add_argument('--course', type=path, required=True)
    parser.add_argument('--lesson', required=True)
    parser.add_argument('--model-path', type=path, required=not search)
    parser.add_argument('--asr-profile', choices=['faster-whisper','parakeet'])
    parser.add_argument('--parakeet-worker', type=path)
    parser.add_argument('--parakeet-worker-sha256')
    parser.add_argument('--language')
    parser.add_argument('--prompt')
    parser.add_argument('--audio-track', type=int)
    parser.add_argument('--audio-channel', type=int)
    parser.add_argument('--frame-every', type=float)
    defaults = dict(language='ru', prompt='', audio_track=None, audio_channel=None, frame_every=10.,
                    asr_profile='faster-whisper', parakeet_worker=None, parakeet_worker_sha256=None)
    if search:
        parser.add_argument('--ocr', action='append', metavar='N:KEY')
        parser.add_argument('--generation')
        parser.add_argument('--window', type=int)
        parser.add_argument('--occurrence', type=int)
        parser.add_argument('--limit', type=int)
        parser.add_argument('--budget', type=int)
        parser.add_argument('--rebuild', action='store_true')
        op = parser.add_mutually_exclusive_group(required=True)
        op.add_argument('--query')
        op.add_argument('--detail')
    else:
        parser.add_argument('--cpu-mode', choices=['standard','economy'])
        parser.add_argument('--details', action='store_true', help='Include range and Evidence tokens')
        goal = parser.add_mutually_exclusive_group()
        goal.add_argument('--goal-events',action='store_true',help='Stream provisional semantic ranges as JSONL')
        goal.add_argument('--goal-finalize',action='store_true',help='Verify all semantic checkpoints and save blocks from JSON stdin')
        parser.add_argument('--inspect', action='store_true', help='Validate without starting workers')
    supplied = vars(parser.parse_args())
    seen = set()
    for arg in sys.argv[1:]:
        name = arg.partition('=')[0]
        if name.startswith('--') and name != '--ocr':
            if name in seen:
                parser.error('Repeated option: '+name)
            seen.add(name)
    if not search:
        if 'inspect' in supplied and 'cpu_mode' in supplied:
            parser.error('--cpu-mode requires worker mode')
        if 'goal_finalize' in supplied and 'inspect' not in supplied:
            parser.error('--goal-finalize requires --inspect')
        defaults.update(cpu_mode='standard', details=False, inspect=False, goal_events=False,goal_finalize=False)
    else:
        if 'detail' in supplied:
            forbidden = set(defaults) | {'model_path','ocr','limit','rebuild'}
            if not {'generation','window'} <= supplied.keys():
                parser.error('--detail requires --generation and --window')
        else:
            forbidden = {'window','occurrence'}
            if 'model_path' not in supplied:
                parser.error('--query requires --model-path')
        for key in sorted(forbidden.intersection(supplied)):
            parser.error('Incompatible option --'+key.replace('_','-'))
        defaults.update(generation=None, window=None, occurrence=0, limit=8, budget=4096,
                        rebuild=False, ocr=[], detail=None)
    return SimpleNamespace(**(defaults | supplied))


def lesson_directory(args):
    return Path(args.course).expanduser().absolute()/'lessons'/course.slug(args.lesson)


def _input_file(fd, folder, name, *, optional=False):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.access(folder/name, os.R_OK):
        raise ValueError('Require a readable ordinary input file')


def path_inputs(args, cache, *, search_root=None, detail=False):
    """Metadata only. Actual opens still enforce identity and snapshot checks."""
    directory = lesson_directory(args)
    course_root = directory.parent.parent
    cache = Path.home()/'.dosuti-evidence-v1' if cache is None else Path(cache).absolute()
    caches = [cache] if search_root is None else [cache, Path(search_root).absolute()]
    with Reads() as reads:
        guard = reads.guard
        def pin(path):
            if '..' in path.parts:
                raise ValueError('Parent traversal in lecture paths')
            return guard.pin(path)

        course_fd = pin(course_root)
        _input_file(course_fd, course_root, 'course.json')
        _input_file(pin(directory), directory, 'lesson.json')
        sources = [course_root]
        roots = {identity(os.fstat(course_fd))}
        if not detail:
            import model_readiness
            model = args.model_path.absolute()
            fd = pin(model)
            # checked_model validates completeness and hashes under the model lock.
            if parakeet_profile.enabled(args):
                worker = args.parakeet_worker.absolute()
                _input_file(pin(worker.parent),worker.parent,worker.name)
                sources.append(worker.parent)
            for name in (() if parakeet_profile.enabled(args) else (*model_readiness.FILES, 'model-ready.json',
                         '.model-installing.json', 'download.json')):
                _input_file(fd, model, name, optional=True)
            roots.add(identity(os.fstat(fd)))
            sources.append(model)
            if getattr(args, 'ocr', None):
                folder = directory/'evidence'/'ocr'
                try:
                    fd = pin(folder)
                    for keys in args.ocr.values():
                        for key in keys:
                            _input_file(fd, folder, digest(key)+'.json')
                except FileNotFoundError as exc:
                    raise Conflict('Missing OCR candidate') from exc

        # Include physical ancestors for aliases on case-insensitive volumes.
        protected = {identity(os.fstat(fd)) for fd in guard.fds}
        leaves = set()
        for path in caches:
            if not path.name or '..' in path.parts or any(
                    path.is_relative_to(other) or other.is_relative_to(path) for other in sources):
                raise ValueError('Separate cache and input directories required')
            start = len(guard.fds)
            parent = pin(path.parent)
            leaf = (identity(os.fstat(parent)), path.name.casefold())
            if leaf in leaves:
                raise ValueError('Overlapping cache paths')
            leaves.add(leaf)
            if any(identity(os.fstat(fd)) in roots for fd in guard.fds[start:]):
                raise ValueError('Cache inside protected input')
            try:
                fd = guard.open(parent, path.name)
            except FileNotFoundError:
                capacity(directory, path)
                if not os.access(path.parent, os.W_OK | os.X_OK):
                    raise PermissionError('Cannot create private cache')
            else:
                info = os.fstat(fd)
                if identity(info) in protected:
                    raise ValueError('Overlapping cache directory')
                capacity(directory, path)
                if (info.st_uid != os.getuid() or info.st_mode & 0o077
                        or not os.access(path, os.W_OK | os.X_OK)):
                    raise ValueError('Require accessible private cache')
                roots.add(identity(info))
            protected.update(identity(os.fstat(fd)) for fd in guard.fds[start:])
            sources.append(path)
    return directory, cache


def range_inputs(args, *, cache=None, search_root=None):
    if number(args.frame_every, 'frame interval') < .5:
        raise ValueError('Use at least 0.5 seconds between samples')
    if any(x is not None and (type(x) is not int or not 0 <= x <= maximum)
           for x, maximum in ((args.audio_track, sys.maxsize), (args.audio_channel, 7))):
        raise ValueError('Invalid audio track or channel')
    if not re.fullmatch('[a-z]{2,3}', args.language):
        raise ValueError('Expected a language code')
    args.prompt.encode('utf-8')
    parakeet_profile.validate(args)
    return path_inputs(args, cache, search_root=search_root)


def run(args, *, cache=None):
    directory, cache = range_inputs(args, cache=cache)
    with Fence() as fence:
        result = prepare_ranges(args, directory, cache, fence)
        # Reads has completed its independent full source rehash.
        fence.check()
        if getattr(args,'final_blocks',None) is not None:
            from goal_preparation import finalize, inspection_options
            result['semantic_plan']=finalize(directory,result,result['semantic_ranges'],
                                              args.final_blocks,fence.check,inspection_options(args))
            fence.check()
        return result


def prepare_ranges(args, directory, cache, fence):
    import model_readiness
    from compact_lesson import require_media_open
    with Reads() as guard:
        fd = guard.guard.pin(directory)
        with file_lock(directory/'.lecture-ranges.lock', directory_fd=fd, timeout=5):
            require_media_open(directory)
            data, _ = registry(directory)
            video = data['video']
            if course.source_kind(video['source']) != 'local':
                raise ValueError('Register a pinned local lecture first')
            source = Path(video.get('path') or video['source'])
            checksum = digest(video['sha256'])
            with fence.collecting():
                guard.read(source, expected=checksum, retain=False)
            name = str(source.expanduser().absolute())
            pinned = fence.names[name]
            fence.video = (name, pinned, checksum)
            os.lseek(pinned, 0, os.SEEK_SET)
            media = probe_media(Path('/dev/fd')/str(pinned))
            fence.check()
            if not media.get('video'):
                raise ValueError('A video stream is required')
            duration = timeline_end(media)
            tracks = [t for t in media.get('audio', ())
                      if args.audio_track is None or t['index'] == args.audio_track]
            if args.audio_track is not None and not tracks:
                raise ValueError('Unknown audio track')
            if args.audio_channel is not None and not any(
                    args.audio_channel < t['channels'] for t in tracks):
                raise ValueError('Unknown audio channel')
            from preparation_thermal import ACTIVE, check
            experimental = parakeet_profile.enabled(args)
            thermal = ACTIVE.set(not args.inspect)
            try:
                if ACTIVE.get():
                    check()
                with (parakeet_profile.session(args) if experimental else nullcontext()) as engine:
                    model = (parakeet_profile.fingerprint(engine.identity) if engine else
                             model_readiness.checked_model(args.model_path)['fingerprint'])
                    return coordinate(args, directory, cache, guard, video, duration, model, fence, engine=engine)
            finally:
                ACTIVE.reset(thermal)


def coordinate(args, directory, cache, guard, video, duration, model, fence, *, engine=None):
    parakeet_profile.require_profile(registry(directory)[0], engine.identity if engine else None)
    checksum = video['sha256']
    policy = Guard((model, checksum))
    results = []
    details = []
    calls = hits = reused = 0
    progress = getattr(args,'goal_progress',None)
    semantic = (progress is not None or getattr(args,'final_blocks',None) is not None
                or getattr(args,'goal_validation',False))
    if semantic and engine is None:
        raise ValueError('Semantic preparation requires the explicit Parakeet profile')
    batch_keys, visual_gaps, ocr_failures = {}, [], []


    def current():
        guard.guard.check()
        data, signature = registry(directory)
        parakeet_profile.require_profile(data, engine.identity if engine else None)
        if any(data['video'].get(k) != video.get(k) for k in ('source','path','sha256')):
            raise ValueError('Lecture changed during preparation')
        return data, signature

    def visit(span):
        nonlocal calls
        settings = dict(source_sha256=checksum, start=float(span.start),
                        duration=float(span.stop-span.start), frame_every=float(args.frame_every),
                        model=model, language=args.language, prompt=args.prompt,
                        pipeline_version=PIPELINE_VERSION, asr=engine.identity if engine else speech_adapter.policy(),
                        audio_track=args.audio_track,
                        audio_channel=args.audio_channel)
        state, fragment = job(current()[0], settings)
        if state != 'split' and not fragment and not args.inspect:
            from preparation_control import check_cancel
            check_cancel()
            capacity(directory, cache)
            job_usage(directory)
            work = SimpleNamespace(**(vars(args) | dict(start=settings['start'], duration=settings['duration'],
                import_prepared=None, rebuild=False, model='small', range_guard=policy, experimental_asr=engine)))
            calls += 1
            try:
                course.prepare(work)
            except SplitRequired:
                pass
            state, fragment = job(current()[0], settings)
            if state != 'split' and not fragment:
                raise ValueError('Range not activated after worker')
        if state == 'split':
            for child in span.split():
                visit(child)
        else:
            row=(span,settings,state,fragment)
            if progress is not None and not args.inspect and fragment:
                from lecture_ocr import collect
                keys,gaps,failures=collect(args,directory,[row])
                batch_keys[len(results)]=keys.get(0,())
                visual_gaps.extend(gaps)
                ocr_failures.extend(failures)
                if not gaps and not failures:
                    from goal_preparation import range_evidence
                    # Scoped pinning excludes future legitimate registry revisions.
                    with Fence() as local, local.collecting():
                        with Reads() as reads:
                            raw,_=reads.json(directory/'lesson.json')
                            data=paths(raw,directory.parent.parent)
                            if job(data,settings)!=('registered',fragment):
                                raise ValueError('Provisional packet is no longer active')
                            descriptor,_=range_evidence(directory,data,fragment,[span.a,span.b],reads)
                        local.check()
                    progress(descriptor)
            results.append(row)

    for span in plan(duration):
        visit(span)

    if engine:
        engine.close()
        if progress is None or args.inspect:
            from lecture_ocr import collect
            batch_keys, visual_gaps, ocr_failures = collect(args,directory,results)

    admit = getattr(args, 'admit_windows', None)
    all_available = all(row[3] for row in results) and not visual_gaps and not ocr_failures
    if admit and not all_available:
        admit(len(results), False)

    # Measure companion evidence and pin reviews in the same fence as every
    # view and the global publication. Review creation is also a dependency.
    with fence.collecting():
        data, revision = current()
        views = None
        if engine:
            from lecture_ocr import evidence_groups
            from preparation_control import check_cancel
            views = []
            for n, (span, _, _, _) in enumerate(results):
                keys = batch_keys.get(n, ())
                if not keys:
                    views.append([[]])
                    continue
                check_cancel()
                start,end = span.window
                with open_catalog(directory.parent.parent,directory.name,start=start,end=end,cache=cache) as base:
                    views.append(evidence_groups(directory,keys,base.stats()['sources']))
        if admit:
            if views is not None:
                args.ocr = {n: keys for n, keys in enumerate(k for groups in views for k in groups)}
            count = sum(map(len,views)) if views is not None else len(results)
            admit(count, all_available)

        complete = []
        missing = []
        semantic_ranges = []
        shared = None
        if semantic and all_available:
            from goal_preparation import range_evidence, shared_sources
            with Reads() as inputs:
                shared=shared_sources(data,inputs,directory,materialize=True)
        snapshot = hashlib.sha256(encoded([revision, duration, model]))
        for window_index, (span, settings, state, fragment) in enumerate(results):
            if job(data, settings) != (state, fragment):
                raise ValueError('Concurrent range selection changed')
            if not fragment:
                missing.append(dict(start=span.a, end=span.b, stage=state))
                continue
            capacity(directory, cache)
            from preparation_control import check_cancel
            check_cancel()
            verified_gaps = verify(directory, fragment, settings, span)
            if not engine:
                visual_gaps.extend(verified_gaps or [])
            if semantic and all_available:
                with Reads() as inputs:
                    descriptor,_=range_evidence(directory,data,fragment,[span.a,span.b],inputs,shared=shared)
                semantic_ranges.append(descriptor)
            start, end = span.window
            observer = getattr(args, 'evidence_observer', None)
            groups = views[window_index] if views is not None else [
                observer.keys(len(complete)) if observer else ()]
            for group_index, keys in enumerate(groups):
                check_cancel()
                options = {'ocr_keys': keys} if keys else {}
                with open_catalog(directory.parent.parent, directory.name, start=start, end=end,
                                  cache=cache, **options) as catalog:
                    token = catalog.seal()
                    key = (Path(fragment['folder'])/'tutor_packet.json').relative_to(directory.parent.parent).as_posix()
                    packet_id = sha(encoded([catalog.scope, key, fragment['packet_sha256']]))
                    catalog.source_info(token, packet_id)
                    if getattr(args, 'details', False):
                        detail = dict(core=[span.a,span.b], decoded=[span.start,span.stop],
                                      window=[start,end], packet_id=packet_id, token=token)
                        if views is not None:
                            detail.update(ocr_candidates=len(keys), ocr_only=group_index>0)
                        details.append(detail)
                    catalog.source_info(token, sha(encoded([catalog.scope, 'lesson.json', revision])))
                    if observer:
                        if group_index:
                            observer.add(catalog, span, packet_id, ocr_only=True)
                        else:
                            observer.add(catalog, span, packet_id)
                    snapshot.update(encoded([span.a, span.b, token]))
                    hits += catalog.mode == 'hit'
                    reused += catalog.reused
            complete.append((span.a, span.b))
        resources = capacity(directory, cache)
        resources['job_bytes'] = job_usage(directory)
        covered, gaps = coverage(complete, 0, duration)
        review = describe(directory)
        ready = review.get('teaching_ready') and review.get('review_scope') == [0, duration]
        if current()[1] != revision:
            raise ValueError('Registry changed during evidence publication')
        done = covered['complete'] and not (missing or visual_gaps or ocr_failures)
        return dict(duration=duration, ranges=len(results), confirmed=len(complete),
                    technical_complete=done, teaching_ready=bool(done and ready),
                    review_required=not (done and ready), missing=missing, gaps=gaps,
                    snapshot=snapshot.hexdigest() if done else None, workers=calls,
                    hits=hits, reused_packets=reused, **resources,
                    **(dict(visual_gaps=visual_gaps, ocr_failures=ocr_failures) if engine or visual_gaps else {}),
                    **(dict(catalog_windows=sum(map(len,views))) if views is not None else {}),
                    **({'details': details} if getattr(args, 'details', False) else {}),
                    **({'semantic_ranges':semantic_ranges} if semantic else {}))


def main():
    args = parse_inputs(__doc__)
    try:
        if args.goal_events:
            output=sys.stdout
            def emit(descriptor):
                print(encoded(dict(event='range_candidate',**descriptor)).decode(),file=output,flush=True)
            args.goal_progress=emit
        if args.goal_finalize:
            from goal_preparation import read_input
            args.final_blocks=read_input()
            if not isinstance(args.final_blocks,list):
                raise ValueError('Expected JSON array of learning blocks')
        with redirect_stdout(sys.stderr):
            result = run(args)
        print(encoded(result).decode())
        return 0 if result['technical_complete'] else 2
    except ThermalPause as exc:
        print(json.dumps(dict(technical_complete=False, teaching_ready=False, status='thermal_pause',
                              error=str(exc))), file=sys.stderr)
        return 2
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(technical_complete=False, teaching_ready=False, error=str(exc))), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
