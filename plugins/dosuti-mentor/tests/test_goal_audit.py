import unittest
from unittest.mock import patch

import goal_preparation as gp
import learning_block


class Diagnostics(unittest.TestCase):
    def test_all_assessment_fields_are_preserved(self):
        packet={'recognition':{'assessment':{
            'review_intervals':[{'start':3,'end':6,'reason':'gap'}],
            'excluded_hypotheses':[{'start':7,'end':8,'text':'omitted'}],
            'future_detector':{'confidence':[0,.2]}}}}
        rows=gp.diagnostic_rows(packet,'a'*64)
        self.assertEqual({row['field'] for row in rows},
                         {'review_intervals','excluded_hypotheses','future_detector'})
        self.assertEqual(next(row for row in rows if row['field']=='review_intervals')['value']['start'],3)
        self.assertTrue(all(row['packet']=='a'*64 for row in rows))

    def test_unreviewed_diagnostics_fail_closed(self):
        receipt=dict(token='a'*64,core=[0,5],counts={'speech':1,'frames':1,'diagnostics':1},
                     summary='summary',claims=[dict(text='statement',basis=['speech:0'],verification='asr_unverified')],
                     uncertainties=['generic'],blocking=[])
        with self.assertRaises(ValueError):
            gp.validate_review(receipt,receipt['token'],receipt['core'],receipt['counts'])

    def test_goal_requires_plan_before_entering_any_writer(self):
        with patch.object(learning_block,'_run') as writer, self.assertRaises(ValueError):
            learning_block.begin('/project',session='test',operation_id='start',lecture=True,goal_plan='')
        writer.assert_not_called()

    def test_nonmaterial_requires_evidence_and_unresolved_blocks(self):
        token='a'*64
        counts={'speech':1,'frames':1,'diagnostics':1}
        item='diagnostics:0'
        r=dict(token=token,core=[0,5],counts=counts,summary='Summary',
               claims=[dict(text='Claim',basis=['speech:0'],verification='asr_unverified')],
               uncertainties=['Gap'],blocking=[])
        r['diagnostics']={item:dict(status='non_material',reason='Generic explanation',basis=[])}
        with self.assertRaisesRegex(ValueError,'source evidence'):
            gp.validate_review(r,token,r['core'],counts,[item])
        r['diagnostics'][item]['status']='unresolved'
        with self.assertRaisesRegex(ValueError,'must block'):
            gp.validate_review(r,token,r['core'],counts,[item])
        r['blocking']=['Material omission']
        gp.validate_review(r,token,r['core'],counts,[item])
        with self.assertRaisesRegex(ValueError,'Unresolved'):
            gp.validate_blocks({token:r},[dict(title='t',explanation='e',question='q',ranges=[token])],5)


