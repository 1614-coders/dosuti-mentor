"""Capacity and thermal interruption regressions for experimental lecture preparation."""
from contextlib import closing, ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import course
from evidence_store import open_catalog
from lecture_ocr import evidence_groups, recognize
from evidence_intake import Reads
from types import SimpleNamespace
from lecture_ranges import Span, coordinate
import lecture_search
from lecture_snapshot import Fence
import native_cache
import preparation_control
from media_input import extract_audio
from parakeet_profile import Worker
from screen_evidence import extract_frames
from preparation_thermal import ACTIVE, ThermalPause
from screen_ocr import SCHEMA, signature
import test_context


class OCRCapacity(unittest.TestCase):
    def setUp(self):
        fixture = test_context.ContextRegression()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        folder = fixture.add('packed', 0, 60., [(0.,1.,'Java speech')],
                             [(float(n), b'frame') for n in range(48)])
        registry = fixture.lesson/'lesson.json'
        data = course.read(registry)
        snap = fixture.lesson/'code'
        snap.mkdir()
        data['code']['history'] = []
        for n in range(32):
            inventory = {f'File{n}.java':dict(sha256='0'*64,size=0)}
            data['code']['history'].append(dict(status='provided',snapshot=str(snap),
                content_sha256=sha256(json.dumps(inventory,sort_keys=True).encode()).hexdigest(),
                inventory=inventory))
        course.save(registry,data)
        self.ocr = fixture.lesson/'evidence'/'ocr'
        self.ocr.mkdir(parents=True)
        self.keys = []
        self.versions = {}
        packet = course.read(folder/'tutor_packet.json')
        prefix = 'p'+sha256(folder.relative_to(fixture.lesson).as_posix().encode()).hexdigest()[:16]
        for frame in packet['frames']:
            binding = dict(lesson=fixture.args.lesson, video_sha256=data['video']['sha256'],
                frame_id=prefix+':'+frame['id'], frame_seconds=frame['approx_seconds'],
                frame_sha256=sha256(b'frame').hexdigest())
            source = dict(binding=binding,region=None,engine={'fixture':True})
            key = signature(source)
            body = dict(source,schema=SCHEMA,verification='ocr_candidate_only',
                        lines=[dict(text='Java OCR',confidence=1,box=dict(x=.1,y=.1,width=.2,height=.2))])
            version = signature(body)
            course.save(self.ocr/(key+'.json'),dict(body,sha256=version))
            self.versions[key] = version
            self.keys.append(key)
        self.keys.sort()

    def review(self, key):
        event = dict(revision=1,at='2026-12-11T00:00:00Z',candidate_sha256=self.versions[key],
                     value=dict(text='Java review',notes='fixture',uncertainties=[]))
        course.save(self.ocr/(key+'.review.json'),dict(schema='ocr_review_v1',revision=1,
                    events=[dict(event,sha256=signature(event))]))

    def catalog(self, keys=()):
        f = self.fixture
        return open_catalog(f.path,f.args.lesson,start=0,end=60,ocr_keys=keys,cache=f.directory/'evidence')

    def test_audit_fixture_preserves_all_occurrences_and_uses_actual_capacity(self):
        for key in self.keys:
            self.review(key)
        f = self.fixture
        with self.catalog() as base:
            self.assertEqual(base.stats()['sources'],38)
        data = course.read(f.lesson/'lesson.json')
        fragment = data['prepared_fragments'][0]
        engine = SimpleNamespace(identity={'backend':'parakeet_tdt_v3'},close=lambda:None)
        with ExitStack() as publication, Fence() as fence, Reads() as guard:
            args = SimpleNamespace(inspect=True,details=True,frame_every=10,language='ru',prompt='',
                                   audio_track=None,audio_channel=None)
            def admit(count, complete):
                self.assertEqual((count,complete),(2,True))
                self.assertEqual([len(x) for x in args.ocr.values()],[45,3])
                self.assertEqual(sum(args.ocr.values(),[]),self.keys)
                args.evidence_observer = publication.enter_context(lecture_search.open_index(
                    f.directory/'index','scope',ocr=args.ocr))
            args.admit_windows = admit
            with patch('lecture_ranges.parakeet_profile.require_profile'), \
                 patch('lecture_ranges.job',return_value=('registered',fragment)), \
                 patch('lecture_ranges.verify',return_value=[]), \
                 patch('lecture_ocr.collect',return_value=({0:self.keys},[],[])):
                prepared = coordinate(args,f.lesson,f.directory/'evidence',guard,data['video'],60,'model',fence,engine=engine)
            self.assertTrue(prepared['technical_complete'])
            self.assertEqual(prepared['workers'],0)
            for view,keys in zip(prepared['details'],args.ocr.values()):
                with self.catalog(keys) as cat:
                    self.assertEqual(cat.stats()['sources'],38+2*len(keys))
                    self.assertEqual(view['token'],cat.seal())
            index = args.evidence_observer
            index.seal(prepared['snapshot'])
            fence.check()
            self.assertEqual(index.db.execute('SELECT count(*) FROM refs').fetchone()[0],97)
            self.assertEqual(index.db.execute('SELECT count(DISTINCT key) FROM refs').fetchone()[0],97)

    def test_boundaries_and_variable_review_cost(self):
        first, second, third = self.keys[:3]
        self.review(second)
        for base, expected in ((124,[[first,second,third]]),(125,[[first,second],[third]]),
                               (126,[[first],[second],[third]])):
            with self.subTest(base=base):
                self.assertEqual(evidence_groups(self.fixture.lesson,[third,first,second,first],base),expected)
        self.assertEqual(evidence_groups(self.fixture.lesson,[first],127),[[first]])
        self.assertEqual(evidence_groups(self.fixture.lesson,[],128),[[]])
        for base, keys in ((127,[second]),(128,[first])):
            with self.subTest(base=base),self.assertRaisesRegex(ValueError,'cannot fit'):
                evidence_groups(self.fixture.lesson,keys,base)

    def test_late_review_preserves_previous_index_generation(self):
        key = self.keys[0]
        root = self.fixture.directory/'index'
        with lecture_search.open_index(root,'scope') as index, self.catalog() as base:
            index.add(base,Span(0,60,60),'packet')
            index.seal('previous')
            old = index.token
        with self.assertRaisesRegex(ValueError,'snapshot'), Fence() as fence, fence.collecting():
            groups = evidence_groups(self.fixture.lesson,[key],38)
            with lecture_search.open_index(root,'scope',ocr={0:groups[0]}) as index, self.catalog(groups[0]) as cat:
                index.add(cat,Span(0,60,60),'packet')
                index.seal('changed')
                self.review(key)
                fence.check()
        with closing(sqlite3.connect(next(root.glob('*.sqlite3')))) as db:
            self.assertEqual(db.execute('SELECT generation FROM state').fetchone()[0],old)


