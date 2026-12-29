"""The same LBS API over existing legacy progress SQLite and verified video evidence."""
import contextlib,io,json,sys,sqlite3,subprocess
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import test_code_stages
import course,connection,project_mentor as pm,learning_tools
import learning_block as block

class LectureBlocks(unittest.TestCase):
    def setUp(self):
        self.f=test_code_stages.CodeStages();self.f.setUp();self.addCleanup(self.f.tearDown);self.f.save()
        self.root=self.f.f.path;self.project=self.root.parent/'project';self.project.mkdir()
        p=pm.probe(self.project,workspace_root=self.project);pm.set_mode(self.project,'primary',workspace_root=self.project,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)
        connection.dispatch(NS(project=self.project,scope='project',action='connect',course=self.root,profile='default',expected_revision=0))
        self.args=self.f.args(profile='default')
        with contextlib.redirect_stdout(io.StringIO()):course.progress(self.f.args(profile='default',topic='old-topic',stage='understood',details='Existing learner progress',homework_revision=None))
        self.cursor=self.root/'learners/default/cursor.json'
        self.cursor_input=self.root.parent/'cursor-input.json';self.cursor_input.write_text(json.dumps(dict(lesson='lesson-01',time=5,topic='old-topic',recap='Old checkpoint',next_step='Continue old lesson',pending_question='',misconceptions=[])))
        learning_tools.resume(self.f.args(profile='default',state_file=self.cursor_input,expected_revision=0))
        self.old_cursor=self.cursor.read_bytes();self.old=course.read_progress(self.args)
        self.selection=dict(lesson='lesson-01',start=0,end=30,topic='video-block',goal='Understand assignment',criteria=['Explain the shown assignment'])
    def begin(self):
        return block.begin(self.project,session='synthetic',operation_id='video-block',workspace_root=self.project,lecture=self.selection)
    def packet(self):
        return dict(interactions=[dict(id='q1',question='What is x?',answer='One',assessment=dict(result='correct',rationale='Matches shown code',criteria=[1]),help_before=[],help_after=[])],checkpoint=dict(recap='Assignment explained',next_step='Practice',pending_question=None),final_task=dict(id='final',question='What is x after x=2?',criteria=[1],rationale='Fresh independent example'))
    def submit(self,b,action='flush',packet=None,op='flush'):
        return block.submit(self.project,session='synthetic',block_id='video-block',operation_id=op,action=action,packet=self.packet() if packet is None else packet,expected_revision=b['revision'],workspace_root=self.project,lecture=True)
    def test_roundtrip_preserves_video_provenance_and_legacy_data(self):
        b=self.begin();c=b['context'];self.assertEqual(c['kind'],'lecture');self.assertTrue(c['material']['coverage']['complete']);self.assertTrue(c['material']['speech']);self.assertTrue(c['material']['frames']);self.assertTrue(c['material']['code_stages'])
        self.assertEqual(self.cursor.read_bytes(),self.old_cursor);self.assertEqual(course.read_progress(self.args),self.old)
        r=self.submit(b);self.assertEqual(course.read_progress(self.args)['progress'],self.old['progress'])
        result=self.submit(r,'result',dict(answer='Two',stage='solved_independently',details='Actual synthetic practice answer',hints=0,help=[]),'result')
        progress=course.read_progress(self.args);self.assertEqual(progress['progress'][0],self.old['progress'][0]);self.assertEqual(progress['event_count'],self.old['event_count']+1)
        cursor=learning_tools.cursor(self.args);self.assertTrue(cursor['valid']);self.assertEqual(cursor['state']['lesson'],'lesson-01');self.assertEqual(cursor['state']['time'],30)
        self.assertFalse((self.root/'learners/default/unit-learning.json').exists())
        recovered=block.recover(self.project,session='synthetic',block_id='video-block',workspace_root=self.project,lecture=True)
        self.assertEqual(recovered['state']['packets'][0]['interactions'][0]['answer'],'One');self.assertEqual(recovered['state']['basis']['lecture']['selection'],self.selection)
        before=course.read_progress(self.args);again=self.submit(r,'result',dict(answer='Two',stage='solved_independently',details='Actual synthetic practice answer',hints=0,help=[]),'result');self.assertEqual(again,result);self.assertEqual(course.read_progress(self.args),before)
    def test_old_progress_writer_causes_revision_conflict(self):
        b=self.begin()
        with contextlib.redirect_stdout(io.StringIO()):course.progress(self.f.args(profile='default',topic='another',stage='explained',details='Other process',homework_revision=None))
        before=course.read_progress(self.args)
        with self.assertRaises(ValueError):self.submit(b)
        self.assertEqual(course.read_progress(self.args),before)
    def test_old_resume_writer_uses_same_cursor_and_invalidates_block_basis(self):
        b=self.begin();r=self.submit(b);old=learning_tools.cursor(self.args)
        self.cursor_input.write_text(json.dumps(dict(lesson='lesson-01',time=10,topic='external',recap='Other writer',next_step='Other step',pending_question='',misconceptions=[])))
        saved=learning_tools.resume(self.f.args(profile='default',state_file=self.cursor_input,expected_revision=old['revision']))
        self.assertEqual(saved['state']['time'],10);self.assertEqual(self.cursor.read_bytes(),self.old_cursor)
        with self.assertRaises(ValueError):self.submit(r,'result',dict(answer='Two',stage='solved_independently',details='Old basis',hints=0,help=[]),'stale-result')
    def test_frame_or_code_change_refuses_whole_packet(self):
        b=self.begin();frame=self.f.folder/'frames/0.jpg';frame.write_bytes(b'changed');before=course.read_progress(self.args)
        with self.assertRaises(ValueError):self.submit(b)
        self.assertEqual(course.read_progress(self.args),before)
    def test_invalid_last_item_rolls_back_packet_and_cursor(self):
        b=self.begin();p=self.packet();p['final_task']['criteria']=[99];before=course.read_progress(self.args);cursor=learning_tools.cursor(self.args)
        with self.assertRaises(ValueError):self.submit(b,packet=p)
        self.assertEqual(course.read_progress(self.args),before);self.assertEqual(learning_tools.cursor(self.args),cursor)
    def test_pause_resume_and_independent_result_keep_identity(self):
        b=self.begin();p=self.packet();p.pop('final_task');r=self.submit(b,'pause',p,'pause')
        self.assertEqual(learning_tools.cursor(self.args)['state']['recap'],'Assignment explained')
        resumed=self.submit(r,'resume',{},'resume');p=self.packet();p['interactions']=[];flushed=self.submit(resumed,packet=p)
        self.assertGreater(flushed['revision'],resumed['revision'])
    def test_sql_commit_interrupt_recovers_without_second_progress_event(self):
        import learning_block_lecture as adapter
        b=self.begin();r=self.submit(b);real=adapter.LegacyJournal.commit
        def interrupted(obj):real(obj);raise KeyboardInterrupt('after SQLite commit')
        v=dict(answer='Two',stage='solved_independently',details='Actual synthetic answer',hints=0,help=[])
        with patch.object(adapter.LegacyJournal,'commit',interrupted),self.assertRaises(block.CommitInterrupted) as caught:self.submit(r,'result',v,'result')
        self.assertEqual(caught.exception.outcome,'confirmed');before=course.read_progress(self.args);self.submit(r,'result',v,'result');self.assertEqual(course.read_progress(self.args),before)
    def test_two_courses_and_profiles_do_not_share_blocks(self):
        b=self.begin();before=course.read_progress(self.args)
        with self.assertRaises(ValueError):block.submit(self.project,session='other',block_id='video-block',operation_id='wrong',action='flush',packet=self.packet(),expected_revision=b['revision'],workspace_root=self.project,lecture=True)
        self.assertEqual(course.read_progress(self.args),before)
    def test_no_checkpoint_course_keeps_absence_until_boundary(self):
        self.cursor.unlink();self.begin();c=learning_tools.cursor(self.args)
        self.assertFalse(c['valid']);self.assertEqual(c['reason'],'no_checkpoint');self.assertFalse(self.cursor.exists())
    def test_before_sql_commit_rolls_back_packet_cursor_and_progress(self):
        import learning_block_lecture as adapter
        b=self.begin();before=course.read_progress(self.args);cursor=learning_tools.cursor(self.args)
        with patch.object(adapter.LegacyJournal,'commit',side_effect=KeyboardInterrupt('before SQL commit')),self.assertRaises(block.CommitInterrupted) as caught:self.submit(b)
        self.assertEqual(caught.exception.outcome,'not_submitted');self.assertEqual(course.read_progress(self.args),before);self.assertEqual(learning_tools.cursor(self.args),cursor)
    def test_same_commit_id_different_payload_refuses(self):
        b=self.begin();self.submit(b);p=self.packet();p['interactions'][0]['answer']='A different answer'
        before=course.read_progress(self.args)
        with self.assertRaisesRegex(ValueError,'payload'):self.submit(b,packet=p)
        self.assertEqual(course.read_progress(self.args),before)
    def test_independent_result_with_help_is_rejected(self):
        b=self.begin();r=self.submit(b);before=course.read_progress(self.args)
        with self.assertRaises(ValueError):self.submit(r,'result',dict(answer='Two',stage='solved_independently',details='Assisted',hints=0,help=[dict(level='hint',content='Read x=2',request=None)]),'assisted')
        self.assertEqual(course.read_progress(self.args),before)
    def test_current_code_change_invalidates_source_basis(self):
        b=self.begin();self.f.attach('x=2');before=course.read_progress(self.args)
        with self.assertRaises(ValueError):self.submit(b)
        self.assertEqual(course.read_progress(self.args),before)
    def test_database_leaf_replacement_never_reports_confirmed(self):
        import learning_block_lecture as adapter
        b=self.begin();db=self.root/'learners/default/progress.sqlite3';old=db.with_name('original.sqlite3');foreign=db.with_name('foreign.sqlite3');foreign.write_bytes(b'FOREIGN SENTINEL');real=adapter.LegacyJournal.commit
        def swap(obj):db.rename(old);foreign.rename(db);real(obj)
        try:
            with patch.object(adapter.LegacyJournal,'commit',swap),self.assertRaises(block.CommitInterrupted) as caught:self.submit(b)
            self.assertNotEqual(caught.exception.outcome,'confirmed');self.assertEqual(db.read_bytes(),b'FOREIGN SENTINEL')
        finally:
            if old.exists():db.rename(foreign);old.rename(db)
    def test_wal_mode_is_refused_without_switching_it(self):
        db=self.root/'learners/default/progress.sqlite3'
        with contextlib.closing(sqlite3.connect(db)) as con:con.execute('PRAGMA journal_mode=WAL')
        with self.assertRaises(ValueError):self.begin()
        with contextlib.closing(sqlite3.connect(db)) as con:self.assertEqual(con.execute('PRAGMA journal_mode').fetchone()[0],'wal')
    def test_recovery_in_new_process_preserves_receipt_and_timestamps(self):
        b=self.begin();r=self.submit(b);script=Path(__file__).resolve().parents[1]/'scripts/learning_block.py'
        p=subprocess.run([sys.executable,'-B',str(script),'recover','--lecture','--project',str(self.project),'--workspace-root',str(self.project),'--session','synthetic','--block-id','video-block'],capture_output=True,text=True,timeout=20)
        self.assertEqual(p.returncode,0,p.stderr);value=json.loads(p.stdout);self.assertEqual(value['state']['commits']['flush'],r);self.assertEqual(value['state']['basis']['lecture']['selection']['end'],30)
    def test_concurrent_writers_one_revision_winner(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        b=self.begin();barrier=threading.Barrier(2);reached=[]
        def writer(i):
            reached.append(i);barrier.wait(timeout=10)
            try:return ('ok',self.submit(b,op='race-'+str(i)))
            except ValueError as e:return ('error',str(e))
        with ThreadPoolExecutor(2) as pool:out=list(pool.map(writer,range(2)))
        self.assertEqual(sorted(reached),[0,1]);self.assertEqual(sorted(x[0] for x in out),['error','ok']);self.assertIn('revision conflict',next(x[1] for x in out if x[0]=='error'))
    def test_formative_dialogue_writes_nothing_until_flush(self):
        b=self.begin();before=course.read_progress(self.args);cursor=learning_tools.cursor(self.args)
        dialogue=[('question','actual synthetic answer') for _ in range(6)]
        self.assertEqual(course.read_progress(self.args),before);self.assertEqual(learning_tools.cursor(self.args),cursor);self.assertEqual(b['intermediate_tool_calls_required'],0)
    def test_existing_router_restores_the_video_block(self):
        import mentor_router
        self.begin();r=mentor_router.route(self.project,workspace_root=self.project,chat='synthetic',intent='continue',explicit=True)
        self.assertEqual(r['status'],'routed');self.assertEqual(r['workflow'],'teach-lecture');self.assertEqual(r['context']['current_lesson']['block_id'],'video-block');self.assertTrue(r['context']['block_sessions'][0]['requires_material_revalidation'])
    def test_no_hidden_unit_registration(self):
        self.begin();self.assertFalse((self.root/'study-units.json').exists());self.assertFalse((self.root/'learners/default/unit-learning.json').exists())
    def test_legacy_output_interrupt_preserves_receipt_and_exact_retry(self):
        import builtins
        packet=self.root.parent/'lecture-selection.json';packet.write_text(json.dumps(self.selection));argv=['learning_block','begin','--lecture-file',str(packet),'--project',str(self.project),'--workspace-root',str(self.project),'--session','synthetic','--operation-id','video-block']
        out=io.StringIO();err=io.StringIO();fired=[]
        def output(*a,**kw):
            if kw.get('file',sys.stdout) is sys.stdout:fired.append(True);raise KeyboardInterrupt('delivery after SQL commit')
            return builtins.print(*a,**kw)
        with patch.object(sys,'argv',argv),patch.object(block,'print',output,create=True),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):code=block.main()
        self.assertTrue(fired);self.assertEqual(code,2);e=json.loads(err.getvalue());self.assertEqual(e['outcome'],'confirmed');self.assertTrue(e['receipt']);self.assertFalse(e['saved']);self.assertEqual(self.begin()['commit_id'],e['receipt']['commit_id'])
    def test_unit_backed_video_uses_the_same_accepted_engine(self):
        import study_units,unit_learning
        self.cursor.unlink()  # Synthetic old continuation would otherwise require explicit selection.
        card=dict(id='video-unit',title='Assignment',summary='Selected source',objectives=['Read assignment'],criteria=['Explain assignment'],prerequisites=[],uncertainties=[],sources=[dict(kind='video',role='teacher',notes='Fixture interval',lesson='lesson-01',start=0,end=30)])
        p=self.root.parent/'unit.json';p.write_text(json.dumps(card));study_units.unit(self.f.args(profile='default',unit_file=p,expected_revision=0))
        a=unit_learning.learn_unit(self.f.args(profile='default',unit_id='video-unit'));p=self.root.parent/'context.json';p.write_text(json.dumps(dict(kind='new_topic',topic='Assignment',goal='Understand assignment',plan=['Read','Practice'])))
        unit_learning.learn_unit(self.f.args(profile='default',unit_id='video-unit',lesson_context_file=p,session='synthetic',expected_revision=0,expected_unit_sha256=a['unit']['content_sha256']))
        b=block.begin(self.project,session='synthetic',operation_id='unit-video',workspace_root=self.project)
        self.assertTrue(b['context']['unit']['source_contexts'][0]['context']['frames']);self.assertEqual(b['intermediate_tool_calls_required'],0)
    def test_profile_directory_swap_preserves_foreign_sqlite_sidecar(self):
        import learning_block_lecture as adapter
        b=self.begin();folder=self.root/'learners/default';old=folder.with_name('original-profile');foreign=self.root.parent/'foreign-profile';foreign.mkdir();sentinel=foreign/'progress.sqlite3-journal';sentinel.write_bytes(b'FOREIGN SIDECAR MUST SURVIVE');real=adapter.LegacyJournal.commit
        reached=[]
        def swap(obj):reached.append(True);folder.rename(old);folder.symlink_to(foreign,target_is_directory=True);real(obj)
        try:
            with patch.object(adapter.LegacyJournal,'commit',swap),self.assertRaises(block.CommitInterrupted) as caught:self.submit(b)
            self.assertTrue(reached,'Native commit boundary must actually be reached')
            print(json.dumps(dict(attack_hook_reached=bool(reached),outcome=caught.exception.outcome,cause=str(caught.exception.cause),foreign_sidecar_survived=sentinel.exists())))
            self.assertTrue(sentinel.exists(),'SQLite cleanup deleted a foreign journal after parent replacement')
            self.assertEqual(sentinel.read_bytes(),b'FOREIGN SIDECAR MUST SURVIVE')
        finally:
            if folder.is_symlink():folder.unlink();old.rename(folder)
    def test_unreadable_activated_db_does_not_fall_back_to_old_cursor(self):
        self.begin();self.assertTrue((self.cursor.parent/'.legacy-lbs-intent.json').is_file())
        database=self.cursor.parent/'progress.sqlite3';database.write_bytes(b'CORRUPTED OWNED FIXTURE')
        before=self.cursor.read_bytes();state=learning_tools.cursor(self.args)
        self.assertFalse(state['valid']);self.assertEqual(self.cursor.read_bytes(),before)
        self.assertNotEqual((state.get('state') or {}).get('recap'),'Old checkpoint')
    def test_after_first_activation_intent_before_commit_retains_legacy_authority(self):
        import learning_block_lecture as adapter
        with patch.object(adapter.LegacyJournal,'commit',side_effect=KeyboardInterrupt('before first commit')):
            with self.assertRaises(block.CommitInterrupted):self.begin()
        self.assertTrue((self.cursor.parent/'.legacy-lbs-intent.json').exists())
        self.assertEqual(learning_tools.cursor(self.args)['state']['recap'],'Old checkpoint')
        self.assertEqual(self.cursor.read_bytes(),self.old_cursor)
        self.assertEqual(course.read_progress(self.args),self.old)
    def test_empty_activated_db_does_not_restore_historical_checkpoint(self):
        self.begin();database=self.cursor.parent/'progress.sqlite3';database.write_bytes(b'')
        self.assertFalse(learning_tools.cursor(self.args)['valid']);self.assertEqual(self.cursor.read_bytes(),self.old_cursor)

    def test_result_after_recovery_preserves_other_chats_checkpoint(self):
        a = self.submit(self.begin())
        selection = dict(self.selection, topic='other-topic', start=1, end=20)
        b = block.begin(self.project, session='chat-b', operation_id='block-b',
                        workspace_root=self.project, lecture=selection)
        packet = self.packet()
        packet['final_task'].update(id='final-b', question='What is the answer for chat B?')
        other = block.submit(self.project, session='chat-b', block_id='block-b',
                             operation_id='flush-b', expected_revision=b['revision'],
                             action='flush', packet=packet, workspace_root=self.project, lecture=True)
        recovered = block.recover(self.project, session='synthetic', block_id='video-block',
                                  workspace_root=self.project, lecture=True)
        self.assertEqual(recovered['state']['commits']['flush'], a)
        self.assertEqual(recovered['revision'], other['revision'])
        cursor = learning_tools.cursor(self.args)
        self.assertEqual(cursor['state']['pending_question'], packet['final_task']['question'])
        event_count = course.read_progress(self.args)['event_count']
        answer = dict(answer='Two', stage='solved_independently', details='Actual answer in A', hints=0, help=[])
        receipt = self.submit(recovered, 'result', answer, 'result-a')
        self.assertEqual(receipt['outcome'], 'confirmed')
        self.assertEqual(learning_tools.cursor(self.args), cursor)
        self.assertEqual(self.submit(recovered, 'result', answer, 'result-a'), receipt)
        self.assertEqual(course.read_progress(self.args)['event_count'], event_count + 1)
        self.assertEqual(learning_tools.cursor(self.args), cursor)

    def test_uncommitted_activation_keeps_checkpoint_after_ordinary_progress(self):
        from learning_block_lecture import LegacyJournal
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('before first commit')):
            with self.assertRaises(block.CommitInterrupted) as interrupted:
                self.begin()
        self.assertEqual(interrupted.exception.outcome, 'not_submitted')
        cursor = learning_tools.cursor(self.args)
        self.assertTrue(cursor['valid'])
        for index in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                course.progress(self.f.args(profile='default', topic=f'ordinary-{index}',
                                            stage='explained', details='Ordinary progress', homework_revision=None))
            with self.subTest(index=index):
                self.assertEqual(learning_tools.cursor(self.args), cursor)
        self.assertEqual(self.cursor.read_bytes(), self.old_cursor)
        self.assertEqual(course.read_progress(self.args)['event_count'], self.old['event_count'] + 2)
        started = self.begin()
        self.assertEqual(started['context']['learning_checkpoint'], cursor)
        pending = self.submit(started)
        self.assertEqual(learning_tools.cursor(self.args)['state']['pending_question'],
                         self.packet()['final_task']['question'])
        self.submit(pending, 'result', dict(answer='Two', stage='solved_independently',
                                          details='Actual answer', hints=0, help=[]), 'result')
        self.assertEqual(learning_tools.cursor(self.args)['state']['pending_question'], '')
        from legacy_image import PRE_ACTIVATION
        with course.read_progress_database(self.args) as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (PRE_ACTIVATION,)
            ).fetchone())

    def test_valid_unrelated_image_cannot_authorize_historical_cursor(self):
        from learning_block_lecture import LegacyJournal
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('before first commit')):
            with self.assertRaises(block.CommitInterrupted):
                self.begin()
        with contextlib.redirect_stdout(io.StringIO()):
            course.progress(self.f.args(profile='unrelated', topic='different',
                                        stage='explained', details='Other profile', homework_revision=None))
        # Substitute only a disposable fixture with a valid image which never
        # descended from this profile's pre-activation basis.
        db = self.cursor.parent / 'progress.sqlite3'
        unrelated = self.cursor.parent.parent / 'unrelated/progress.sqlite3'
        db.write_bytes(unrelated.read_bytes())
        self.assertFalse(learning_tools.cursor(self.args)['valid'])
        self.assertEqual(self.cursor.read_bytes(), self.old_cursor)

    def test_same_topic_blocks_keep_cursor_until_its_own_result(self):
        a = self.submit(self.begin())
        b = block.begin(self.project, session='chat-b', operation_id='block-b',
                        workspace_root=self.project, lecture=self.selection)
        packet = self.packet()
        packet['final_task'].update(id='final-b', question='Another actual question in B?')
        b = block.submit(self.project, session='chat-b', block_id='block-b',
                         operation_id='flush-b', expected_revision=b['revision'], action='flush',
                         packet=packet, workspace_root=self.project, lecture=True)
        before = learning_tools.cursor(self.args)
        answer = dict(answer='Two', stage='solved_independently', details='Actual A answer', hints=0, help=[])
        result_a = self.submit(b, 'result', answer, 'result-a')
        self.assertEqual(learning_tools.cursor(self.args), before)
        result_b = block.submit(self.project, session='chat-b', block_id='block-b',
                                operation_id='result-b', expected_revision=result_a['revision'],
                                action='result', packet=dict(answer, details='Actual B answer'),
                                workspace_root=self.project, lecture=True)
        self.assertEqual(result_b['outcome'], 'confirmed')
        after = learning_tools.cursor(self.args)
        self.assertEqual(after['state']['pending_question'], '')
        self.assertEqual(after['state']['time'], before['state']['time'])
        self.assertEqual(after['revision'], before['revision'] + 1)
        self.assertEqual(self.submit(b, 'result', answer, 'result-a'), result_a)
        self.assertEqual(learning_tools.cursor(self.args), after)

    def test_older_metadata_without_cursor_owner_is_preserved_by_result(self):
        import learning_block_lecture as adapter
        flushed = self.submit(self.begin())
        with course.db(self.args) as con:
            data = adapter.metadata(con)
            data.pop('cursor_block_id')
            con.execute(f'UPDATE {adapter.TABLE} SET payload=? WHERE id=1', (json.dumps(data),))
        before = learning_tools.cursor(self.args)
        answer = dict(answer='Two', stage='solved_independently', details='Actual answer', hints=0, help=[])
        receipt = self.submit(flushed, 'result', answer, 'legacy-owner-result')
        self.assertEqual(receipt['outcome'], 'confirmed')
        self.assertEqual(learning_tools.cursor(self.args), before)
        self.assertEqual(self.submit(flushed, 'result', answer, 'legacy-owner-result'), receipt)

    def test_interrupted_activation_lineage_survives_bind_and_later_progress(self):
        from learning_block_lecture import LegacyJournal
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('not activated')):
            with self.assertRaises(block.CommitInterrupted) as failure:
                self.begin()
        self.assertEqual(failure.exception.outcome, 'not_submitted')
        before = learning_tools.cursor(self.args)
        with contextlib.redirect_stdout(io.StringIO()):
            course.bind(self.f.args(profile='default', chat='ordinary-chat'))
            course.progress(self.f.args(profile='default', topic='later', stage='explained',
                                        details='Ordinary writer after bind', homework_revision=None))
        self.assertEqual(learning_tools.cursor(self.args), before)
        self.assertEqual(self.cursor.read_bytes(), self.old_cursor)
        with course.read_progress_database(self.args) as con:
            self.assertEqual(con.execute('SELECT lesson FROM bindings WHERE chat=?', ('ordinary-chat',)).fetchone()[0], 'lesson-01')

    def test_committed_activation_cannot_reuse_pre_activation_lineage(self):
        from learning_block_lecture import LegacyJournal, TABLE
        from legacy_image import PRE_ACTIVATION
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('not activated')):
            with self.assertRaises(block.CommitInterrupted):
                self.begin()
        with contextlib.redirect_stdout(io.StringIO()):
            course.progress(self.f.args(profile='default', topic='before', stage='explained',
                                        details='Preserve lineage', homework_revision=None))
        self.begin()
        with course.db(self.args) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (PRE_ACTIVATION,)).fetchone())
            # Owned corruption fixture: even removing the journal through an
            # image writer must not resurrect the former JSON authority.
            con.execute(f'DROP TABLE {TABLE}')
        self.assertFalse(learning_tools.cursor(self.args)['valid'])
        self.assertEqual(self.cursor.read_bytes(), self.old_cursor)

    def test_activation_does_not_drop_unverified_lineage_metadata(self):
        from legacy_image import PRE_ACTIVATION
        with course.db(self.args) as con:
            con.execute(f'CREATE TABLE {PRE_ACTIVATION} (intent_hash TEXT NOT NULL)')
            con.execute(f'INSERT INTO {PRE_ACTIVATION} VALUES (?)', ('unverified owned fixture',))
        database = self.cursor.parent / 'progress.sqlite3'
        before = database.read_bytes()
        with self.assertRaises((ValueError, block.CommitInterrupted)):
            self.begin()
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(self.cursor.read_bytes(), self.old_cursor)

    def checkpoint_only_profile(self):
        profile = 'checkpoint-only'
        args = self.f.args(profile=profile, state_file=self.cursor_input, expected_revision=0)
        learning_tools.resume(args)
        folder = self.root / 'learners' / profile
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertTrue(learning_tools.cursor(args)['valid'])
        connection.dispatch(NS(project=self.project, scope='project', action='connect',
                               course=self.root, profile=profile,
                               expected_revision=connection.status(self.project, None)['revision']))
        return args, folder, learning_tools.cursor(args), (folder / 'cursor.json').read_bytes()

    def test_checkpoint_only_survives_interrupted_activation_without_sqlite(self):
        from learning_block_lecture import LegacyJournal
        args, folder, before, raw = self.checkpoint_only_profile()
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('before first commit')):
            with self.assertRaises(block.CommitInterrupted) as interrupted:
                self.begin()
        self.assertEqual(interrupted.exception.outcome, 'not_submitted')
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertEqual(learning_tools.cursor(args), before)
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_checkpoint_only_survives_first_progress_after_interruption(self):
        from learning_block_lecture import LegacyJournal
        args, folder, before, raw = self.checkpoint_only_profile()
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('before first commit')):
            with self.assertRaises(block.CommitInterrupted):
                self.begin()
        self.assertFalse((folder / 'progress.sqlite3').exists())
        with contextlib.redirect_stdout(io.StringIO()):
            course.progress(self.f.args(profile=args.profile, topic='ordinary', stage='explained',
                                        details='First SQLite creation', homework_revision=None))
        self.assertTrue((folder / 'progress.sqlite3').exists())
        self.assertEqual(course.read_progress(args)['event_count'], 1)
        self.assertEqual(learning_tools.cursor(args), before)
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)
        started = self.begin()
        self.assertEqual(started['context']['learning_checkpoint'], before)
        flushed = self.submit(started)
        result = self.submit(flushed, 'result', dict(answer='Two', stage='solved_independently',
                             details='Actual answer', hints=0, help=[]), 'result')
        self.assertEqual(result['outcome'], 'confirmed')
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)
        (folder / 'progress.sqlite3').unlink()
        self.assertFalse(learning_tools.cursor(args)['valid'])

    def test_checkpoint_only_activated_database_disappearance_fails_closed(self):
        args, folder, before, raw = self.checkpoint_only_profile()
        self.begin()
        (folder / 'progress.sqlite3').unlink()
        self.assertFalse(learning_tools.cursor(args)['valid'])
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_checkpoint_only_repeated_pre_submit_interruptions_keep_legacy_authority(self):
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        args, folder, before, raw = self.checkpoint_only_profile()
        for attempt in range(2):
            with self.subTest(attempt=attempt), patch.object(ImageTransaction, 'before_publish',
                                                            side_effect=KeyboardInterrupt('before submit')):
                with self.assertRaises(block.CommitInterrupted) as interrupted:
                    self.begin()
            self.assertEqual(interrupted.exception.outcome, 'not_submitted')
            self.assertFalse((folder / 'progress.sqlite3').exists())
            self.assertFalse((folder / PUBLICATION_LATCH).exists())
            self.assertEqual(learning_tools.cursor(args), before)
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)
        self.begin()
        (folder / 'progress.sqlite3').unlink()
        self.assertFalse(learning_tools.cursor(args)['valid'])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            course.progress(self.f.args(profile=args.profile, topic='forbidden', stage='explained',
                                        details='Must not recreate missing activated authority', homework_revision=None))
        self.assertFalse((folder / 'progress.sqlite3').exists())

    def test_checkpoint_only_publication_boundary_is_conservative_on_unknown_outcome(self):
        from legacy_image import ImageTransaction, PUBLICATION_LATCH
        args, folder, before, raw = self.checkpoint_only_profile()
        with patch.object(ImageTransaction, 'replace', side_effect=KeyboardInterrupt('submit boundary')):
            with self.assertRaises(block.CommitInterrupted) as interrupted:
                self.begin()
        self.assertEqual(interrupted.exception.outcome, 'unknown')
        self.assertTrue((folder / PUBLICATION_LATCH).is_file())
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertFalse(learning_tools.cursor(args)['valid'])
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_checkpoint_only_first_progress_commit_receipt_survives_interruption(self):
        from legacy_image import ImageTransaction
        from learning_block_lecture import LegacyJournal
        args, folder, before, raw = self.checkpoint_only_profile()
        with patch.object(LegacyJournal, 'commit', side_effect=KeyboardInterrupt('not submitted')):
            with self.assertRaises(block.CommitInterrupted):
                self.begin()
        real = ImageTransaction.replace
        def interrupted(tx, name):
            real(tx, name)
            raise KeyboardInterrupt('after first ordinary commit')
        with patch.object(ImageTransaction, 'replace', interrupted):
            with self.assertRaises(block.CommitInterrupted) as failure:
                with contextlib.redirect_stdout(io.StringIO()):
                    course.progress(self.f.args(profile=args.profile, topic='ordinary', stage='explained',
                                                details='One actual event', homework_revision=None))
        self.assertEqual(failure.exception.outcome, 'confirmed')
        self.assertTrue(failure.exception.receipt)
        self.assertEqual(course.read_progress(args)['event_count'], 1)
        self.assertEqual(learning_tools.cursor(args), before)
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_old_null_origin_marker_cannot_prove_nonactivation_retroactively(self):
        from legacy_image import INTENT
        args, folder, before, raw = self.checkpoint_only_profile()
        (folder / INTENT).write_text(json.dumps(dict(schema='legacy_lbs_intent_v1',
                                                   profile=args.profile, base_sha256=None)))
        self.assertFalse(learning_tools.cursor(args)['valid'])
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            course.progress(self.f.args(profile=args.profile, topic='unknown-origin', stage='explained',
                                        details='Cannot assume an absent old DB never committed', homework_revision=None))
        self.assertFalse((folder / 'progress.sqlite3').exists())

    def test_checkpoint_only_native_crash_before_and_after_publication_boundary(self):
        import select
        from legacy_image import PUBLICATION_LATCH
        script = r'''
import sys
import legacy_image as image
import learning_block as block
from pathlib import Path
project,phase,selection=sys.argv[1:]
import json
chosen=json.loads(Path(selection).read_text())
def gate():
 print('READY',flush=True)
 input()
if phase=='before_latch':
 image.ImageTransaction.before_publish=lambda tx:gate()
elif phase=='after_latch':
 real=image.publication_latch
 def latch(tx,intent,create=False,**kw):
  value=real(tx,intent,create,**kw)
  if create:gate()
  return value
 image.publication_latch=latch
else:
 real=image.ImageTransaction.replace
 def replaced(tx,name):
  real(tx,name);gate()
 image.ImageTransaction.replace=replaced
block.begin(Path(project),session='synthetic',operation_id='video-block',workspace_root=Path(project),lecture=chosen)
'''
        for phase in ('before_latch', 'after_latch', 'after_replace'):
            with self.subTest(phase=phase):
                profile = 'crash-' + phase.replace('_', '-')
                args = self.f.args(profile=profile, state_file=self.cursor_input, expected_revision=0)
                learning_tools.resume(args)
                folder = self.root / 'learners' / profile
                before = learning_tools.cursor(args)
                raw = (folder / 'cursor.json').read_bytes()
                connection.dispatch(NS(project=self.project, scope='project', action='connect',
                                       course=self.root, profile=profile,
                                       expected_revision=connection.status(self.project, None)['revision']))
                selection = self.root.parent / ('selection-' + phase + '.json')
                selection.write_text(json.dumps(self.selection))
                child = subprocess.Popen([sys.executable, '-B', '-c', script, str(self.project), phase, str(selection)],
                                         cwd=Path(__file__).resolve().parents[1]/'scripts', stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0], 'native crash gate timeout')
                    reached = child.stdout.readline().strip()
                    if reached != 'READY':
                        child.kill(); _, error = child.communicate(timeout=5)
                        self.fail('Native crash gate not reached: ' + reached + error)
                    child.kill(); _, error = child.communicate(timeout=5)
                    self.assertEqual(child.returncode, -9, error)
                finally:
                    if child.poll() is None:child.kill();child.communicate(timeout=5)
                    child.stdin.close();child.stdout.close();child.stderr.close()
                self.assertEqual((folder / 'cursor.json').read_bytes(), raw)
                if phase == 'before_latch':
                    self.assertFalse((folder / PUBLICATION_LATCH).exists())
                    self.assertFalse((folder / 'progress.sqlite3').exists())
                    self.assertEqual(learning_tools.cursor(args), before)
                elif phase == 'after_latch':
                    self.assertTrue((folder / PUBLICATION_LATCH).exists())
                    self.assertFalse((folder / 'progress.sqlite3').exists())
                    self.assertFalse(learning_tools.cursor(args)['valid'])
                else:
                    self.assertTrue((folder / PUBLICATION_LATCH).exists())
                    self.assertEqual(learning_tools.cursor(args), before)
                    (folder / 'progress.sqlite3').unlink()
                    self.assertFalse(learning_tools.cursor(args)['valid'])

    def test_publication_evidence_symlink_never_changes_foreign_bytes(self):
        from legacy_image import PUBLICATION_LATCH
        args, folder, before, raw = self.checkpoint_only_profile()
        foreign = self.root.parent / 'foreign-submit-evidence'
        foreign.write_bytes(b'FOREIGN EVIDENCE MUST SURVIVE')
        (folder / PUBLICATION_LATCH).symlink_to(foreign)
        with self.assertRaises(block.CommitInterrupted):
            self.begin()
        self.assertEqual(foreign.read_bytes(), b'FOREIGN EVIDENCE MUST SURVIVE')
        self.assertTrue((folder / PUBLICATION_LATCH).is_symlink())
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_submit_evidence_failure_keeps_primary_cleanup_and_receipt(self):
        import legacy_image as image
        args, folder, before, raw = self.checkpoint_only_profile()
        original_sync, original_close = image.full_sync, image.os.close
        marker_fd = [];closed = []
        def sync(fd):
            marker = folder / image.PUBLICATION_LATCH
            if marker.exists() and image.identity(marker.stat()) == image.identity(image.os.fstat(fd)):
                marker_fd.append(fd);raise OSError('primary submit evidence sync')
            return original_sync(fd)
        def close(fd):
            original_close(fd)
            if marker_fd and fd == marker_fd[0] and not closed:
                closed.append(fd);raise OSError('secondary submit evidence close')
        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'close', close), patch.object(image.ImageTransaction, 'replace') as submit:
            with self.assertRaises(block.CommitInterrupted) as interrupted:
                self.begin()
        self.assertEqual(str(interrupted.exception.cause), 'primary submit evidence sync')
        self.assertIn('secondary submit evidence close', [str(e) for e in interrupted.exception.cleanup_errors])
        self.assertEqual(interrupted.exception.outcome, 'not_submitted')
        self.assertEqual(interrupted.exception.observation, 'not_observed')
        self.assertEqual(interrupted.exception.durability, 'unconfirmed')
        submit.assert_not_called()
        self.assertTrue(interrupted.exception.receipt)
        self.assertEqual(len(closed), 1)
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_existing_submit_marker_is_resynced_before_exact_retry_publication(self):
        import errno
        import legacy_image as image
        folder = self.cursor.parent
        real_sync, real_replace = image.full_sync, image.ImageTransaction.replace
        sync_calls = [];renames = []
        def fail(fd):
            marker = folder / image.PUBLICATION_LATCH
            if marker.exists() and image.identity(marker.stat()) == image.identity(image.os.fstat(fd)):
                sync_calls.append(True)
                raise OSError(errno.EIO, 'submit marker sync fixture')
            return real_sync(fd)
        def replaced(tx, name):
            renames.append(True);return real_replace(tx, name)
        before = (folder / 'progress.sqlite3').read_bytes()
        for attempt in range(2):
            with patch.object(image, 'full_sync', fail), patch.object(image.ImageTransaction, 'replace', replaced):
                with self.assertRaises(block.CommitInterrupted) as interrupted:
                    self.begin()
            self.assertEqual(interrupted.exception.cause.errno, errno.EIO)
            self.assertNotEqual(interrupted.exception.outcome, 'confirmed')
            self.assertEqual(renames, [])
            self.assertEqual((folder / 'progress.sqlite3').read_bytes(), before)
        self.assertEqual(sync_calls, [True, True])
        receipt = self.begin()
        self.assertEqual(receipt['outcome'], 'confirmed')

    def evidence_sync_hooks(self, fixture, target=None):
        import errno, stat
        import legacy_image as image
        real_sync, real_fsync, real_replace = image.full_sync, image.os.fsync, image.ImageTransaction.replace
        folder = fixture.cursor.parent
        trace = [];failures = [];phase = [None]
        if target == 'rename_directory':target = 'target_directory'
        def label(fd):
            info = image.os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):return 'directory'
            for name, kind in ((image.INTENT, 'intent'), (image.PUBLICATION_LATCH, 'submit')):
                path = folder / name
                if path.exists() and image.identity(path.stat()) == image.identity(info):return kind
            database = folder / image.NAME
            if database.exists() and image.identity(database.stat()) == image.identity(info):return 'target'
            return 'stage'
        def synced(fd):
            kind = label(fd);phase[0] = kind
            trace.append(kind + ':file:attempt')
            if target == kind + '_file':
                failures.append(target);raise OSError(errno.EIO, target)
            real_sync(fd);trace.append(kind + ':file:ok')
        def fsynced(fd):
            file_kind = label(fd)
            if file_kind != 'directory':
                if target == file_kind + '_osfsync':
                    failures.append(target);raise OSError(errno.EIO, target)
                return real_fsync(fd)
            kind = phase[0];trace.append(str(kind) + ':directory:attempt')
            if target == str(kind) + '_directory':
                failures.append(target);raise OSError(errno.EIO, target)
            real_fsync(fd);trace.append(str(kind) + ':directory:ok')
        def renamed(tx, name):
            trace.append('rename:attempt');phase[0] = 'rename'
            return real_replace(tx, name)
        return image, synced, fsynced, renamed, trace, failures

    def test_prepublication_sync_fault_matrix_blocks_repeated_attempts(self):
        import errno
        for target in ('intent_file', 'intent_osfsync', 'intent_directory', 'stage_file', 'submit_file', 'submit_osfsync', 'submit_directory'):
            with self.subTest(target=target):
                fixture = LectureBlocks();fixture.setUp()
                try:
                    image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(fixture, target)
                    before = (fixture.cursor.parent / 'progress.sqlite3').read_bytes()
                    for attempt in range(2):
                        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'fsync', fsync), patch.object(image.ImageTransaction, 'replace', rename):
                            with self.assertRaises((OSError, block.CommitInterrupted)) as caught:
                                fixture.begin()
                        cause = caught.exception.cause if isinstance(caught.exception, block.CommitInterrupted) else caught.exception
                        self.assertEqual(cause.errno, errno.EIO)
                        self.assertNotEqual(getattr(caught.exception, 'outcome', None), 'confirmed')
                        self.assertNotIn('rename:attempt', trace)
                        self.assertEqual((fixture.cursor.parent / 'progress.sqlite3').read_bytes(), before)
                    self.assertEqual(failures, [target, target])
                    self.assertEqual(fixture.begin()['outcome'], 'confirmed')
                finally:fixture.doCleanups()

    def test_retry_syncs_both_evidence_files_and_directories_before_rename(self):
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self, 'submit_directory')
        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'fsync', fsync), patch.object(image.ImageTransaction, 'replace', rename):
            with self.assertRaises(block.CommitInterrupted):self.begin()
        self.assertNotIn('rename:attempt', trace)
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self)
        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'fsync', fsync), patch.object(image.ImageTransaction, 'replace', rename):
            receipt = self.begin()
        expected = ['intent:file:ok', 'intent:directory:ok', 'stage:file:ok',
                    'submit:file:ok', 'submit:directory:ok', 'rename:attempt', 'target:file:ok', 'target:directory:ok']
        for item in expected:self.assertIn(item, trace)
        positions = [trace.index(item) for item in expected]
        self.assertEqual(positions, sorted(positions), trace)
        self.assertEqual(receipt['outcome'], 'confirmed')

    def test_recovery_does_not_replay_failed_marker_attempt(self):
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self, 'submit_file')
        with patch.object(image, 'full_sync', sync), patch.object(image.ImageTransaction, 'replace', rename):
            with self.assertRaises(block.CommitInterrupted):self.begin()
        folder = self.cursor.parent
        def snapshot():return {p.name:p.read_bytes() for p in folder.iterdir() if p.is_file()}
        before = snapshot()
        with patch.object(image, 'full_sync', side_effect=AssertionError('recovery must not flush/write')), \
             patch.object(image.ImageTransaction, 'replace', side_effect=AssertionError('recovery must not publish')):
            with self.assertRaises(ValueError):
                block.recover(self.project, session='synthetic', block_id='video-block',
                              workspace_root=self.project, lecture=True)
        self.assertEqual(snapshot(), before)
        receipt = self.begin()
        committed = snapshot()
        with patch.object(image, 'full_sync', wraps=image.full_sync) as acknowledged, \
             patch.object(image.ImageTransaction, 'replace', side_effect=AssertionError('no duplicate publication')):
            recovered = block.recover(self.project, session='synthetic', block_id='video-block',
                                      workspace_root=self.project, lecture=True)
            repeated = self.begin()
        self.assertEqual(recovered['state']['commits']['video-block']['commit_id'], receipt['commit_id'])
        for field in ('commit_id', 'payload_hash', 'revision', 'outcome'):
            self.assertEqual(repeated[field], receipt[field])
        self.assertGreaterEqual(acknowledged.call_count, 2)
        self.assertEqual(snapshot(), committed)

    def test_postrename_directory_sync_error_preserves_observed_commit_receipt(self):
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self, 'rename_directory')
        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'fsync', fsync), patch.object(image.ImageTransaction, 'replace', rename):
            with self.assertRaises(block.CommitInterrupted) as interrupted:self.begin()
        self.assertEqual(failures, ['target_directory'])
        self.assertEqual(trace.count('rename:attempt'), 1)
        self.assertLess(trace.index('submit:directory:ok'), trace.index('rename:attempt'))
        # The operation did not succeed normally. Its rename was independently
        # observed, so preserve that actual fact and do not replay the packet.
        self.assertEqual(interrupted.exception.outcome, 'unknown')
        self.assertEqual(interrupted.exception.observation, 'observed')
        self.assertEqual(interrupted.exception.durability, 'unconfirmed')
        self.assertTrue(interrupted.exception.receipt)
        recovered = block.recover(self.project, session='synthetic', block_id='video-block',
                                  workspace_root=self.project, lecture=True)
        self.assertEqual(recovered['state']['commits']['video-block'], interrupted.exception.receipt)

    def test_fullfsync_eio_repeats_until_each_existing_evidence_is_synced(self):
        import errno
        import legacy_image as image
        for name in (image.INTENT, image.PUBLICATION_LATCH):
            with self.subTest(name=name):
                fixture = LectureBlocks();fixture.setUp()
                try:
                    real = image.fcntl.fcntl;reached = [];renamed = []
                    def fail(fd, command, *args):
                        marker = fixture.cursor.parent / name
                        if command == image.fcntl.F_FULLFSYNC and marker.exists() and image.identity(marker.stat()) == image.identity(image.os.fstat(fd)):
                            reached.append(True);raise OSError(errno.EIO, 'native fullfsync fixture')
                        return real(fd, command, *args)
                    for attempt in range(2):
                        with patch.object(image.fcntl, 'fcntl', fail), patch.object(image.ImageTransaction, 'replace', lambda *args:renamed.append(True)):
                            with self.assertRaises((OSError, block.CommitInterrupted)) as caught:fixture.begin()
                        cause = caught.exception.cause if isinstance(caught.exception, block.CommitInterrupted) else caught.exception
                        self.assertEqual(cause.errno, errno.EIO)
                        self.assertNotEqual(getattr(caught.exception, 'outcome', None), 'confirmed')
                        self.assertEqual(renamed, [])
                    self.assertEqual(reached, [True, True])
                    self.assertEqual(fixture.begin()['outcome'], 'confirmed')
                finally:fixture.doCleanups()

    def test_existing_evidence_sync_and_close_errors_keep_primary_cause(self):
        import errno
        import legacy_image as image
        for name in (image.INTENT, image.PUBLICATION_LATCH):
            with self.subTest(name=name):
                fixture = LectureBlocks();fixture.setUp()
                try:
                    real_sync, real_close = image.full_sync, image.os.close
                    fd_failed = [];closed = []
                    def sync(fd):
                        marker = fixture.cursor.parent / name
                        if marker.exists() and image.identity(marker.stat()) == image.identity(image.os.fstat(fd)):
                            fd_failed.append(fd);raise OSError(errno.EIO, 'primary existing evidence sync')
                        return real_sync(fd)
                    with patch.object(image, 'full_sync', sync):
                        with self.assertRaises((OSError, block.CommitInterrupted)):fixture.begin()
                    self.assertTrue((fixture.cursor.parent / name).is_file())
                    fd_failed.clear()
                    def close(fd):
                        real_close(fd)
                        if fd_failed and fd == fd_failed[0] and not closed:
                            closed.append(fd);raise OSError('secondary existing evidence close')
                    before = (fixture.cursor.parent / 'progress.sqlite3').read_bytes()
                    with patch.object(image, 'full_sync', sync), patch.object(image.os, 'close', close):
                        with self.assertRaises(block.CommitInterrupted) as interrupted:fixture.begin()
                    self.assertEqual(interrupted.exception.cause.errno, errno.EIO)
                    self.assertIn('secondary existing evidence close', [str(e) for e in interrupted.exception.cleanup_errors])
                    self.assertNotEqual(interrupted.exception.outcome, 'confirmed')
                    if name == image.PUBLICATION_LATCH:self.assertTrue(interrupted.exception.receipt)
                    self.assertEqual(closed, fd_failed)
                    self.assertEqual((fixture.cursor.parent / 'progress.sqlite3').read_bytes(), before)
                    self.assertEqual(fixture.begin()['outcome'], 'confirmed')
                finally:fixture.doCleanups()

    def test_ordinary_first_sqlite_creation_cannot_bypass_intent_sync_failure(self):
        import errno
        args, folder, before, raw = self.checkpoint_only_profile()
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self, 'intent_file')
        # Hook scope uses this specific checkpoint-only profile.
        real_sync, real_replace = image.full_sync, image.ImageTransaction.replace;reached = [];renames = []
        def renamed(tx, name):
            renames.append(True);return real_replace(tx, name)
        def failed(fd):
            intent = folder / image.INTENT
            if intent.exists() and image.identity(intent.stat()) == image.identity(image.os.fstat(fd)):
                reached.append(True);raise OSError(errno.EIO, 'intent sync')
            return real_sync(fd)
        with patch.object(image, 'full_sync', failed):
            with self.assertRaises((OSError, block.CommitInterrupted)):self.begin()
        self.assertFalse((folder / 'progress.sqlite3').exists())
        with patch.object(image, 'full_sync', failed), patch.object(image.ImageTransaction, 'replace', renamed):
            with self.assertRaises((OSError, block.CommitInterrupted)):
                with contextlib.redirect_stdout(io.StringIO()):
                    course.progress(self.f.args(profile=args.profile, topic='ordinary', stage='explained',
                                                details='Must wait for durable intent', homework_revision=None))
        self.assertEqual(renames, [])
        self.assertFalse((folder / 'progress.sqlite3').exists())
        self.assertEqual(reached, [True, True])
        self.assertEqual((folder / 'cursor.json').read_bytes(), raw)

    def test_exact_repeat_cannot_ack_without_postrename_directory_sync(self):
        image, sync, fsync, rename, trace, failures = self.evidence_sync_hooks(self, 'rename_directory')
        with patch.object(image, 'full_sync', sync), patch.object(image.os, 'fsync', fsync), patch.object(image.ImageTransaction, 'replace', rename):
            with self.assertRaises(block.CommitInterrupted):self.begin()
        self.assertEqual(trace.count('rename:attempt'), 1)
        # Every directory sync now fails, including acknowledgement of the
        # already observed commit. Retrying may sync, but must never reapply SQL.
        original = image.os.fsync;blocked = []
        def directory_error(fd):
            import stat, errno
            if stat.S_ISDIR(image.os.fstat(fd).st_mode):
                blocked.append(True);raise OSError(errno.EIO, 'repeat directory sync')
            return original(fd)
        with patch.object(image.os, 'fsync', directory_error):
            with self.assertRaises(block.CommitInterrupted):self.begin()
        self.assertTrue(blocked)