class GoalHandoff(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from test_learning_block_lecture import LectureBlocks
        self.f=LectureBlocks()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.directory=self.f.root/'lessons/lesson-01'
        self.db=self.f.root/'learners/default/progress.sqlite3'
        self.before=self.db.read_bytes()
        self.source=self.f.project/'source.txt'
        self.source.write_bytes(b'original')
        self.inspection=dict(asr_profile='parakeet',model_path='/model',parakeet_worker='/worker')
        self.descriptor=dict(token='a'*64,core=[0,30],counts={'speech':1,'frames':0},
                             required_checks=[])
        self.result=dict(technical_complete=True,snapshot='b'*64,duration=30,semantic_ranges=[self.descriptor])
        self.receipt=dict(token=self.descriptor['token'],core=[0,30],counts=self.descriptor['counts'],
            summary='Summary',claims=[dict(text='A claim',basis=['speech:0'],verification='asr_unverified')],
            uncertainties=['Speech'],blocking=[])
        self.blocks=[dict(title='Title',explanation='Explanation',question='Question?',
                           ranges=[self.descriptor['token']])]
        with gp.journal(self.directory,create=True) as (guard,fd):
            gp.save(guard,fd,self.descriptor['token']+'.json',self.receipt)
        self.plan=gp.finalize(self.directory,self.result,[self.descriptor],self.blocks,lambda:None,
                              self.inspection)
        self.patches=[
            patch('lecture_ranges.range_inputs',return_value=(self.directory,Path('/cache'))),
            patch('lecture_ranges.prepare_ranges',side_effect=self.inspect),
        ]
        for substitution in self.patches:
            substitution.start()
            self.addCleanup(substitution.stop)

    def inspect(self,args,directory,cache,fence):
        self.assertTrue(args.inspect)
        with fence.collecting(),gp.Reads() as reads:
            reads.read(self.source,expected=gp.sha(b'original'))
        return self.result

    def begin(self,plan=None,**selection):
        return learning_block.begin(self.f.project,session='synthetic',operation_id='validated',
            workspace_root=self.f.project,lecture=self.f.selection|selection,
            goal_plan=self.plan['plan_id'] if plan is None else plan)

    def test_current_plan_enables_first_block(self):
        self.assertEqual(self.begin()['outcome'],'confirmed')

    def test_missing_stale_incomplete_or_wrong_scope_preserve_progress(self):
        with self.assertRaises(FileNotFoundError):
            self.begin(plan='f'*64)
        with self.assertRaisesRegex(ValueError,'first reviewed'):
            self.begin(start=1)
        self.result['technical_complete']=False
        with self.assertRaisesRegex(ValueError,'Full technical'):
            self.begin()
        self.result.update(technical_complete=True,snapshot='c'*64)
        with self.assertRaisesRegex(ValueError,'no longer current'):
            self.begin()
        self.assertEqual(self.db.read_bytes(),self.before)

    def test_changed_review_invalidates_plan(self):
        with gp.journal(self.directory) as (guard,fd):
            gp.save(guard,fd,self.descriptor['token']+'.json',dict(self.receipt,summary='Updated'),
                    expected=gp.sha(gp.encoded(self.receipt)))
        with self.assertRaisesRegex(ValueError,'no longer current'):
            self.begin()
        self.assertEqual(self.db.read_bytes(),self.before)

    def test_source_change_after_inspect_blocks_commit(self):
        import learning_block_lecture as adapter
        original=adapter.LegacyJournal.context
        def invalidate(obj,*args,**kwargs):
            result=original(obj,*args,**kwargs)
            self.source.write_bytes(b'modified')
            return result
        with patch.object(adapter.LegacyJournal,'context',invalidate), self.assertRaisesRegex(ValueError,'snapshot'):
            self.begin()
        self.assertEqual(self.db.read_bytes(),self.before)

    def test_change_during_final_staging_refuses_goal_commit(self):
        from legacy_image import ImageTransaction
        original=ImageTransaction.before_publish
        def change(tx):
            self.source.write_bytes(b'changed at SQLite stage barrier')
            original(tx)
        from learning_block_store import CommitInterrupted
        with patch.object(ImageTransaction,'before_publish',change), self.assertRaises(CommitInterrupted) as error:
            self.begin()
        self.assertIn('snapshot',str(error.exception.cause))
        self.assertEqual(error.exception.outcome,'not_submitted')
        self.assertEqual(self.db.read_bytes(),self.before)

    def test_change_at_latch_sync_blocks_publication_and_exact_retry(self):
        from legacy_image import ImageTransaction
        from learning_block_store import CommitInterrupted
        original=ImageTransaction.sync_latch

        def change(tx,*args,**kwargs):
            result=original(tx,*args,**kwargs)
            self.source.write_bytes(b'changed during submit latch sync')
            return result
        with patch.object(ImageTransaction,'sync_latch',change), self.assertRaises(CommitInterrupted) as error:
            self.begin()
        self.assertEqual(error.exception.outcome,'not_submitted')
        self.assertEqual(self.db.read_bytes(),self.before)
        self.source.write_bytes(b'original')
        first=self.begin()
        database=self.db.read_bytes()
        self.assertEqual(first['commit_id'],self.begin()['commit_id'])
        self.assertEqual(self.db.read_bytes(),database)


    def test_new_review_at_publish_barrier_and_competing_writer(self):
        import subprocess
        import sys
        from legacy_image import ImageTransaction
        from learning_block_store import CommitInterrupted
        original=ImageTransaction.before_publish
        inspect=self.inspect
        missing=self.directory/'candidate.review.json'

        def inspect_with_missing(args,directory,cache,fence):
            result=inspect(args,directory,cache,fence)
            with fence.collecting(),gp.Reads() as reads:
                with self.assertRaises(FileNotFoundError):
                    reads.read(missing)
            return result

        def late_review(tx):
            # A cooperating writer must wait. A direct edit before the
            # publication guard must still invalidate the operation.
            lock=self.directory/'.lesson.lock'
            contender=subprocess.run([sys.executable,'-B','-c',
                'import fcntl,sys; f=open(sys.argv[1],"rb"); '
                'fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)',str(lock)],
                capture_output=True,text=True,timeout=3)
            self.assertNotEqual(contender.returncode,0)
            self.assertIn('BlockingIOError',contender.stderr)
            missing.write_bytes(b'new review')
            return original(tx)

        with patch('lecture_ranges.prepare_ranges',side_effect=inspect_with_missing), \
             patch.object(ImageTransaction,'before_publish',late_review), \
             self.assertRaises(CommitInterrupted) as error:
            self.begin()
        self.assertIn('snapshot',str(error.exception.cause))
        self.assertEqual(error.exception.outcome,'not_submitted')
        self.assertEqual(self.db.read_bytes(),self.before)
        self.assertEqual(missing.read_bytes(),b'new review')

    def test_refused_first_activation_preserves_checkpoint_and_ordinary_progress(self):
        import contextlib
        import io
        import json
        import course
        import learning_tools
        from legacy_image import ImageTransaction, INTENT, PUBLICATION_LATCH
        from learning_block_store import CommitInterrupted

        self.db.unlink()  # Synthetic checkpoint-only profile.
        folder=self.db.parent
        before=learning_tools.cursor(self.f.args)
        self.assertTrue(before['valid'])
        original=ImageTransaction.sync_latch

        def invalidate(tx,*args,**kwargs):
            result=original(tx,*args,**kwargs)
            self.source.write_bytes(b'changed at latch sync')
            return result

        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(ImageTransaction,'sync_latch',invalidate), self.assertRaises(CommitInterrupted) as error:
                    self.begin()
                self.assertEqual(error.exception.outcome,'not_submitted')
                self.assertIn('snapshot',str(error.exception.cause))
                self.assertFalse(self.db.exists())
                self.assertEqual(self.f.cursor.read_bytes(),self.f.old_cursor)
                self.assertEqual(learning_tools.cursor(self.f.args),before)
                self.assertTrue((folder/INTENT).is_file())
                self.assertFalse((folder/PUBLICATION_LATCH).exists())
                self.source.write_bytes(b'original')

        resume=json.loads(self.f.cursor_input.read_text())
        self.f.cursor_input.write_text(json.dumps(resume|{'time':10,'recap':'Resumed legacy lesson'}))
        resumed=learning_tools.resume(self.f.f.args(profile='default',state_file=self.f.cursor_input,
                                                  expected_revision=before['revision']))
        saved=learning_tools.cursor(self.f.args)
        self.assertEqual((saved['revision'],saved['state']),(resumed['revision'],resumed['state']))
        with contextlib.redirect_stdout(io.StringIO()):
            course.progress(self.f.f.args(profile='default',topic='continued',stage='explained',
                                         details='Ordinary legacy progress',homework_revision=None))
        self.assertEqual(learning_tools.cursor(self.f.args),saved)
        progress=course.read_progress(self.f.args)
        self.assertEqual(progress['event_count'],1)
        self.assertEqual(progress['progress'][0]['topic'],'continued')
        first=self.begin()
        self.assertEqual(first['outcome'],'confirmed')
        self.assertEqual(learning_tools.cursor(self.f.args),saved)
        self.assertEqual(course.read_progress(self.f.args),progress)
        committed=self.db.read_bytes()
        self.assertEqual(self.begin()['commit_id'],first['commit_id'])
        self.assertEqual(self.db.read_bytes(),committed)

    def test_checkpoint_only_profile_prepublication_faults_and_exact_retries(self):
        import errno
        import learning_tools
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        before=learning_tools.cursor(self.f.args)
        self.assertTrue(before['valid'])
        for target in ('intent_file','intent_osfsync','intent_directory','stage_file',
                       'submit_file','submit_osfsync','submit_directory'):
            with self.subTest(target=target):
                image,sync,fsync,rename,trace,failures=self.f.evidence_sync_hooks(self.f,target)
                for _ in range(2):
                    with patch.object(image,'full_sync',sync), patch.object(image.os,'fsync',fsync), \
                         patch.object(ImageTransaction,'replace',rename), \
                         self.assertRaises((OSError,CommitInterrupted)) as error:
                        self.begin()
                    interrupted=error.exception
                    cause=getattr(interrupted,'cause',interrupted)
                    self.assertEqual(cause.errno,errno.EIO)
                    if target=='submit_directory':
                        self.assertEqual(interrupted.outcome,'unknown')
                        self.assertEqual([err.errno for err in interrupted.cleanup_errors],[errno.EIO])
                    elif isinstance(interrupted,CommitInterrupted):
                        self.assertEqual(interrupted.outcome,'not_submitted')
                    self.assertNotIn('rename:attempt',trace)
                    self.assertFalse(self.db.exists())
                    self.assertFalse((self.db.parent/PUBLICATION_LATCH).exists())
                    self.assertEqual(learning_tools.cursor(self.f.args),before)
                self.assertEqual(len(failures),4 if target=='submit_directory' else 2)

        self.assertEqual(self.begin()['outcome'],'confirmed')
        self.assertEqual(learning_tools.cursor(self.f.args),before)

    def test_foreign_submit_marker_survives_failed_cancellation(self):
        import learning_tools
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        marker=self.db.parent/PUBLICATION_LATCH
        original=ImageTransaction.sync_latch

        def substitute(tx,*args,**kwargs):
            result=original(tx,*args,**kwargs)
            marker.rename(marker.with_suffix('.original'))
            marker.write_bytes(b'foreign marker')
            return result
        with patch.object(ImageTransaction,'sync_latch',substitute), self.assertRaises(CommitInterrupted) as error:
            self.begin()
        self.assertEqual(error.exception.outcome,'unknown')
        self.assertTrue(error.exception.cleanup_errors)
        self.assertEqual(marker.read_bytes(),b'foreign marker')
        self.assertFalse(self.db.exists())
        self.assertFalse(learning_tools.cursor(self.f.args)['valid'])

    def test_first_activation_cannot_adopt_marker_it_did_not_create(self):
        import learning_tools
        from legacy_image import ImageTransaction, PUBLICATION_LATCH, digest, encoded
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        marker=self.db.parent/PUBLICATION_LATCH
        values=[]

        def introduce(tx):
            raw=encoded(dict(schema='legacy_lbs_submit_v1',intent_hash=digest(tx.required_intent)))
            marker.write_bytes(raw)
            values.append(raw)

        with patch.object(ImageTransaction,'before_publish',introduce), self.assertRaises(CommitInterrupted) as error:
            self.begin()
        self.assertEqual(error.exception.outcome,'unknown')
        self.assertIn('Unexpected submit evidence',str(error.exception.cause))
        self.assertEqual(marker.read_bytes(),values[0])
        self.assertFalse(self.db.exists())
        self.assertFalse(learning_tools.cursor(self.f.args)['valid'])

    def test_unknown_first_publication_keeps_submit_marker_and_blocks_legacy(self):
        import course
        import learning_tools
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        with patch.object(ImageTransaction,'replace',side_effect=KeyboardInterrupt('unknown native submit')), \
             self.assertRaises(CommitInterrupted) as caught:
            self.begin()
        self.assertEqual(caught.exception.outcome,'unknown')
        self.assertEqual(caught.exception.observation,'unknown')
        marker=self.db.parent/PUBLICATION_LATCH
        raw=marker.read_bytes()
        self.assertFalse(self.db.exists())
        self.assertEqual(self.f.cursor.read_bytes(),self.f.old_cursor)
        self.assertFalse(learning_tools.cursor(self.f.args)['valid'])
        with self.assertRaisesRegex(ValueError,'activation is ambiguous'):
            course.progress(self.f.f.args(profile='default',topic='continued',stage='explained',
                                         details='Must wait for recovery',homework_revision=None))
        with self.assertRaisesRegex(ValueError,'activation is ambiguous'):
            self.begin()
        self.assertEqual(marker.read_bytes(),raw)

    def test_observed_first_publication_recovers_without_resubmitting(self):
        import learning_tools
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        image,sync,fsync,rename,trace,failures=self.f.evidence_sync_hooks(self.f,'target_directory')
        with patch.object(image,'full_sync',sync), patch.object(image.os,'fsync',fsync), \
             patch.object(ImageTransaction,'replace',rename), self.assertRaises(CommitInterrupted) as caught:
            self.begin()
        error=caught.exception
        self.assertEqual((error.outcome,error.observation,error.durability),('unknown','observed','unconfirmed'))
        self.assertEqual(trace.count('rename:attempt'),1)
        self.assertEqual(failures,['target_directory'])
        self.assertTrue(self.db.is_file())
        marker=self.db.parent/PUBLICATION_LATCH
        raw=self.db.read_bytes()
        submit=marker.read_bytes()
        with patch.object(ImageTransaction,'replace',side_effect=AssertionError('no resubmit')):
            recovery=learning_block.recover(self.f.project,session='synthetic',block_id='validated',
                                            workspace_root=self.f.project,lecture=True)
            again=self.begin()
        self.assertEqual(recovery['state']['commits']['validated'],error.receipt)
        self.assertEqual(again['commit_id'],error.receipt['commit_id'])
        self.assertEqual(self.db.read_bytes(),raw)
        self.assertEqual(marker.read_bytes(),submit)
        self.assertTrue(learning_tools.cursor(self.f.args)['valid'])

    def test_cancellation_keeps_profile_lock_until_directory_sync(self):
        import subprocess
        import sys
        import learning_tools
        from legacy_image import ImageTransaction
        from learning_block_store import CommitInterrupted

        self.db.unlink()
        before=learning_tools.cursor(self.f.args)
        original=ImageTransaction.cancel_first_submit
        reached=[]

        def cancel(tx):
            lock=self.db.parent/'.legacy-progress.lock'
            process=subprocess.run([sys.executable,'-B','-c',
                'import fcntl,sys; f=open(sys.argv[1],"rb"); '
                'fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)',str(lock)],
                capture_output=True,text=True,timeout=3)
            self.assertNotEqual(process.returncode,0)
            self.assertIn('BlockingIOError',process.stderr)
            original(tx)
            reached.append(True)

        sync=ImageTransaction.sync_latch
        def invalidate(tx,*args,**kwargs):
            result=sync(tx,*args,**kwargs)
            self.source.write_bytes(b'changed after latch')
            return result
        with patch.object(ImageTransaction,'cancel_first_submit',cancel), \
             patch.object(ImageTransaction,'sync_latch',invalidate), self.assertRaises(CommitInterrupted) as failure:
            self.begin()
        self.assertEqual(reached,[True])
        self.assertEqual(failure.exception.outcome,'not_submitted')
        self.assertEqual(learning_tools.cursor(self.f.args),before)


class PageDelivery(unittest.TestCase):
    def test_interactive_selective_and_resumed_pages_reuse_one_projection(self):
        import io
        import json
        from types import SimpleNamespace
        from unittest.mock import Mock
        rows=[dict(id=str(i),text='строка '*70) for i in range(8)]
        args=SimpleNamespace(budget=1400,serve=True,all_pages=False,page=0)
        expected=list(gp.review_pages(rows,args.budget))
        self.assertGreater(len(expected),2)
        out=io.BytesIO()
        with patch('goal_preparation.sys.stdin',SimpleNamespace(buffer=io.BytesIO(b'2\n0\n'))), \
             patch('goal_preparation.sys.stdout',SimpleNamespace(buffer=out)), \
             patch.object(gp,'review_pages',wraps=gp.review_pages) as projection:
            gp.deliver_pages(rows,args,Mock())
            projection.assert_called_once()
        self.assertEqual([x['rows'] for x in map(json.loads,out.getvalue().splitlines())],
                         [expected[2],expected[0]])
        out=io.BytesIO()
        args.serve=False
        args.all_pages=True
        args.page=1
        with patch('goal_preparation.sys.stdout',SimpleNamespace(buffer=out)):
            gp.deliver_pages(rows,args,Mock())
        pages=out.getvalue().splitlines(keepends=True)
        self.assertTrue(all(len(page)<=args.budget for page in pages))
        self.assertEqual([x['rows'] for x in map(json.loads,pages)],expected[1:])


class EvidenceRelevance(unittest.TestCase):
    def test_outside_frame_cannot_close_a_coverage_gap(self):
        counts=dict(speech=1,frames=1,audio=1,diagnostics=1)
        receipt=dict(token='a'*64,core=[0,300],counts=counts,summary='Summary',
            claims=[dict(text='Only the title',basis=['speech:0'],verification='asr_unverified')],
            uncertainties=['Coverage uncertain'],blocking=[],
            diagnostics={'diagnostics:0':dict(status='non_material',reason='Generic explanation',basis=['frames:0'])})
        with self.assertRaisesRegex(ValueError,'source evidence|original audio'):
            gp.validate_review(receipt,receipt['token'],receipt['core'],counts,['diagnostics:0'])


class AppearingDependency(unittest.TestCase):
    def test_buffered_page_refuses_new_expected_name(self):
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            path=Path(root).resolve()/'candidate.review.json'
            with gp.Fence() as fence, fence.collecting():
                with gp.Reads(watch_absence='selected') as reads:
                    with self.assertRaises(FileNotFoundError):
                        reads.read(path)
                fence.check()
                path.write_bytes(b'new review')
                with self.assertRaisesRegex(ValueError,'snapshot|appeared'):
                    fence.check()


class ReviewCLI(unittest.TestCase):
    def setUp(self):
        from test_context import ContextRegression
        from screen_ocr import engine, signature
        import course

        fixture=ContextRegression()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture=fixture
        self.folder=fixture.add('one',0,50,[(1,2,'Title')],
            [(n,b'image'+str(n).encode()) for n in (1,20,21,30)])
        packet=course.read(self.folder/'tutor_packet.json')
        packet.pop('asr_quality',None)
        packet.pop('audio_quality',None)
        packet['recognition']={'assessment':{
            'review_intervals':[dict(start=20,end=22,reason='coverage_unverified')],
        }}
        fixture.save_packet(self.folder,packet)
        self.registry=fixture.lesson/'lesson.json'
        data=course.read(self.registry)
        self.source=fixture.directory/'source.java'
        self.source.write_text('final int retryCount = 3;')
        data['resources']={'items':[dict(id='code',source=str(self.source),origin=dict(raw_file=str(self.source),
                                                     sha256=gp.sha(self.source.read_bytes())))]}
        course.save(self.registry,data)
        manifest_path=self.folder/'manifest.json'
        manifest=course.read(manifest_path)
        self.audio=self.folder/'audio.wav'
        self.audio.write_bytes(b'known fixture bytes')
        manifest['audio_sha256']=gp.sha(self.audio.read_bytes())
        course.save(manifest_path,manifest)
        self.ocr=fixture.lesson/'evidence'/'ocr'
        self.ocr.mkdir(parents=True)
        for frame in packet['frames']:
            binding=dict(lesson='lesson-01',video_sha256=manifest['source_sha256'],
                frame_id='p'+gp.sha(b'prepared/one')[:16]+':'+frame['id'],
                frame_sha256=manifest['evidence_sha256'][frame['file']],frame_seconds=frame['approx_seconds'])
            keybody=dict(binding=binding,region=None,engine=engine())
            candidate=dict(keybody,lines=[dict(text='проверка '*80)])
            key=signature(keybody)
            course.save(self.ocr/(key+'.json'),dict(candidate,sha256=signature(candidate)))
            if frame['approx_seconds']==20:
                self.review_path=self.ocr/(key+'.review.json')
        with gp.Reads() as reads:
            self.descriptor,self.rows=gp.range_evidence(fixture.lesson,data,data['prepared_fragments'][0],
                                                       [0.,50.],reads,materialize=True)
        self.assertGreater(len(list(gp.review_pages(self.rows,2500))),1)

    def cli(self,action,*extra):
        import sys
        return [sys.executable,'-B',gp.__file__,action,'--course',str(self.fixture.path),'--lesson','lesson-01',
                '--packet',self.descriptor['packet'],'--token',self.descriptor['token'],
                '--core','0','50','--budget','2500',*extra]

    def test_existing_and_new_dependencies_invalidated_in_both_delivery_modes(self):
        import json
        import select
        import subprocess
        import course

        def page(process,n):
            process.stdin.write(f'{n}\n'.encode())
            process.stdin.flush()
            self.assertTrue(select.select([process.stdout],[],[],8)[0])
            return process.stdout.readline()

        for mutation in ('review','candidate','attachment','source_bytes'):
            with self.subTest(mutation=mutation):
                known=['--known-shared',self.descriptor['shared']] if mutation=='source_bytes' else []
                with subprocess.Popen(self.cli('review','--serve',*known),stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE,stderr=subprocess.PIPE) as process:
                    original=course.read(self.registry)
                    try:
                        self.assertEqual(json.loads(page(process,0))['page'],0)
                        # Simulate the worker publishing an adjacent packet.
                        sibling=dict(original['prepared_fragments'][0],packet_sha256='e'*64)
                        course.save(self.registry,original|{'prepared_fragments':original['prepared_fragments']+[sibling]})
                        (self.ocr/'unrelated.json').write_text('{}')
                        self.assertEqual(json.loads(page(process,1))['page'],1)
                        if mutation=='review':
                            self.review_path.write_text('{"events":[]}')
                        elif mutation=='candidate':
                            candidate=sorted(p for p in self.ocr.glob('*.json') if p.stem!='unrelated')[0]
                            initial=candidate.read_bytes()
                            candidate.write_bytes(initial+b' ')
                        elif mutation=='attachment':
                            course.save(self.registry,original|{'term_notes':{'new':'retryCount'}})
                        else:
                            self.source.write_text('final int retryCount = 5;')
                        self.assertEqual(page(process,1),b'')
                        self.assertEqual(process.wait(timeout=3),2)
                        self.assertTrue(process.stderr.read())
                        ordinary=subprocess.run(self.cli('review','--page','1'),capture_output=True,timeout=8)
                        self.assertEqual((ordinary.returncode,ordinary.stdout),(2,b''))
                    finally:
                        if process.poll() is None:process.kill()
                        course.save(self.registry,original)
                        if mutation=='review' and self.review_path.exists():self.review_path.unlink()
                        if mutation=='candidate' and 'initial' in locals():candidate.write_bytes(initial)
                        if mutation=='source_bytes':self.source.write_text('final int retryCount = 3;')

    def test_cli_receipt_and_finalization_require_relevant_evidence(self):
        from copy import deepcopy
        import json
        import subprocess
        evidence=self.descriptor
        required,=evidence['required_checks']
        receipt=dict(token=evidence['token'],core=evidence['core'],counts=evidence['counts'],
            summary='The retryCount example',claims=[dict(text='The first slide has a title',basis=['speech:0'],
            verification='asr_unverified')],uncertainties=['Title recognition unchecked'],blocking=[],
            diagnostics={row['id']:dict(status='non_material',reason='Informational metadata',basis=[])
                         for row in self.rows if row['id'].startswith('diagnostics:')})
        decision=dict(status='resolved',reason='The assignment and its operand agree with the code',
                      basis=['audio:0','frames:1','sources:0'],
                      source_check={'from':20,'to':22,'finding':'heard','observation':'The instructor sets retryCount to three.',
                                    'attachments':{'sources:0':dict(quote='final int retryCount = 3;',anchor='retryCount',
                                                                   relevance='Exact assignment being described')}})
        for change,message in (
            ({'basis':['frames:0']},'original audio'),
            ({'basis':['audio:0','frames:0']},'outside'),
            ({'source_check':decision['source_check']|{'from':21}},'does not cover'),
            ({'source_check':decision['source_check']|{'finding':'ambiguous'}},'stay unresolved'),
            ({'source_check':decision['source_check']|{'attachments':{'sources:0':dict(
                quote='retryCount = 5;',anchor='retryCount',relevance='Unfounded')}}},'Quotation not found'),
        ):
            with self.subTest(message=message):
                value=deepcopy(receipt)
                value['diagnostics'][required]=decision|change
                result=subprocess.run(self.cli('save'),input=json.dumps(value),capture_output=True,text=True,timeout=8)
                self.assertEqual((result.returncode,result.stdout),(2,''))
                self.assertIn(message,result.stderr)
        receipt['diagnostics'][required]=dict(status='unresolved',reason='Conflicting source',basis=['audio:0'])
        receipt['blocking']=['Contradictory value remains unresolved']
        blocks=[dict(title='Retry',explanation='Assignment',question='Which value?',ranges=[evidence['token']])]
        result=dict(technical_complete=True,snapshot='b'*64,duration=50)
        def save(value,previous=None):
            extra=['--expected-review',gp.sha(gp.encoded(previous))] if previous else []
            proc=subprocess.run(self.cli('save',*extra),input=json.dumps(value),capture_output=True,text=True,timeout=8)
            self.assertEqual(proc.returncode,0,proc.stderr)
        save(receipt)
        with self.assertRaisesRegex(ValueError,'Unresolved'):
            gp.finalize(self.fixture.lesson,result,[evidence],blocks,lambda:None,{})
        resolved=deepcopy(receipt)
        resolved['diagnostics'][required]=decision
        resolved['blocking']=[]
        save(resolved,receipt)
        self.assertTrue(gp.finalize(self.fixture.lesson,result,[evidence],blocks,lambda:None,{})['meaning_review_reported'])
        self.source.write_text('final int retryCount = 5;')
        with self.assertRaisesRegex(ValueError,'SHA256'):
            gp.finalize(self.fixture.lesson,result,[evidence],blocks,lambda:None,{})
