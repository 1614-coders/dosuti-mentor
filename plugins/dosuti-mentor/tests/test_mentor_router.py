"""Local semantic routing contract; no live Codex/model acceptance is implied."""
import hashlib,json,os,subprocess,sys
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import test_unit_learning
import connection,project_mentor,unit_learning
import mentor_context,mentor_router


class MentorRouter(unittest.TestCase):
    def setUp(self):
        self.f=test_unit_learning.UnitLearning();self.f.setUp();self.addCleanup(self.f.tearDown)
        self.root=self.f.f.f.path;self.project=self.root.parent/'mentor-project';self.project.mkdir()
        self.mode('primary')
        connection.dispatch(NS(project=self.project,action='connect',scope='project',course=self.root,profile='default',expected_revision=0))
        self.f.save(dict(recap='Maps explained',next_step='Try keys',pending_question='How many keys?'),checkpoint=True)
    def mode(self,value):
        p=project_mentor.probe(self.project,workspace_root=self.project)
        return project_mentor.set_mode(self.project,value,workspace_root=self.project,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)
    def route(self,intent='continue',**kw):
        return mentor_router.route(self.project,workspace_root=self.project,chat='new-chat',intent=intent,**kw)
    def bytes(self):return {str(p):p.read_bytes() for p in self.root.parent.rglob('*') if p.is_file()}
    def task(self):
        state=self.f.read();p=self.root.parent/'task.json';p.write_text(json.dumps(dict(action='task',id='pending',question='Count the keys.',criteria=[1],rationale='Practice maps')))
        return unit_learning.learn_unit(self.f.args(practice_file=p,expected_revision=state['learning']['revision'],expected_unit_sha256=state['unit']['content_sha256'],session='a'))
    def test_context_is_compact_fresh_and_read_only(self):
        before=self.bytes();r=self.route();c=r['context']
        self.assertEqual(r['status'],'routed');self.assertEqual(r['workflow'],'teach-unit')
        self.assertEqual(c['binding']['course_path'],str(self.root));self.assertEqual(c['revisions']['journal'],1)
        self.assertEqual(c['current_lesson']['unit'],'maps');self.assertTrue(c['sources']);self.assertIn('effective',c['preferences'])
        self.assertNotIn('events',c);self.assertEqual(self.bytes(),before);self.assertFalse(r['saved'])
    def test_seven_actions_select_existing_workflow(self):
        for intent in ('continue','next','explain','practice','review','knowledge','pause'):
            with self.subTest(intent=intent):
                r=self.route(intent);self.assertEqual(r['status'],'routed');self.assertIn(r['workflow'],('teach-unit','review-learning'))
                self.assertEqual(r['intent'],intent);self.assertFalse(r['saved']);self.assertTrue(r['write_contract']['fresh_revision_required'])
    def test_semantic_paraphrase_and_short_reply_contract(self):
        # Intent labels are the model's semantic input. This does not run an LLM.
        cases=[('Давай вернёмся к занятиям','continue'),('Пойдём дальше по курсу','next'),('Можно поподробнее?','explain'),('Хочу порешать','practice'),('Посмотри мой ответ','review'),('Что уже умею?','knowledge'),('До завтра','pause')]
        for utterance,intent in cases:
            with self.subTest(utterance=utterance):self.assertEqual(self.route(intent)['intent'],intent)
        self.assertEqual(self.route('acknowledge')['status'],'clarification_required')
        self.task();self.assertEqual(self.route('answer')['workflow'],'teach-unit')
    def test_ambiguous_intent_does_not_read_learning_data(self):
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(self.route('ambiguous')['status'],'clarification_required')
    def test_smalltalk_and_work_do_not_read_learning_data(self):
        for intent in ('smalltalk','work'):
            with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
                self.assertEqual(self.route(intent)['status'],'noop')
    def test_off_blocks_even_explicit_without_learning_reads(self):
        self.mode('off')
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(self.route(explicit=True)['status'],'disabled')
    def test_on_demand_requires_explicit_request(self):
        self.mode('on-demand')
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(self.route()['status'],'noop')
        self.assertEqual(self.route(explicit=True)['status'],'routed')
    def test_unconfigured_only_offers_choice_on_explicit_connect(self):
        p=self.root.parent/'unconfigured';p.mkdir()
        for explicit,status in ((False,'noop'),(True,'choose_mode')):
            with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
                r=mentor_router.route(p,workspace_root=p,intent='continue',explicit=explicit)
            self.assertEqual(r['status'],status)
        self.assertFalse((p/'.dosuti-mentor.json').exists())
    def test_recursion_stops_before_reading(self):
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(self.route(chain=['mentor-router'])['status'],'recursion_blocked')
    def test_pending_task_saved_before_route_and_restored(self):
        self.task();before=self.bytes();r=self.route('review');tasks=r['context']['pending_tasks']
        self.assertEqual(tasks[0]['id'],'pending');self.assertEqual(tasks[0]['question'],'Count the keys.')
        self.assertEqual(self.bytes(),before);self.assertFalse(r['saved'])
    def test_acknowledgement_is_not_a_mastery_event(self):
        before=self.bytes();r=self.route('acknowledge');self.assertEqual(r['status'],'clarification_required');self.assertEqual(self.bytes(),before)
    def test_another_session_change_is_seen_and_stale_writer_rejected(self):
        first=self.route()['context'];self.f.save(dict(recap='Changed',next_step='New task',pending_question='New question?'),checkpoint=True,session='b')
        second=self.route()['context'];self.assertGreater(second['revisions']['journal'],first['revisions']['journal'])
        before={str(p):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with self.assertRaisesRegex(ValueError,'changed'):
            self.f.save(checkpoint=True,value=dict(recap='stale',next_step='stale',pending_question=None),revision=first['revisions']['journal'])
        self.assertEqual({str(p):p.read_bytes() for p in self.root.rglob('*') if p.is_file()},before)
    def test_new_process_recovers_context(self):
        self.task();before=self.bytes()
        p=subprocess.run([sys.executable,'-B',mentor_router.__file__,'--project',str(self.project),'--workspace-root',str(self.project),'--chat','other-chat','--intent','continue'],capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr);r=json.loads(p.stdout);self.assertEqual(r['context']['pending_tasks'][0]['id'],'pending');self.assertEqual(self.bytes(),before)
    def test_missing_and_corrupt_journal_never_report_success(self):
        self.f.path.write_text('[]');before=self.bytes();r=self.route();self.assertEqual(r['status'],'unavailable');self.assertTrue(r['context']['diagnostic']);self.assertEqual(self.bytes(),before)
        (self.root/'course.json').unlink();r=self.route();self.assertEqual(r['status'],'unavailable')
    def test_corrupt_structure_and_unknown_intent_are_diagnostic(self):
        self.f.path.write_text(json.dumps({'schema':'unit_learning_v2','revision':1,'events':{}}));self.assertEqual(self.route()['status'],'unavailable')
        with self.assertRaisesRegex(ValueError,'intent'):self.route('guess')
    def test_no_fake_default_chat_or_cross_profile(self):
        state=connection.status(self.project)
        connection.dispatch(NS(project=self.project,action='disconnect',scope='project',expected_revision=state['revision']))
        connection.dispatch(NS(project=self.project,action='connect',scope='chat',chat='only-chat',course=self.root,profile='other',expected_revision=state['revision']+1))
        r=self.route();self.assertEqual(r['status'],'selection_required')
        r=mentor_router.route(self.project,workspace_root=self.project,intent='continue');self.assertEqual(r['status'],'selection_required')
    def test_one_replay_per_context(self):
        import learning_segments
        original=learning_segments.event_stream;calls=[]
        def stream(*a,**kw):calls.append(a[0]);return original(*a,**kw)
        with patch.object(learning_segments,'event_stream',side_effect=stream):r=self.route()
        self.assertEqual(r['status'],'routed');self.assertEqual(calls,[self.f.path])
    def test_source_tampering_blocks_route_without_repair(self):
        import study_units
        source=study_units.load(self.root)['units']['maps']['sources'][0]
        p=self.root/source['snapshot'];p.chmod(0o600);p.write_text('altered');before=self.bytes()
        r=self.route();self.assertIn(r['status'],('unavailable','selection_required'));self.assertEqual(self.bytes(),before)
    def test_legacy_connection_key_remains_readable(self):
        p=self.project/'.dosuti-mentor.json';data=json.loads(p.read_text());data[connection.LEGACY_KEY]=data.pop(connection.KEY);p.write_text(json.dumps(data))
        before=self.bytes();self.assertEqual(self.route()['status'],'routed');self.assertEqual(self.bytes(),before)
    def test_context_does_not_scan_inventory_or_read_skill_files(self):
        import course_catalog
        with patch.object(course_catalog,'list_courses',side_effect=AssertionError('inventory scan')):
            self.assertEqual(self.route()['status'],'routed')
    def test_primary_local_route_is_not_live_integration_pass(self):
        r=self.route();self.assertFalse(r['policy']['integration_ready']);self.assertEqual(r['integration'],'not_verified')
    def test_public_context_has_the_same_mode_gate(self):
        self.mode('off')
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(mentor_context.get(self.project,workspace_root=self.project)['status'],'disabled')
    def test_stale_or_corrupt_unrecognized_marker_is_ignored(self):
        p=self.project/'.mentor-context.json'
        for value in ('[',json.dumps({'journal_revision':99999,'task':'invented'})):
            p.write_text(value);before=self.bytes();r=self.route();self.assertEqual(r['context']['revisions']['journal'],1);self.assertEqual(self.bytes(),before)
    def test_policy_change_during_read_rejects_context(self):
        import adaptive_learning
        original=adaptive_learning._study_next
        def changed(args):
            value=original(args);self.mode('off');return value
        with patch.object(adaptive_learning,'_study_next',side_effect=changed):
            r=self.route();self.assertEqual(r['status'],'unavailable');self.assertIn('changed',r['diagnostic'])
    def test_two_independent_project_bindings_do_not_leak(self):
        import test_shared_learner
        other=test_shared_learner.SharedLearner();other.setUp();self.addCleanup(other.doCleanups)
        state=connection.status(self.project)
        connection.dispatch(NS(project=self.project,action='connect',scope='chat',chat='second-course',course=other.a.course,profile='default',expected_revision=state['revision']))
        r=self.route();self.assertEqual(r['context']['binding']['course_path'],str(self.root))
        r=mentor_router.route(self.project,workspace_root=self.project,chat='second-course',intent='continue')
        self.assertEqual(r['context']['binding']['course_path'],str(other.a.course));self.assertFalse(r['saved'])
    def test_new_profile_never_inherits_pending_task(self):
        self.task();state=connection.status(self.project)
        connection.dispatch(NS(project=self.project,action='connect',scope='chat',chat='other',course=self.root,profile='someone-else',expected_revision=state['revision']))
        r=mentor_router.route(self.project,workspace_root=self.project,chat='other',intent='continue')
        self.assertEqual(r['context']['revisions']['journal'],0);self.assertEqual(r['context']['pending_tasks'],[])
    def test_missing_journal_is_empty_not_auto_repaired(self):
        self.f.path.unlink();before=self.bytes();r=self.route();self.assertEqual(r['context']['revisions']['journal'],0);self.assertEqual(self.bytes(),before)
    def test_several_continuations_require_choice(self):
        self.f.save(dict(recap='Another stopped point',next_step='Other exercise',pending_question='Other?'),checkpoint=True,session='b')
        before=self.bytes();r=self.route();self.assertEqual(r['status'],'selection_required');self.assertIsNone(r['workflow']);self.assertEqual(self.bytes(),before)
    def test_semantic_skill_has_paraphrases_and_no_claim_of_host_enforcement(self):
        p=Path(mentor_router.__file__).parents[1]/'skills/mentor-router/SKILL.md';s=p.read_text()
        for term in ('вернёмся к занятиям','Можно', 'acknowledge','ambiguous','chain','saved'):
            # Natural-language contract is inspected, not presented as live model evaluation.
            if term=='Можно':self.assertIn('можно поподробнее',s)
            elif term=='saved':self.assertIn('Receipt',s)
            else:self.assertIn(term,s)
        self.assertIn('не доказательство',s)
    def test_bounded_blocked_summary_is_not_proof_of_valid_sources(self):
        import adaptive_learning
        original=adaptive_learning._study_next
        def hidden(args):
            value=original(args);value['saved_units']=[];value['blocked']=[];return value
        with patch.object(adaptive_learning,'_study_next',side_effect=hidden):
            self.assertEqual(self.route()['status'],'unavailable')
    def test_off_in_new_process_does_not_import_learning_engine(self):
        self.mode('off')
        code="import sys;from pathlib import Path;import mentor_router;r=mentor_router.route(Path(sys.argv[1]),workspace_root=Path(sys.argv[1]),intent='continue');assert r['status']=='disabled';assert 'adaptive_learning' not in sys.modules"
        env=dict(os.environ,PYTHONPATH=str(Path(mentor_router.__file__).parent),PYTHONDONTWRITEBYTECODE='1')
        p=subprocess.run([sys.executable,'-B','-c',code,str(self.project)],capture_output=True,text=True,timeout=10,env=env)
        self.assertEqual(p.returncode,0,p.stderr)
    def test_project_copy_cannot_inherit_identity_or_read_learning(self):
        import shutil
        p=self.root.parent/'copy';p.mkdir();shutil.copy2(self.project/'.dosuti-mentor.json',p/'.dosuti-mentor.json')
        with patch.object(mentor_context,'learning',side_effect=AssertionError('unexpected learning read')):
            self.assertEqual(mentor_router.route(p,workspace_root=p,intent='continue')['status'],'selection_required')
    def test_legacy_managed_home_context_key_is_read_without_adoption(self):
        from test_course_continuity import CourseContinuity
        f=CourseContinuity();f.setUp();self.addCleanup(f.doCleanups);f.complete()
        p=f.base/'legacy-project';p.mkdir();f.select(p,'chat-a',f.a.course)
        state=project_mentor.probe(p,workspace_root=p)
        project_mentor.set_mode(p,'primary',workspace_root=p,expected_revision=state['revision'],expected_sha256=state['settings_sha256'],expected_directory=state['directory'],consent=True)
        before={str(x):x.read_bytes() for x in f.base.rglob('*') if x.is_file()}
        r=mentor_router.route(p,workspace_root=p,chat='chat-b',home=f.home,intent='continue')
        self.assertEqual(r['context']['binding']['course_path'],str(f.a.course));self.assertEqual({str(x):x.read_bytes() for x in f.base.rglob('*') if x.is_file()},before)
    def test_knowledge_does_not_require_selecting_a_current_lesson(self):
        self.f.f.save(self.f.f.card('lists'));self.f.path.unlink()
        self.assertEqual(self.route()['status'],'selection_required')
        r=self.route('knowledge');self.assertEqual(r['status'],'routed')
        self.assertEqual(r['workflow'],'review-learning');self.assertIsNone(r['context']['current_lesson'])
        self.assertIn('knowledge',r['context'])
