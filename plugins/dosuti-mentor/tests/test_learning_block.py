"""Block boundaries persist in the existing journal; intermediate dialogue is chat-only."""
import copy,json,os,subprocess,sys,hashlib
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import test_unit_learning
import unit_learning as ul
import project_mentor as pm
import connection
import learning_block as block

class LearningBlock(unittest.TestCase):
    def setUp(self):
        self.f=test_unit_learning.UnitLearning();self.f.setUp();self.addCleanup(self.f.tearDown)
        self.course=self.f.f.f.path;self.project=self.course.parent/'block-project';self.project.mkdir()
        p=pm.probe(self.project,workspace_root=self.project)
        pm.set_mode(self.project,'primary',workspace_root=self.project,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)
        connection.dispatch(NS(project=self.project,scope='project',action='connect',course=self.course,profile='default',expected_revision=0))
        s=self.f.read();p=self.course.parent/'context.json';p.write_text(json.dumps(dict(kind='new_topic',topic='Maps',goal='Understand keys',plan=['Explain','Discuss','Practice'])))
        s=ul.learn_unit(self.f.args(lesson_context_file=p,session='synthetic',expected_revision=0,expected_unit_sha256=s['unit']['content_sha256']))
        self.lesson=s['learning']['lesson_context']['event']['value']['id']
    def begin(self,operation='block-a'):
        return block.begin(self.project,session='synthetic',operation_id=operation,workspace_root=self.project)
    def packet(self):
        return dict(interactions=[dict(id='q1',question='What does a map store?',answer='Keys and values',assessment=dict(result='correct',rationale='Both roles identified',criteria=[1]),help_before=[],help_after=['A key identifies a value.'])],checkpoint=dict(recap='Discussed keys',next_step='Independent practice',pending_question=None),final_task=dict(id='final-a',question='What happens when an existing key receives a new value?',criteria=[1],rationale='Fresh application'))
    def submit(self,b=None,packet=None,action='flush',operation='flush-a',revision=None):
        b=b or self.b;return block.submit(self.project,session='synthetic',block_id=b['block_id'],operation_id=operation,action=action,packet=packet or self.packet(),expected_revision=b['revision'] if revision is None else revision,workspace_root=self.project)
    def test_roundtrip_drafts_do_not_grant_mastery_and_practice_is_separate(self):
        self.b=self.begin();before=self.f.path.read_bytes();self.assertEqual(self.b['recovery'],'chat_history_only');self.assertEqual(self.b['intermediate_tool_calls_required'],0)
        # Six conversational messages are held by the model/chat, no storage API per reply.
        dialogue=[('question','answer') for _ in range(6)];self.assertEqual(self.f.path.read_bytes(),before)
        r=self.submit();s=self.f.read(lesson_id=self.lesson);self.assertEqual(s['learning']['attempt_count'],0);self.assertFalse(s['learning']['all_criteria_demonstrated'])
        self.assertEqual(len(s['learning']['practice']),1);self.assertEqual(r['outcome'],'confirmed')
        value=dict(answer='The value is replaced',stage='solved_independently',details='Synthetic actual practice answer',hints=0,help=[])
        result=self.submit(packet=value,action='result',operation='result-a',revision=r['revision'])
        self.assertEqual(self.f.read(lesson_id=self.lesson)['learning']['attempt_count'],1)
        self.assertGreater(result['revision'],r['revision'])
    def test_exact_retry_and_payload_mismatch(self):
        self.b=self.begin();r=self.submit();before=self.f.path.read_bytes();self.assertEqual(self.submit(),r);self.assertEqual(self.f.path.read_bytes(),before)
        bad=self.packet();bad['interactions'][0]['answer']='A different answer'
        with self.assertRaisesRegex(ValueError,'payload'):self.submit(packet=bad)
        self.assertEqual(before,self.f.path.read_bytes())
    def test_begin_retry_does_not_duplicate(self):
        b=self.begin();before=self.f.path.read_bytes();again=self.begin();self.assertEqual(b['block_id'],again['block_id']);self.assertEqual(before,self.f.path.read_bytes())
    def test_stale_revision_preserves_data(self):
        self.b=self.begin();self.f.save();before=self.f.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'revision'):self.submit()
        self.assertEqual(self.f.path.read_bytes(),before)
    def test_source_tampering_refuses_without_repair(self):
        self.b=self.begin();source=self.f.read()['unit']['sources'][0];p=self.course/source['snapshot'];p.chmod(0o600);p.write_text('Changed')
        before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit()
        self.assertEqual(self.f.path.read_bytes(),before)
    def test_pause_and_end_preserve_interactions_and_checkpoint(self):
        for action in ['pause','end']:
            with self.subTest(action=action):
                b=self.begin('block-'+action);packet=self.packet();packet.pop('final_task');r=self.submit(b,packet,action,action+'-a')
                journal=ul.load(self.f.path);state=journal['_blocks'][b['block_id']];self.assertEqual(state['status'],'paused' if action=='pause' else 'closed');self.assertEqual(state['packets'][-1]['interactions'][0]['answer'],'Keys and values')
                if action=='pause':
                    # Resume the same existing lesson using its unchanged lifecycle writer.
                    p=self.course.parent/'resume.json';p.write_text(json.dumps(dict(action='resume')))
                    ul.learn_unit(self.f.args(lesson_id=self.lesson,lesson_state_file=p,session='synthetic',expected_revision=r['revision'],expected_unit_sha256=b['unit_sha256']))
    def test_invalid_last_item_cannot_partially_save(self):
        self.b=self.begin();p=self.packet();p['final_task']['criteria']=[99];before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit(packet=p)
        self.assertEqual(before,self.f.path.read_bytes())
    def test_result_without_actual_answer_refused(self):
        self.b=self.begin();r=self.submit();before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit(packet=dict(answer=None,stage='solved_independently',details='No answer',hints=0,help=[]),action='result',operation='bad',revision=r['revision'])
        self.assertEqual(before,self.f.path.read_bytes())
    def test_help_before_answer_blocks_independent_credit(self):
        self.b=self.begin();r=self.submit();v=dict(answer='Replace value',stage='solved_independently',details='Assisted',hints=0,help=[dict(level='hint',content='Trace the same key',request=None)])
        before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit(packet=v,action='result',operation='result-a',revision=r['revision'])
        self.assertEqual(before,self.f.path.read_bytes())
    def test_unknown_or_postcommit_interrupt_can_be_recovered_without_replay(self):
        import learning_block_store as store
        self.b=self.begin();real=store.PinnedJournal.replace
        def interrupted(obj,*a,**kw):real(obj,*a,**kw);raise KeyboardInterrupt('after actual replace')
        with patch.object(store.PinnedJournal,'replace',interrupted),self.assertRaises(block.CommitInterrupted) as caught:self.submit()
        e=caught.exception;self.assertIsInstance(e.cause,KeyboardInterrupt);self.assertEqual(e.outcome,'confirmed');self.assertTrue(e.receipt)
        before=self.f.path.read_bytes();r=self.submit();self.assertEqual(before,self.f.path.read_bytes());self.assertEqual(r['commit_id'],'flush-a')
    def test_prepublication_failure_preserves_previous_journal(self):
        import learning_block_store as store
        self.b=self.begin();before=self.f.path.read_bytes()
        with patch.object(store.PinnedJournal,'replace',side_effect=KeyboardInterrupt('before replace')),self.assertRaises(block.CommitInterrupted) as caught:self.submit()
        self.assertEqual(before,self.f.path.read_bytes());self.assertEqual(caught.exception.outcome,'not_submitted')
    def test_recovery_in_new_process_and_no_unflushed_answers_invented(self):
        self.b=self.begin();self.submit()
        plugin=Path(__file__).resolve().parents[1]
        p=subprocess.run([sys.executable,'-B',str(plugin/'scripts/learning_block.py'),'recover','--project',str(self.project),'--workspace-root',str(self.project),'--session','synthetic','--block-id',self.b['block_id']],capture_output=True,text=True,timeout=20)
        self.assertEqual(p.returncode,0,p.stderr);value=json.loads(p.stdout);self.assertEqual(value['state']['packets'][0]['interactions'][0]['answer'],'Keys and values');self.assertEqual(value['unflushed_recovery'],'only_if_exact_chat_history_available')
    def test_other_session_cannot_write_block(self):
        self.b=self.begin();before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):block.submit(self.project,session='other',block_id=self.b['block_id'],operation_id='other',action='flush',packet=self.packet(),expected_revision=self.b['revision'],workspace_root=self.project)
        self.assertEqual(before,self.f.path.read_bytes())
    def test_profile_isolation(self):
        self.b=self.begin();self.submit();self.assertEqual(self.f.read(profile='other')['learning']['attempt_count'],0)
    def test_raw_help_cannot_be_bypassed_by_old_writer(self):
        self.b=self.begin();self.submit()
        with self.assertRaises(ValueError):self.f.save(self.f.event(question='What does a map store?',answer='Keys and values'))
    def test_policy_change_refuses_commit(self):
        self.b=self.begin();p=pm.probe(self.project,workspace_root=self.project);pm.set_mode(self.project,'off',workspace_root=self.project,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)
        before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit()
        self.assertEqual(before,self.f.path.read_bytes())
    def test_receipt_corruption_is_diagnostic(self):
        self.b=self.begin();self.submit();data=json.loads(self.f.path.read_text());data['events'][-1]['value']['packet']['interactions'][0]['answer']='CORRUPTED'
        self.f.path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):ul.load(self.f.path)
    def test_primary_verification_and_secondary_close_errors_preserved(self):
        import learning_block_store as store
        self.b=self.begin();published=[False];real_publish=store.PinnedJournal.publish;real_load=ul.load;real_exit=store.PinnedJournal.__exit__
        def publish(*a,**kw):real_publish(*a,**kw);published[0]=True
        def load(*a,**kw):
            if published[0]:raise OSError('primary verification failure')
            return real_load(*a,**kw)
        def close(*a,**kw):real_exit(*a,**kw);raise OSError('secondary close failure')
        with patch.object(store.PinnedJournal,'publish',publish),patch.object(ul,'load',load),patch.object(store.PinnedJournal,'__exit__',close),self.assertRaises(block.CommitInterrupted) as caught:self.submit()
        e=caught.exception;self.assertIn('primary verification',str(e.cause));self.assertTrue(any('secondary close' in str(x) for x in e.cleanup_errors));self.assertEqual(e.outcome,'confirmed');self.assertTrue(e.receipt)
    def test_zero_write_and_flush_failure_preserve_previous_bytes(self):
        import learning_block_store as store
        self.b=self.begin();before=self.f.path.read_bytes()
        for target in ['write','fsync']:
            with self.subTest(target=target):
                replacement=(lambda *a:0) if target=='write' else unittest.mock.Mock(side_effect=OSError('flush failure'))
                with patch.object(store.os,target,replacement),self.assertRaises(OSError):self.submit()
                self.assertEqual(self.f.path.read_bytes(),before)
    def test_profile_symlink_redirect_keeps_foreign_file(self):
        import learning_block_store as store
        self.b=self.begin();folder=self.f.path.parent;old=folder.with_name('original-profile');foreign=self.course.parent/'foreign';foreign.mkdir();target=foreign/'unit-learning.json';target.write_bytes(b'FOREIGN DATA')
        real=store.PinnedJournal.replace
        def attack(obj,name):folder.rename(old);folder.symlink_to(foreign,target_is_directory=True);real(obj,name)
        try:
            with patch.object(store.PinnedJournal,'replace',attack),self.assertRaises(block.CommitInterrupted):self.submit()
            self.assertEqual(target.read_bytes(),b'FOREIGN DATA');self.assertNotIn('flush-a',(old/'unit-learning.json').read_text())
        finally:
            if folder.is_symlink():folder.unlink();old.rename(folder)
    def test_old_writer_continues_after_versioned_block_commit(self):
        self.b=self.begin();self.submit();self.f.save(self.f.event(stage='explained',answer=None,question=None,criteria=[]));j=ul.load(self.f.path)
        self.assertIn(self.b['block_id'],j['_blocks']);self.assertEqual(j['schema'],'unit_learning_v4')
    def test_segmented_block_commit_and_old_append_preserve_receipts(self):
        import learning_segments
        self.b=self.begin()
        import course
        j=ul.load(self.f.path);data={k:j[k] for k in ('schema','revision','events')}
        for _ in range(300):
            data['revision']+=1;data['events'].append(dict(revision=data['revision'],at=course.now(),unit='maps',unit_sha256=self.b['unit_sha256'],session='synthetic',type='assessment',value=dict(stage='explained',details='x'*3900,question=None,answer=None,hints=0,criteria=[])))
        learning_segments.write(self.f.path,data);self.b['revision']=data['revision'];r=self.submit()
        self.f.save(self.f.event(stage='explained',answer=None,question=None,criteria=[]));j=ul.load(self.f.path)
        self.assertEqual(j['schema'],'unit_learning_v4');self.assertEqual(j['_block_commits']['flush-a']['receipt'],r)
    def test_router_exposes_existing_block_without_reloading_block_material(self):
        import mentor_router
        self.b=self.begin();r=mentor_router.route(self.project,workspace_root=self.project,chat='synthetic',intent='continue',explicit=True)
        self.assertEqual(r['context']['block_sessions'][0]['block_id'],self.b['block_id']);self.assertNotIn('packets',r['context']['block_sessions'][0])
    def test_concurrent_independent_writers_one_revision_winner(self):
        import time
        from storage_lock import file_lock
        self.b=self.begin();p=self.course.parent/'packet.json';p.write_text(json.dumps(self.packet()))
        plugin=Path(__file__).resolve().parents[1]
        code="""import sys,json;from pathlib import Path;sys.path.insert(0,sys.argv[1]);import learning_block as b;Path(sys.argv[2]).write_text('ready');
try:
 r=b.submit(Path(sys.argv[3]),session='synthetic',block_id='block-a',operation_id=sys.argv[4],action='flush',packet=json.loads(Path(sys.argv[5]).read_text()),expected_revision=int(sys.argv[6]),workspace_root=Path(sys.argv[3]));print(json.dumps(r))
except ValueError as e:
 print(json.dumps({'error':str(e)}));sys.exit(2)
"""
        children=[]
        try:
            with file_lock(self.course/'.study-units.lock'):
                for i in range(2):
                    marker=self.course.parent/f'ready-{i}';args=[sys.executable,'-B','-c',code,str(plugin/'scripts'),str(marker),str(self.project),'race-'+str(i),str(p),str(self.b['revision'])]
                    children.append(subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True))
                deadline=time.monotonic()+10
                while not all((self.course.parent/f'ready-{i}').exists() for i in range(2)):
                    self.assertLess(time.monotonic(),deadline);self.assertTrue(all(c.poll() is None for c in children));time.sleep(.01)
                self.assertTrue(all(c.poll() is None for c in children))
            outputs=[c.communicate(timeout=15) for c in children];self.assertEqual(sorted(c.returncode for c in children),[0,2])
            errors=[json.loads(out[0])['error'] for c,out in zip(children,outputs) if c.returncode==2]
            self.assertEqual(len(errors),1);self.assertIn('revision conflict',errors[0]);self.assertEqual(len(ul.load(self.f.path)['_blocks']['block-a']['packets']),1)
        finally:
            for c in children:
                if c.poll() is None:c.kill()
                c.communicate(timeout=5)
    def test_preferences_preserved_and_change_requires_revalidation(self):
        import learning_tools
        args=self.f.args(scope='course',set=['detail=detailed'],reset=False,onboarding=None,expected_revision=0)
        learning_tools.settings(args)
        self.b=self.begin();self.assertEqual(self.b['context']['preferences']['effective']['detail'],'detailed')
        self.assertIn('onboarding_answers',self.b['context']['preferences'])
        learning_tools.settings(self.f.args(scope='course',set=['detail=concise'],reset=False,onboarding=None,expected_revision=1))
        before=self.f.path.read_bytes()
        with self.assertRaises(ValueError):self.submit()
        self.assertEqual(self.f.path.read_bytes(),before)
    def test_formative_short_answer_routes_to_existing_block(self):
        import mentor_router
        self.b=self.begin();value=mentor_router.route(self.project,workspace_root=self.project,chat='synthetic',intent='answer',explicit=True)
        self.assertEqual(value['status'],'routed');self.assertEqual(value['workflow'],'teach-unit')
    def test_course_isolation_and_binding_change(self):
        other=test_unit_learning.UnitLearning();other.setUp();self.addCleanup(other.tearDown);other.save()
        self.b=self.begin();before=self.f.path.read_bytes();other_before=other.read()
        value=connection.status(self.project,None)
        connection.dispatch(NS(project=self.project,action='connect',scope='project',course=other.f.f.path,profile='default',expected_revision=value['revision']))
        with self.assertRaises(ValueError):self.submit()
        self.assertEqual(self.f.path.read_bytes(),before);self.assertEqual(other.read(),other_before)
    def test_help_before_practice_assisted_result_is_preserved(self):
        self.b=self.begin();r=self.submit();value=dict(answer='A new value replaces the old',stage='practice_with_help',details='Answer after actual hint',hints=1,help=[dict(level='hint',content='The key already exists.',request=None)])
        self.submit(packet=value,action='result',operation='assisted-result',revision=r['revision']);s=self.f.read(lesson_id=self.lesson)
        self.assertFalse(s['learning']['all_criteria_demonstrated']);self.assertEqual(s['learning']['practice'][0]['help'][0]['content'],'The key already exists.')
    def test_pause_resume_waiting_practice_keeps_the_same_task(self):
        self.b=self.begin();r=self.submit();packet=self.packet();packet.pop('final_task');packet['interactions']=[]
        paused=self.submit(packet=packet,action='pause',operation='pause-final',revision=r['revision'])
        resumed=block.submit(self.project,session='synthetic',block_id=self.b['block_id'],operation_id='resume-final',action='resume',packet={},expected_revision=paused['revision'],workspace_root=self.project)
        result=self.submit(packet=dict(answer='Value is replaced',stage='solved_independently',details='Actual synthetic answer',hints=0,help=[]),action='result',operation='result-after-resume',revision=resumed['revision'])
        self.assertEqual(self.f.read(lesson_id=self.lesson)['learning']['attempt_count'],1)
        j=ul.load(self.f.path);self.assertEqual(j['_blocks'][self.b['block_id']]['final_task']['id'],'final-a')
    def test_end_after_final_practice_does_not_duplicate_assessment(self):
        self.b=self.begin();r=self.submit();value=dict(answer='Value replaced',stage='solved_independently',details='Actual synthetic answer',hints=0,help=[])
        result=self.submit(packet=value,action='result',operation='result-a',revision=r['revision']);p=self.packet();p.pop('final_task');p['interactions']=[]
        self.submit(packet=p,action='end',operation='end-after-result',revision=result['revision'])
        self.assertEqual(self.f.read(lesson_id=self.lesson)['learning']['attempt_count'],1)
    def test_file_descriptors_closed_after_success_and_failed_write(self):
        import fcntl,errno,learning_block_store as store
        def opened():
            value=set()
            for fd in range(256):
                try:fcntl.fcntl(fd,fcntl.F_GETFD);value.add(fd)
                except OSError as e:
                    if e.errno!=errno.EBADF:raise
            return value
        before=opened();self.b=self.begin();self.assertEqual(opened(),before)
        with patch.object(store.os,'write',return_value=0),self.assertRaises(OSError):self.submit()
        self.assertEqual(opened(),before);self.submit();self.assertEqual(opened(),before)
    def test_cli_serializes_interrupted_commit_without_success(self):
        import contextlib,io,learning_block_store as store
        self.b=self.begin();p=self.course.parent/'packet-cli.json';p.write_text(json.dumps(self.packet()));real=store.PinnedJournal.replace
        def after(*a,**kw):real(*a,**kw);raise KeyboardInterrupt('CLI interrupt after commit')
        out=io.StringIO();err=io.StringIO();argv=['learning_block','flush','--project',str(self.project),'--workspace-root',str(self.project),'--session','synthetic','--block-id','block-a','--operation-id','cli-flush','--expected-revision',str(self.b['revision']),'--packet-file',str(p)]
        with patch.object(sys,'argv',argv),patch.object(store.PinnedJournal,'replace',after),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):code=block.main()
        value=json.loads(err.getvalue());self.assertEqual(code,2);self.assertEqual(out.getvalue(),'');self.assertFalse(value['saved']);self.assertEqual(value['outcome'],'confirmed');self.assertEqual(value['cause']['type'],'KeyboardInterrupt');self.assertTrue(value['receipt']);self.assertEqual(value['cleanup_errors'],[])
    def test_interaction_id_cannot_be_committed_twice_across_pause_and_flush(self):
        self.b=self.begin();p=self.packet();p.pop('final_task');paused=self.submit(packet=p,action='pause',operation='pause-a')
        resumed=block.submit(self.project,session='synthetic',block_id=self.b['block_id'],operation_id='resume-a',action='resume',packet={},expected_revision=paused['revision'],workspace_root=self.project)
        before=self.f.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'interaction'):self.submit(revision=resumed['revision'])
        self.assertEqual(self.f.path.read_bytes(),before)
    def test_pause_resume_after_result_does_not_reopen_completed_practice(self):
        self.b=self.begin();r=self.submit();value=dict(answer='Value replaced',stage='solved_independently',details='Actual synthetic answer',hints=0,help=[])
        result=self.submit(packet=value,action='result',operation='result-a',revision=r['revision']);p=self.packet();p.pop('final_task');p['interactions']=[]
        paused=self.submit(packet=p,action='pause',operation='pause-after-result',revision=result['revision'])
        resumed=block.submit(self.project,session='synthetic',block_id='block-a',operation_id='resume-after-result',action='resume',packet={},expected_revision=paused['revision'],workspace_root=self.project)
        before=self.f.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'lifecycle'):self.submit(packet=value,action='result',operation='duplicate-new-id',revision=resumed['revision'])
        self.assertEqual(self.f.path.read_bytes(),before)
