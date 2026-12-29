"""Explicit offline Parakeet runtime. One owned Core ML process per lecture."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import platform
import select
import selectors
import subprocess
import time

from evidence_intake import Reads
from lecture_snapshot import Fence
from preparation_control import check_cancel, stop
from source_integrity import digest, file_hash

PROFILE = 'parakeet'
MANIFEST = Path(__file__).parent / 'native/parakeet-model.json'
MAX_REPLY = 8 * 1024 * 1024


def enabled(args):
    return getattr(args, 'asr_profile', 'faster-whisper') == PROFILE


def validate(args):
    if getattr(args, 'asr_profile', 'faster-whisper') not in ('faster-whisper', PROFILE):
        raise ValueError('Unknown ASR profile')
    worker = getattr(args, 'parakeet_worker', None)
    checksum = getattr(args, 'parakeet_worker_sha256', None)
    if not enabled(args):
        if worker is not None or checksum is not None:
            raise ValueError('Parakeet worker options require --asr-profile parakeet')
        return
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise ValueError('Parakeet CPU+ANE requires macOS Apple Silicon')
    if worker is None or checksum is None or args.prompt or args.language != 'ru':
        raise ValueError('Parakeet requires a pinned local worker and automatic language detection; omit language and prompt overrides')
    digest(checksum, 'Local Parakeet worker SHA256')


def model_files():
    return json.loads(MANIFEST.read_text())


def fingerprint(identity):
    from screen_ocr import signature
    return signature(identity)


def run_settings(settings):
    identity = settings.get('asr', {})
    if identity.get('backend') == 'parakeet_tdt_v3':
        return dict(model=settings['model'], asr=identity)
    import speech_adapter
    return speech_adapter.settings(settings['model'], settings['language'], settings['prompt'])


def require_profile(data, experimental):
    jobs = data.get('processing_jobs', {})
    for fragment in data.get('prepared_fragments', ()):
        asr = jobs.get(fragment.get('job_base'), {}).get('settings', {}).get('asr', {})
        if experimental is not None and asr != experimental or (
                experimental is None and asr.get('backend') == 'parakeet_tdt_v3'):
            raise ValueError('Active fragments use another ASR profile; select the matching fragments or use an isolated lesson')


class AssetFence(Fence):
    # mmap/exec can update atime and trigger NOTE_ATTRIB on trusted model inputs.
    # A permission, ownership, identity or ctime change still fails closed.
    def __init__(self):
        super().__init__()
        self.files = {}

    @staticmethod
    def signature(fd):
        st = os.fstat(fd)
        return (st.st_dev, st.st_ino, st.st_nlink, st.st_size, st.st_mode,
                st.st_uid, st.st_gid, st.st_flags, st.st_mtime_ns, st.st_ctime_ns)

    def watch(self,fd, *, directory=False, missing=False):
        pin = super().watch(fd,directory=directory,missing=missing)
        if not directory:
            self.files.setdefault(pin,self.signature(pin))
        return pin

    def check(self):
        for event in self.queue.control(None,max(1,len(self.pins)),0):
            if (event.fflags != select.KQ_NOTE_ATTRIB or event.ident not in self.files
                    or self.signature(event.ident) != self.files[event.ident]):
                raise ValueError('Parakeet assets changed during verification')


@contextmanager
def session(args):
    validate(args)
    with AssetFence() as fence, Reads() as reads:
        worker = args.parakeet_worker.absolute()
        models = args.model_path.absolute()
        with fence.collecting():
            reads.read(worker, expected=args.parakeet_worker_sha256, retain=False)
            if not os.access(worker, os.X_OK):
                raise ValueError('Parakeet worker is not executable')
            expected = model_files()
            actual = {p.relative_to(models).as_posix() for p in models.rglob('*')
                      if p.is_file() or p.is_symlink()}
            if actual - {'README.md'} != expected.keys():
                raise ValueError('Unexpected Parakeet model files')
            for name, checksum in expected.items():
                reads.read(models/name, expected=checksum, retain=False)
        identity = dict(
            backend='parakeet_tdt_v3', revision='7dd20fe6b1797d35f5e3307e8b1732d9a178edfe',
            fluid_audio='c95fd7a2b744a70d6c58631093d5b6f8eabc81cd', precision='int8V2',
            compute_units='cpuAndNeuralEngine', language='auto', adapter=1,
            manifest=file_hash(MANIFEST), executable=args.parakeet_worker_sha256,
            macos=platform.mac_ver()[0])
        engine = Worker(worker, models, identity, fence)
        try:
            yield engine
            fence.check()
        finally:
            engine.close()


class Worker:
    def __init__(self, path, models, identity, fence):
        self.command = [str(path), str(models)]
        self.models = models
        self.identity = identity
        self.fence = fence
        self.child = None
        self.sequence = 0

    def close(self):
        if self.child is not None:
            child, self.child = self.child, None
            try:
                stop(child)
            finally:
                child.stdin.close()
                child.stdout.close()

    def recognize(self, audio, start, duration, *, silent=False):
        self.fence.check()
        check_cancel()
        if silent:
            return transcript(dict(text='', tokenTimings=[]), start, duration, silent=True)
        if self.child is None:
            self.child = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          start_new_session=True, bufsize=0)
        self.sequence += 1
        self.child.stdin.write((json.dumps(dict(id=self.sequence, path=str(audio)))+'\n').encode())
        limit = time.monotonic() + 180
        raw = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(self.child.stdout, selectors.EVENT_READ)
            while b'\n' not in raw:
                check_cancel()
                self.fence.check()
                if time.monotonic() >= limit:
                    raise RuntimeError('Local Parakeet request timed out')
                if not selector.select(.2):
                    continue
                chunk = os.read(self.child.stdout.fileno(), 65536)
                if not chunk or len(raw) + len(chunk) > MAX_REPLY:
                    raise RuntimeError('Local Parakeet reply missing or too large')
                raw.extend(chunk)
        check_cancel()
        reply = json.loads(raw)
        if reply.get('id') != self.sequence:
            raise ValueError('Unexpected Parakeet response')
        self.fence.check()
        return transcript(reply['result'], start, duration)


def transcript(result, origin, duration, *, silent=False):
    """Preserve words and time coordinates, keep uncovered intervals for review."""
    rows, pending, excluded = [], [], []
    def flush():
        if pending:
            text = ''.join(v[2] for v in pending).replace('▁', ' ').strip()
            if text:
                rows.append(dict(start=origin+pending[0][0], end=origin+max(v[1] for v in pending),
                                 text=text, asr_warnings=['asr_unverified'], asr_engine='parakeet_tdt_v3'))
            pending.clear()

    for item in result['tokenTimings']:
        token = item['token']
        if not token or token in ('<blank>', '<pad>'):
            continue
        a, b = item['startTime'], item['endTime']
        if (not all(type(t) in (float, int) and math.isfinite(t) for t in (a, b))
                or not 0 <= a <= b <= duration+.08):
            raise ValueError('Invalid Parakeet token coordinates')
        if a >= duration:
            excluded.append(dict(start=origin+a, end=origin+b, text=token, reason='outside_pcm'))
            continue
        if pending and a < pending[-1][0]:
            raise ValueError('Parakeet token times moved backwards')
        if pending and (a-pending[-1][1] > .6 or
                        (token.startswith((' ', '▁')) and a-pending[0][0] > 7)):
            flush()
        pending.append((a, min(b, duration), token))
    flush()
    intervals = []
    end = origin
    for row in rows:
        if row['start'] - end >= 2:
            intervals.append(dict(start=end,end=row['start'],reason='coverage_unverified'))
        end = max(end, row['end'])
    if not silent and origin+duration-end >= 2:
        intervals.append(dict(start=end,end=origin+duration,reason='coverage_unverified'))
    return rows, dict(meaning_verified=False, review_intervals=intervals,
                      excluded_hypotheses=excluded, text_hypothesis=result['text'])
