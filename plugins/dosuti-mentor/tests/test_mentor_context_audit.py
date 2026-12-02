"""Stage C audit regressions: authoritative selection and lesson-scoped pending work."""
import io,json,subprocess,sys,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import test_mentor_router as fixtures
import adaptive_learning,learning_segments,study_units,unit_learning,mentor_router


class MentorContextAudit(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MentorRouter();self.f.setUp();self.addCleanup(self.f.doCleanups)
    def write(self,option,value,*,name='maps',lesson=None):
        f=self.f;args=f.f.f.args(unit_id=name,session='audit-session',lesson_id=lesson)
        state=unit_learning.learn_unit(args);p=f.root.parent/'audit-input.json';p.write_text(json.dumps(value))
        return unit_learning.learn_unit(NS(**(vars(args)|{option:p,'expected_revision':state['learning']['revision'],
                                                       'expected_unit_sha256':state['unit']['content_sha256']})))
    def more_units(self,start=1,end=6):
        for i in range(start,end):
            name=f'extra-{i}';self.f.f.f.save(self.f.f.f.card(name))
            self.write('event_file',dict(stage='explained',details='Explained other topic',question=None,answer=None,hints=0,criteria=[]),name=name)
    def fresh_lifecycle(self):self.f.f.path.unlink()  # Remove only this disposable fixture's legacy checkpoint.
    def lesson(self):
        result=self.write('lesson_context_file',dict(kind='new_topic',topic='Maps',goal='Understand keys',plan=['Explain','Practice']))
        return result['learning']['lesson_context']['event']['value']['id']
    def task(self,identity,lesson=None):
        return self.write('practice_file',dict(action='task',id=identity,question='Count the keys.',criteria=[1],rationale='Practice'),lesson=lesson)
    def finish(self,lesson,action='complete'):
        return self.write('lesson_state_file',dict(action=action,checkpoint=dict(recap='Explicit learner choice',next_step='Choose next action',pending_question=None)),lesson=lesson)
    def test_existing_continuation_beyond_first_five_and_ten_units(self):
        self.more_units()
        for last in (5,10):
            if last==10:self.more_units(6,11)
            with self.subTest(more_recent_units=last):
                state=adaptive_learning.study_next(self.f.f.args(session='new-chat'))
                self.assertEqual(len(state['saved_units']),5);self.assertTrue(state['saved_units_truncated'])
                self.assertNotIn('maps',[r['unit'] for r in state['saved_units']]);self.assertEqual(state['returning']['stopped_at']['unit'],'maps')
                before=self.f.bytes();result=self.f.route();context=result['context']
                self.assertEqual(result['status'],'routed');self.assertEqual(context['current_lesson']['unit'],'maps')
                self.assertNotIn('saved_units',context);self.assertLess(len(json.dumps(context).encode()),8000)
                self.assertEqual(before,self.f.bytes())
    def test_completed_lesson_does_not_restore_its_unanswered_task(self):
        self.fresh_lifecycle();lesson=self.lesson();self.task('old-unanswered',lesson);self.finish(lesson)
        state=adaptive_learning.study_next(self.f.f.args(session='new-chat'))
        self.assertEqual(state['returning']['unfinished_tasks'],[]);self.assertEqual(state['returning']['continuation_count'],0)
        before=self.f.bytes();result=self.f.route('answer')
        self.assertEqual(result['context']['pending_tasks'],[]);self.assertIsNone(result['context']['current_lesson'])
        self.assertIsNone(result['workflow']);self.assertNotEqual(result['status'],'routed');self.assertEqual(before,self.f.bytes())
    def test_active_lesson_restores_only_current_unanswered_task(self):
        self.fresh_lifecycle();old=self.lesson();self.task('old',old);self.finish(old)
        active=self.lesson();self.task('active',active);before=self.f.bytes();result=self.f.route('answer')
        self.assertEqual(result['status'],'routed');self.assertEqual(result['handoff']['lesson_id'],active)
        self.assertEqual([x['id'] for x in result['context']['pending_tasks']],['active']);self.assertEqual(before,self.f.bytes())
    def test_paused_lesson_restores_pending_task_in_new_process(self):
        self.fresh_lifecycle();lesson=self.lesson();self.task('paused',lesson);self.finish(lesson,'pause');before=self.f.bytes()
        p=subprocess.run([sys.executable,'-B',mentor_router.__file__,'--project',str(self.f.project),'--workspace-root',str(self.f.project),
                          '--chat','different-session','--intent','continue'],capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr);result=json.loads(p.stdout)
        self.assertEqual(result['status'],'routed');self.assertEqual(result['context']['current_lesson']['status'],'paused')
        self.assertEqual(result['handoff']['lesson_id'],lesson);self.assertEqual(result['context']['pending_tasks'][0]['id'],'paused')
        self.assertEqual(before,self.f.bytes())
    def test_legacy_checkpoint_keeps_legacy_task_but_not_completed_lesson_task(self):
        # Keep the existing legacy checkpoint from setUp alongside a completed modern lesson.
        lesson=self.lesson();self.task('completed-lesson-task',lesson);self.finish(lesson);self.task('legacy-task')
        before=self.f.bytes();result=self.f.route('answer')
        self.assertEqual(result['status'],'routed');self.assertIsNone(result['context']['current_lesson']['lesson_id'])
        self.assertEqual([x['id'] for x in result['context']['pending_tasks']],['legacy-task']);self.assertEqual(before,self.f.bytes())
    def test_selected_source_change_at_addressed_validation_refuses(self):
        self.more_units();source=study_units.load(self.f.root)['units']['maps']['sources'][0]
        target=self.f.root/source['snapshot'];original=study_units.checked_units;entered=[]
        def changed(root,data,names=None,include_contexts=True):
            if names==['maps']:
                entered.append(True);target.chmod(0o600);target.write_text('Source changed at validation boundary')
            return original(root,data,names,include_contexts)
        with patch.object(study_units,'checked_units',side_effect=changed):result=self.f.route()
        self.assertEqual(entered,[True]);self.assertEqual(result['status'],'unavailable')
        self.assertFalse(result['saved']);self.assertIsNone(result['workflow'])
        self.assertEqual(target.read_text(),'Source changed at validation boundary')  # No automatic repair.
    def test_completed_task_results_and_history_are_preserved(self):
        self.fresh_lifecycle();lesson=self.lesson();self.task('answered',lesson)
        self.write('event_file',dict(stage='solved_independently',details='Actual answer checked',question='Count the keys.',
                  answer='Two keys',hints=0,criteria=[1],task_id='answered'),lesson=lesson);self.finish(lesson)
        before=self.f.bytes();result=self.f.route('knowledge')
        self.assertEqual(result['status'],'routed');self.assertEqual(result['context']['pending_tasks'],[])
        read=unit_learning.learn_unit(self.f.f.f.args(unit_id='maps',session='other',lesson_id=lesson))
        self.assertEqual(read['learning']['lesson_state']['status'],'completed')
        self.assertEqual(read['learning']['practice'][0]['last_attempt']['answer'],'Two keys');self.assertEqual(before,self.f.bytes())
    def test_recorded_legacy_learning_is_not_labelled_not_started(self):
        self.fresh_lifecycle()
        self.write('event_file',dict(stage='explained',details='Existing explanation',question=None,answer=None,hints=0,criteria=[]))
        before=self.f.bytes();result=self.f.route()
        self.assertEqual(result['status'],'routed');self.assertEqual(result['context']['current_lesson']['status'],'no_active_lesson')
        self.assertEqual(before,self.f.bytes())
    def test_outside_summary_validation_keeps_one_replay_and_one_text_read(self):
        self.more_units();source=study_units.load(self.f.root)['units']['maps']['sources'][0];target=self.f.root/source['snapshot']
        original_stream=learning_segments.event_stream;original_open=io.open;replays=[];opens=[]
        def stream(*a,**kw):replays.append(a[0]);return original_stream(*a,**kw)
        def opened(file,*a,**kw):
            if isinstance(file,(str,Path)) and Path(file)==target:opens.append(file)
            return original_open(file,*a,**kw)
        with patch.object(learning_segments,'event_stream',side_effect=stream),patch.object(io,'open',side_effect=opened):result=self.f.route()
        self.assertEqual(result['status'],'routed');self.assertEqual(replays,[self.f.f.path]);self.assertEqual(len(opens),1)
