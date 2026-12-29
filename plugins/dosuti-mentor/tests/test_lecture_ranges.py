"""Isolated range scheduling, real registry, publication and Evidence Store."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import course
import lecture_ranges as ranges
import tutor_packet
from source_integrity import evidence_hashes


class Planning(unittest.TestCase):
    def test_long_fractional_and_short(self):
        for d in (0.25, 300, 300.001, 1800, 3600, 10800, 21600.125):
            rows = list(ranges.plan(d))
            self.assertEqual((rows[0].a, rows[-1].b), (0, d))
            for r in rows:
                self.assertLessEqual(r.stop-r.start, 302.000001)
                self.assertTrue(0 <= r.start <= r.a < r.b <= r.stop <= d)
            for x, y in zip(rows, rows[1:]):
                self.assertEqual(x.b, y.a)
                self.assertFalse(x.owns(y.a))
                self.assertTrue(y.owns(y.a))
                self.assertGreater(x.stop, y.start)
                self.assertLessEqual(x.window[1], y.start)
                self.assertGreater(y.window[0], x.stop)

    def test_invalid_duration(self):
        for d in (0, -1, True, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                list(ranges.plan(d))


class Fixture(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.video = self.root/'synthetic.mp4'
        self.video.write_bytes(b'isolated source')
        self.args = NS(course=self.root/'course', lesson='one', title='Ranges',
                       video=str(self.video), order=1, model_path=self.root/'model',
                       language='ru', frame_every=10, audio_track=None, audio_channel=None,
                       prompt='', cpu_mode='standard', inspect=False)
        self.args.model_path.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            course.init(self.args)
            course.add_lesson(self.args)
        self.lesson = course.lesson_path(self.args)
        self.registry = self.lesson/'lesson.json'
        self.cache = self.root/'cache'
        self.duration = 601.25
        self.calls = []
        self.model = 'b'*64
        self.count = 2

    def simulate(self, cmd, **kw):
        def arg(flag):
            return cmd[cmd.index(flag)+1]
        left, duration = float(arg('--start')), float(arg('--duration'))
        self.calls.append((left,duration))
        out = Path(arg('--output'))
        (out/'frames').mkdir(parents=True, exist_ok=True)
        frames = []
        for i in range(self.count):
            name = f'frames/{i}.jpg'
            (out/name).write_bytes(self.payload+i.to_bytes(2,'big') if hasattr(self,'payload') else b'fixture')
            frames.append(dict(file=name, approx_seconds=left+i*duration/self.count))
        course.save(out/'transcript.json',[dict(start=left, end=left+duration, text='test')])
        (out/'audio.wav').write_bytes(b'simulated')
        m = dict(source=self.video.name, source_sha256=course.file_hash(self.video),
                 pipeline_version=7, start=left, requested_duration=duration,
                 actual_duration=duration, frames=frames, recognition=dict(segments=1),
                 extraction=dict(frame_every=10), audio_sha256=course.file_hash(out/'audio.wav'),
                 run_settings=ranges.speech_adapter.settings(self.model, 'ru', ''))
        m['evidence_sha256']=evidence_hashes(out,m,transcript=True)
        course.save(out/'manifest.json',m)
        tutor_packet.build_packet(out)
        course.save(out/'checkpoint.json',dict(status='complete',stages={
            'packet':dict(sha256=course.file_hash(out/'tutor_packet.json'))}))

    def execute(self):
        with patch('lecture_ranges.probe_media',return_value={'video':{'end':self.duration}}), \
             patch('model_readiness.checked_model',return_value={'fingerprint':self.model}), \
             patch.object(course,'preparation_run',side_effect=self.simulate), \
             contextlib.redirect_stdout(io.StringIO()):
            return ranges.run(self.args, cache=self.cache)

    def test_asr_policy_bound_to_range(self):
        self.assertTrue(self.execute()['technical_complete'])
        self.args.inspect = True
        with patch.object(ranges.speech_adapter, 'SWITCH', .91):
            self.assertFalse(self.execute()['technical_complete'])
        self.assertTrue(self.execute()['technical_complete'])
        self.assertEqual(len(self.calls), 3)

    def test_prior_dependencies_mutated_during_next_window(self):
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        original = ranges.open_catalog
        for name in ('visual_notes.json','frames/0.jpg','tutor_packet.json','audio.wav',
                     'manifest.json','transcript.json','publication.json'):
            target = folder/name
            raw = target.read_bytes()
            calls = []
            def mutate(*a, **kw):
                calls.append(kw['start'])
                if len(calls) == 2:
                    target.write_bytes(b'!' + raw[1:])
                return original(*a, **kw)
            with self.subTest(name=name), patch.object(ranges,'open_catalog',mutate):
                try:
                    with self.assertRaisesRegex(ValueError, 'snapshot'):
                        self.execute()
                    self.assertGreaterEqual(len(calls), 2)
                finally:
                    target.write_bytes(raw)
        self.assertEqual(self.execute()['workers'], 0)

    def test_change_during_final_review_and_restore(self):
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        target = folder/'visual_notes.json'
        raw = target.read_bytes()
        def restore(*a):
            target.write_bytes(b'{}')
            target.write_bytes(raw)
            return {}
        with patch.object(ranges,'describe',restore), self.assertRaisesRegex(ValueError, 'snapshot'):
            self.execute()

    def test_video_replaced_after_catalog_publication(self):
        original = ranges.open_catalog
        def replace(*a, **kw):
            catalog = original(*a, **kw)
            temp = self.video.with_suffix('.copy')
            temp.write_bytes(self.video.read_bytes())
            temp.replace(self.video)
            return catalog
        with patch.object(ranges,'open_catalog',replace), self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(self.execute()['workers'], 0)

    def test_change_during_final_video_rehash(self):
        from lecture_snapshot import active
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        target = folder/'frames/0.jpg'
        read = ranges.Reads.read
        changed = []
        def intervene(reader, path, *a, **kw):
            if Path(path) == self.video and kw.get('again') and active.get() is None:
                changed.append(True)
                target.write_bytes(b'changed')
            return read(reader, path, *a, **kw)
        with patch.object(ranges.Reads, 'read', intervene), self.assertRaisesRegex(ValueError,'snapshot'):
            self.execute()
        self.assertEqual(changed,[True])

    def test_two_full_video_reads_and_no_cross_operation_cache(self):
        read = ranges.Reads.read
        for expected in (3, 0):
            sizes = []
            def count(reader, path, *a, **kw):
                before = reader.read_bytes
                value = read(reader, path, *a, **kw)
                if Path(path) == self.video and reader.read_bytes != before:
                    sizes.append(reader.read_bytes-before)
                return value
            with patch.object(ranges.Reads, 'read', count):
                self.assertEqual(self.execute()['workers'], expected)
            self.assertEqual(sizes, [self.video.stat().st_size]*2)
        self.video.write_bytes(b'x'*self.video.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.execute()

    def test_no_success_when_watch_unavailable(self):
        import errno
        from lecture_snapshot import active
        with patch.object(ranges.Fence,'watch',side_effect=OSError(errno.EMFILE,'limit')), self.assertRaises(OSError):
            self.execute()
        self.assertIsNone(active.get())
        self.assertFalse(self.calls)
        self.assertTrue(self.execute()['technical_complete'])

    def test_directory_replaced_and_restored_before_barrier(self):
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        def move(*a):
            temp = folder.with_name('moved')
            folder.rename(temp)
            temp.rename(folder)
            return {}
        with patch.object(ranges,'describe',move), self.assertRaisesRegex(ValueError, 'snapshot'):
            self.execute()

    def test_snapshot_directory_access_revoked_before_barrier(self):
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        target = folder/'frames'
        mode = target.stat().st_mode & 0o777
        def revoke(*args):
            target.chmod(0)
            return {}
        try:
            with patch.object(ranges, 'describe', revoke), self.assertRaisesRegex(ValueError, 'snapshot'):
                self.execute()
        finally:
            target.chmod(mode)
        self.assertEqual(self.execute()['workers'], 0)

    def test_snapshot_attributes_on_file_directory_and_ancestors(self):
        import subprocess
        self.execute()
        folder = Path(course.read(self.registry)['prepared_fragments'][0]['folder'])
        for target in (folder/'frames/0.jpg', folder/'frames', folder, folder.parent, self.root):
            for operation in ('mode', 'xattr'):
                with self.subTest(path=target, operation=operation):
                    mode = target.stat().st_mode & 0o777
                    def change(*args):
                        if operation == 'mode':
                            target.chmod(mode ^ 0o040)
                            target.chmod(mode)
                        else:
                            key = 'com.dosuti.fixture'
                            subprocess.run(['/usr/bin/xattr', '-w', key, 'test', target], check=True)
                            subprocess.run(['/usr/bin/xattr', '-d', key, target], check=True)
                        return {}
                    with patch.object(ranges, 'describe', change), self.assertRaisesRegex(ValueError, 'snapshot'):
                        self.execute()

    def test_resume_and_coverage(self):
        result = self.execute()
        self.assertTrue(result['technical_complete'])
        self.assertFalse(result['teaching_ready'])
        self.assertEqual(len(self.calls),3)
        before = self.registry.read_bytes()
        again = self.execute()
        self.assertEqual(len(self.calls),3)
        self.assertEqual(again['hits'],3)
        self.assertEqual(before,self.registry.read_bytes())
        self.assertEqual(again['snapshot'],result['snapshot'])

    def test_interrupted_worker_and_missing_middle(self):
        real = self.simulate
        def fail(cmd, **kw):
            if len(self.calls)==1:
                raise KeyboardInterrupt
            real(cmd, **kw)
        with patch.object(self,'simulate',side_effect=fail), self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.args.inspect = True
        status = self.execute()
        self.assertEqual(status['confirmed'],1)
        self.assertFalse(status['technical_complete'])
        self.assertEqual([x['stage'] for x in status['missing']],['interrupted','missing'])
        self.assertEqual(status['gaps'],[dict(start=self.duration/3, end=self.duration)])
        self.args.inspect = False
        done = self.execute()
        self.assertEqual(done['workers'],2)
        self.assertEqual(len(self.calls),3)
        self.assertTrue(done['technical_complete'])

    def test_interrupted_evidence_commit_no_worker_replay(self):
        original=ranges.open_catalog
        entered=[]
        def stop(*a,**kw):
            entered.append(kw['start'])
            if len(entered)==2:
                raise KeyboardInterrupt
            return original(*a,**kw)
        with patch.object(ranges,'open_catalog',side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.assertEqual(len(entered),2)
        result=self.execute()
        self.assertEqual((result['workers'],result['hits'],result['confirmed']),(0,1,3))

    def test_adaptive_split_sticks_and_preserves_parent(self):
        self.duration=250
        real=self.simulate
        def dense(cmd,**kw):
            self.count=4 if float(cmd[cmd.index('--duration')+1])>200 else 2
            real(cmd,**kw)
        with patch.object(ranges,'FRAME_BYTES',15),patch.object(self,'simulate',side_effect=dense):
            result=self.execute()
        self.assertEqual((result['workers'],result['ranges']),(3,2))
        self.assertEqual(self.execute()['workers'],0)
        self.assertEqual(len(list((self.lesson/'.jobs').glob('*/checkpoint.json'))),3)
        self.assertEqual(len(course.read(self.registry)['prepared_fragments']),2)

    def test_wal_or_low_space_prevent_launch(self):
        self.cache.mkdir()
        with (self.cache/'busy.sqlite3-wal').open('wb') as wal:
            wal.truncate(257*ranges.MIB)
        with self.assertRaisesRegex(OSError,'WAL'):
            self.execute()
        with patch.object(ranges.shutil,'disk_usage',return_value=NS(free=0)):
            with self.assertRaisesRegex(OSError,'free'):
                self.execute()
        self.assertFalse(self.calls)

    def test_source_and_packet_damage_no_implicit_rebuild(self):
        self.execute()
        self.video.write_bytes(b'changed source')
        with self.assertRaises(ValueError):
            self.execute()
        self.video.write_bytes(b'isolated source')
        folder=Path(course.read(self.registry)['prepared_fragments'][1]['folder'])
        (folder/'tutor_packet.json').write_bytes(b'{}')
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(len(self.calls),3)

    def test_revision_changed_while_indexing(self):
        self.execute()
        original=ranges.open_catalog
        def change(*a,**kw):
            c=original(*a,**kw)
            course.update_lesson(self.lesson,lambda d:d.update(title='new'))
            return c
        with patch.object(ranges,'open_catalog',side_effect=change),self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(len(self.calls),3)

    def test_technical_is_not_review_and_partial_scope_is_not_full(self):
        with patch.object(ranges,'describe',return_value=dict(teaching_ready=True,review_scope=[0,5])):
            self.assertFalse(self.execute()['teaching_ready'])
        with patch.object(ranges,'describe',return_value=dict(teaching_ready=True,review_scope=[0,self.duration])):
            self.assertTrue(self.execute()['teaching_ready'])

    def test_missing_stage_or_wrong_coverage_fails(self):
        self.execute()
        item=course.read(self.registry)['prepared_fragments'][0]
        path=Path(item['folder'])/'manifest.json'
        original=course.read(path)
        for field,value in [('actual_duration',1),('recognition',None),('frames',[])]:
            with self.subTest(field=field):
                course.save(path,original|{field:value})
                with self.assertRaises(ValueError):
                    self.execute()
        self.assertEqual(len(self.calls),3)

    def test_details_reopen_complete_packet_including_overlap(self):
        self.args.details=True
        result=self.execute()
        for row in result['details']:
            start,end=row['window']
            with ranges.open_catalog(self.args.course,'one',start=start,end=end,cache=self.cache) as c:
                packet=c.restore_source(row['token'],row['packet_id'])
                self.assertEqual(len(packet['frames']),self.count)
                self.assertEqual(packet['frames'][0]['approx_seconds'],row['decoded'][0])
                self.assertEqual(packet['speech'][0]['end'],row['decoded'][1])
                self.assertEqual(c.stats()['image_objects'],1)
        self.assertLess(result['details'][1]['decoded'][0],result['details'][1]['core'][0])

    def test_job_cache_admission_and_lock(self):
        jobs=self.lesson/'.jobs'
        jobs.mkdir()
        with (jobs/'preserve').open('wb') as stream:
            stream.truncate(16*1024*ranges.MIB+1)
        with self.assertRaisesRegex(OSError,'Worker cache'):
            self.execute()
        self.assertFalse(self.calls)
        self.assertTrue((jobs/'preserve').exists())

    def test_active_registration_survives_lost_delivery(self):
        self.execute()
        def lost(data):
            next(iter(data['processing_jobs'].values()))['status']='interrupted'
        course.update_lesson(self.lesson,lost)
        self.assertEqual(self.execute()['workers'],0)

    def test_inactive_selection_is_not_silently_overwritten(self):
        self.execute()
        course.update_lesson(self.lesson,lambda data:data['prepared_fragments'].pop(1))
        with self.assertRaisesRegex(ValueError,'inactive'):
            self.execute()
        self.assertEqual(len(self.calls),3)

    def test_exact_stream_limit_splits_but_other_failures_do_not(self):
        import subprocess
        real=self.simulate
        def fail(cmd,**kw):
            if float(cmd[cmd.index('--duration')+1])>200:
                out=Path(cmd[cmd.index('--output')+1])
                course.save(out/'checkpoint.json',dict(source_sha256=course.file_hash(self.video),
                    last_error='ValueError: Frame stream exceeds 256 MiB'))
                raise subprocess.CalledProcessError(1,cmd)
            return real(cmd,**kw)
        self.duration=250
        with patch.object(self,'simulate',side_effect=fail):
            self.assertEqual(self.execute()['confirmed'],2)
        self.assertEqual(self.execute()['workers'],0)
        self.args.language='fr'
        with patch.object(self,'simulate',side_effect=subprocess.CalledProcessError(1,['worker'])):
            with self.assertRaises(subprocess.CalledProcessError):
                self.execute()

    def test_terminal_limit_never_claims_partial_success(self):
        self.duration=5
        with patch.object(ranges,'FRAME_BYTES',1),self.assertRaisesRegex(ValueError,'minimum'):
            self.execute()
        self.assertFalse(course.read(self.registry)['prepared_fragments'])
        with self.assertRaisesRegex(ValueError,'minimum'):
            self.execute()
        self.assertEqual(len(self.calls),1)


class NativeMedia(unittest.TestCase):
    def test_real_decode_two_overlapping_windows_no_model(self):
        import imageio_ffmpeg
        import subprocess
        import sys
        import wave
        from media_input import probe_media,timeline_end
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            src=root/'short.mp4'
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error',
                '-f','lavfi','-i','testsrc2=size=160x90:rate=5:duration=6',
                '-f','lavfi','-i','sine=frequency=440:duration=6','-c:v','libx264',
                '-c:a','aac','-shortest',str(src)],check=True,timeout=30)
            duration=timeline_end(probe_media(src))
            with patch.object(ranges,'MAX_SPAN',4):
                spans=list(ranges.plan(duration))
            self.assertEqual(len(spans),2)
            for i,span in enumerate(spans):
                out=root/str(i)
                subprocess.run([sys.executable,'-B',str(Path(course.__file__).with_name('lecture.py')),
                    str(src),'--output',str(out),'--prepare-only','--start',str(span.start),
                    '--duration',str(span.stop-span.start),'--frame-every','1'],
                    check=True,timeout=60,capture_output=True)
                m=course.read(out/'manifest.json')
                self.assertEqual(m['start'],span.start)
                self.assertTrue(m['frames'])
                self.assertTrue(all(span.start<=r['approx_seconds']<span.stop for r in m['frames']))
                with wave.open(str(out/'audio.wav')) as wav:
                    self.assertLessEqual(abs(wav.getnframes()-16000*(span.stop-span.start)),1)
                self.assertNotIn('recognition',m)