class ThermalProcesses(unittest.TestCase):
    def test_ffmpeg_ocr_and_parakeet_pause_in_their_owned_groups(self):
        for level in (2,3):
            for route in ('audio','video','ocr','asr'):
                with self.subTest(level=level, route=route), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    marker = root/'running'
                    binary = root/'worker'
                    binary.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nimport time\n'
                                      f'Path({str(marker)!r}).touch()\ntime.sleep(10)\n')
                    binary.chmod(0o700)
                    children = []
                    def reap(child, **kwargs):
                        self.assertEqual(os.getpgid(child.pid),child.pid)
                        stop(child,**kwargs)
                        children.append(child.returncode)
                    stop = preparation_control.stop
                    def heat():
                        return level if marker.exists() else 0
                    token = ACTIVE.set(True)
                    try:
                        with patch('preparation_thermal.state',side_effect=heat), \
                             patch.object(preparation_control,'stop',side_effect=reap), \
                             patch('parakeet_profile.stop',side_effect=reap), self.assertRaises(ThermalPause):
                            if route=='audio':
                                extract_audio(root/'video',root,0,1,dict(audio=[dict(index=1,channels=1)]),str(binary))
                            elif route=='video':
                                extract_frames(root/'video',root,0,1,1,str(binary))
                            elif route=='ocr':
                                recognize(binary,{'fixture':b'frame'})
                            else:
                                with closing(Worker(binary,root,{},Mock())) as engine:
                                    engine.recognize(root/'audio',0,1)
                    finally:
                        ACTIVE.reset(token)
                    self.assertEqual(children,[-9])


class ThermalCompilation(unittest.TestCase):
    def test_cold_compilation_stops_and_resumes_without_partial_binary(self):
        for level in (2,3):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root/'vision.swift'
                source.write_text('fixture')
                cache = root/'cache'
                stopping = []
                started = []
                def launch(command, **kw):
                    staged = Path(command[-1])
                    started.append(staged)
                    script = ('from pathlib import Path; import sys,time; '
                              'Path(sys.argv[1]).write_bytes(b"fixture"); '
                              'time.sleep(float(sys.argv[2]))')
                    return preparation_control.run([sys.executable,'-c',script,str(staged),
                        '5' if len(started)==1 else '0'], **kw)
                def heat():
                    return level if len(started)==1 and started[0].exists() else 0
                def reap(child, **kwargs):
                    stop(child,**kwargs)
                    stopping.append(child.returncode)
                stop = preparation_control.stop
                with ExitStack() as context:
                    context.callback(ACTIVE.reset,ACTIVE.set(True))
                    with patch.object(native_cache,'toolchain',return_value=(Path('/usr/bin/false'),{'test':1})), \
                         patch.object(native_cache,'preparation_run',side_effect=launch), \
                         patch('preparation_thermal.state',side_effect=heat), \
                         patch.object(preparation_control,'stop',side_effect=reap):
                        with self.assertRaises(ThermalPause), native_cache.executable(source,cache):
                            self.fail('Paused build yielded an executable')
                        self.assertEqual(stopping,[-9])
                        self.assertFalse(list(cache.rglob('building-*')))
                        self.assertFalse(list(cache.rglob('vision')))
                        self.assertFalse(list(cache.rglob('build.json')))
                        with native_cache.executable(source,cache) as binary:
                            self.assertEqual(binary.read_bytes(),b'fixture')
                        with native_cache.executable(source,cache):
                            self.assertEqual(len(started),2)
