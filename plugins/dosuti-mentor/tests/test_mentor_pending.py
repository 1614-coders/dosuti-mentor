"""Pending work is a journal projection, independent of active lesson selection."""
import json,subprocess,sys,unittest
from unittest.mock import patch
import test_mentor_context_audit as fixtures
import learning_segments,study_units,unit_learning,mentor_router


class MentorPending(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.MentorContextAudit();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.f=self.fixture.f;self.fixture.fresh_lifecycle()
    def pending(self,intent='answer'):
        before=self.f.bytes();result=self.f.route(intent);self.assertEqual(before,self.f.bytes())
        self.assertFalse(result['saved']);return result,result['context'].get('pending_tasks',[])
    def complete_modern(self):
        lesson=self.fixture.lesson();self.fixture.task('completed-modern',lesson);self.fixture.finish(lesson);return lesson
    def attempt(self,identity,stage='solved_independently',lesson=None):
        return self.fixture.write('event_file',dict(stage=stage,details='Actual learner answer checked',question='Count the keys.',
                                  answer='Two keys' if stage=='solved_independently' else 'Wrong answer',hints=0,criteria=[1],task_id=identity),lesson=lesson)
    def test_legacy_task_without_checkpoint_remains_visible(self):
        self.fixture.task('legacy');result,tasks=self.pending()
        self.assertEqual([x['id'] for x in tasks],['legacy']);self.assertEqual(tasks[0]['unit'],'maps')
        self.assertIsNone(tasks[0].get('lesson_id'));self.assertEqual(tasks[0]['unit_sha256'],result['context']['unit_sha256'])
    def test_legacy_before_completed_modern_without_checkpoint(self):
        self.fixture.task('legacy-unanswered');lesson=self.complete_modern();result,tasks=self.pending()
        self.assertEqual([x['id'] for x in tasks],['legacy-unanswered']);self.assertEqual(tasks[0]['unit'],'maps')
        self.assertEqual(tasks[0]['question'],'Count the keys.');self.assertIsNone(tasks[0].get('lesson_id'))
        self.assertIsNone(result['context']['current_lesson']);self.assertEqual(result['status'],'selection_required')
        self.assertEqual(result['context']['pending_task_count'],1)
    def test_legacy_after_completed_modern_without_checkpoint(self):
        self.complete_modern();self.fixture.task('legacy-later');result,tasks=self.pending()
        self.assertEqual([x['id'] for x in tasks],['legacy-later']);self.assertEqual(tasks[0]['unit'],'maps')
        self.assertIsNone(result['context']['current_lesson'])
    def test_tasks_keep_their_own_attempt_state(self):
        self.fixture.task('unanswered');self.fixture.task('answered');self.attempt('answered')
        self.fixture.task('retry');self.attempt('retry','needs_review');self.complete_modern()
        result,tasks=self.pending();by_id={x['id']:x for x in tasks}
        self.assertEqual(set(by_id),{'unanswered','retry'});self.assertIsNone(by_id['unanswered']['last_attempt'])
        self.assertEqual(by_id['retry']['last_attempt']['stage'],'needs_review')
        self.assertEqual(by_id['retry']['next_action'],'explain_error_then_retry');self.assertEqual(result['context']['pending_task_count'],2)
    def test_legacy_and_active_paused_completed_modern_have_separate_membership(self):
        self.fixture.task('legacy');lesson=self.fixture.lesson();self.fixture.task('modern',lesson)
        for status in ('active','paused','completed'):
            if status=='paused':self.fixture.finish(lesson,'pause')
            elif status=='completed':self.fixture.finish(lesson)
            with self.subTest(status=status):
                result,tasks=self.pending();by_id={x['id']:x for x in tasks}
                self.assertIn('legacy',by_id);self.assertIsNone(by_id['legacy'].get('lesson_id'))
                if status=='completed':self.assertEqual(set(by_id),{'legacy'});self.assertIsNone(result['context']['current_lesson'])
                else:
                    self.assertEqual(set(by_id),{'legacy','modern'});self.assertEqual(by_id['modern']['lesson_id'],lesson)
                    self.assertEqual(result['context']['current_lesson']['status'],status)
    def test_task_from_old_unit_version_is_not_current(self):
        self.fixture.task('old-version');before_revision=unit_learning.load(self.f.f.path,compact=True)['revision']
        self.f.f.f.save(self.f.f.f.card(title='Maps revised'))
        result,tasks=self.pending();self.assertEqual(tasks,[])
        self.assertEqual(unit_learning.load(self.f.f.path,compact=True)['revision'],before_revision)
    def test_task_with_changed_source_is_not_offered(self):
        self.fixture.task('broken-source');self.complete_modern()
        source=study_units.load(self.f.root)['units']['maps']['sources'][0];path=self.f.root/source['snapshot']
        path.chmod(0o600);path.write_text('Source changed');result,tasks=self.pending()
        self.assertEqual(tasks,[]);self.assertNotEqual(result['status'],'routed');self.assertEqual(path.read_text(),'Source changed')
    def test_pending_across_units_keeps_unit_hash_and_no_invented_lesson(self):
        self.fixture.task('maps-task');self.f.f.f.save(self.f.f.f.card('lists'))
        self.fixture.write('practice_file',dict(action='task',id='lists-task',question='Name a list.',criteria=[1],rationale='Practice'),name='lists')
        self.complete_modern();result,tasks=self.pending();by_unit={x['unit']:x for x in tasks}
        self.assertEqual(set(by_unit),{'maps','lists'});registry=study_units.load(self.f.root)
        for name,task in by_unit.items():
            self.assertEqual(task['unit_sha256'],registry['units'][name]['content_sha256']);self.assertIsNone(task.get('lesson_id'))
        self.assertIsNone(result['context']['current_lesson']);self.assertEqual(result['status'],'selection_required')
    def test_display_bound_does_not_change_total_pending_count(self):
        for i in range(8):self.fixture.task('task-'+str(i))
        self.complete_modern();result,tasks=self.pending()
        self.assertEqual(len(tasks),5);self.assertEqual(result['context']['pending_task_count'],8)
        self.assertEqual([x['id'] for x in tasks],['task-'+str(i) for i in range(5)])
    def test_one_replay_and_new_process_restore_legacy_without_checkpoint(self):
        self.fixture.task('legacy');self.complete_modern();calls=[];original=learning_segments.event_stream
        def stream(*a,**kw):calls.append(a[0]);return original(*a,**kw)
        with patch.object(learning_segments,'event_stream',side_effect=stream):result,tasks=self.pending()
        self.assertEqual([x['id'] for x in tasks],['legacy']);self.assertEqual(calls,[self.f.f.path])
        before=self.f.bytes();p=subprocess.run([sys.executable,'-B',mentor_router.__file__,'--project',str(self.f.project),'--workspace-root',str(self.f.project),
              '--chat','different-session','--intent','continue'],capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr);other=json.loads(p.stdout)
        self.assertEqual([x['id'] for x in other['context']['pending_tasks']],['legacy']);self.assertEqual(before,self.f.bytes())
    def test_completed_attempt_history_is_not_removed(self):
        self.fixture.task('legacy-done');self.attempt('legacy-done');self.fixture.task('legacy-pending')
        lesson=self.fixture.lesson();self.fixture.task('modern-done',lesson);self.attempt('modern-done',lesson=lesson);self.fixture.finish(lesson)
        result,tasks=self.pending();self.assertEqual([x['id'] for x in tasks],['legacy-pending'])
        journal=unit_learning.load(self.f.f.path,compact=True)
        self.assertEqual(journal['_lesson_states'][lesson]['status'],'completed')
        attempts={key[2]:t['last_attempt'] for key,t in journal['_practice_tasks'].items()}
        self.assertEqual(attempts['legacy-done']['answer'],'Two keys');self.assertEqual(attempts['modern-done']['answer'],'Two keys')
