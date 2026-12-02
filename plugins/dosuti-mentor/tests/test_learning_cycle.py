import json,sys,unittest,subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import test_shared_learner as fixtures
import learning_cycle as cycle
import learning_tools,learning_program,learning_intent,unit_learning,source_library,mentor_router,project_mentor


def sql_program():
    return dict(goal='Learn SQL from zero',level='beginner',basis='model_knowledge',modules=[dict(title='SQL foundations',lessons=[
        dict(id='sql-select',title='SELECT',goal='Read selected columns',criteria=['Write SELECT for a named column'],theory='SELECT chooses output columns.',example='SELECT name FROM users;',practice='Select name.',sources=[]),
        dict(id='sql-where',title='WHERE',goal='Filter rows',criteria=['Write a WHERE predicate'],theory='WHERE filters rows before projection.',example='SELECT name FROM users WHERE age >= 18;',practice='Select adult names.',sources=[])])])


class LearningCycle(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.SharedLearner();self.f.setUp();self.addCleanup(self.f.doCleanups);self.home=self.f.home
        self.project=self.f.base/'sql-project';self.project.mkdir()
    def begin(self,chat='session-a'):return cycle.connect(self.project,chat,self.home,workspace_root=self.project)
    def mode(self,value):
        p=self.begin()['policy'];return cycle.choose_mode(self.project,value,p,workspace_root=self.project,consent=True)
    def new(self,chat='session-a'):
        menu=self.begin(chat);return cycle.choose_course(self.project,chat,self.home,menu,choice='new',consent=True)
    def test_first_explicit_connection_is_pure_before_mode_and_course_choice(self):
        before={str(p):p.read_bytes() for p in self.f.base.rglob('*') if p.is_file()};r=self.begin()
        self.assertEqual(r['status'],'choose_mode');self.assertEqual(len(r['policy']['choices']),3)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.f.base.rglob('*') if p.is_file()})
        self.mode('primary');r=self.begin();self.assertEqual(r['status'],'choose_course');self.assertFalse(r['saved'])
    def test_off_never_initializes_onboarding_or_course(self):
        self.mode('off')
        with patch.object(learning_tools,'preferences',side_effect=AssertionError('unexpected preferences read')):
            self.assertEqual(self.begin()['status'],'off')
        with self.assertRaises(ValueError):self.new()
    def test_repeated_connection_keeps_mode_and_course(self):
        self.mode('primary');r=self.new();root=r['binding']['course_path'];before={str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        r=self.begin('session-b');self.assertEqual(r['binding']['course_path'],root);self.assertEqual(r['policy']['mode'],'primary')
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()})
    def test_new_course_local_questions_and_keep_change_general_preferences(self):
        self.f.complete();self.f.save(self.f.a,set=['communication_language=Русский'])
        self.mode('on-demand');r=self.new();self.assertEqual(r['preferences']['onboarding_pending'],['outcome','subject','self_assessment','constraints'])
        root=Path(r['binding']['course_path']);args=NS(course=root,profile='default',scope='profile',set=[],reset=False,onboarding=None,learner_home=self.home)
        file=self.f.base/'answers.json';file.write_text(json.dumps({'answers':dict(outcome=['topics'],subject='SQL',self_assessment='zero',constraints={'selected':['study_time'],'details':'SQL evenings'})}))
        # Use the same guarded adapter for course-local answers, keep and change.
        r=cycle.preferences(self.project,'session-a',self.home,r,answers_file=file,expected_revision=0,consent=True)
        self.assertEqual(r['preferences']['onboarding_mode'],'course_preferences')
        revision=r['preferences']['layers']['profile']['revision']
        r=cycle.preferences(self.project,'session-a',self.home,r,course_settings='keep',expected_revision=revision,consent=True)
        self.assertEqual(r['preferences']['effective']['communication_language'],'Русский')
        old_a=learning_tools.preferences(self.f.a)['onboarding_answers']
        revision=r['preferences']['layers']['profile']['revision']
        r=cycle.preferences(self.project,'session-a',self.home,r,updates=['communication_language=English'],expected_revision=revision,consent=True)
        self.assertEqual(r['preferences']['effective']['communication_language'],'English')
        self.assertEqual(learning_tools.preferences(self.f.a)['onboarding_answers'],old_a)
    def test_stale_policy_menu_refuses_course_write(self):
        self.mode('primary');menu=self.begin();self.mode('off');before={str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        with self.assertRaises(ValueError):cycle.choose_course(self.project,'session-a',self.home,menu,choice='new',consent=True)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()})
    def prepare_sql(self):
        self.assertEqual(self.begin()['status'],'choose_mode');self.mode('primary')
        import project_signal
        preview=project_signal.preview(self.project,self.home);receipt=project_signal.apply(self.project,self.home,preview,consent=True,cooperative=True)
        self.assertEqual(receipt['state'],'confirmed');selected=self.new();course=Path(selected['binding']['course_path'])
        answers=dict(outcome=['topics'],subject='SQL',self_assessment='zero',learning_format='step_by_step',assistant_role='teacher',check_frequency='each_block',explanation_detail='detailed',constraints={'selected':['study_time'],'details':'Evenings'})
        file=self.f.base/'answers.json';file.write_text(json.dumps({'answers':answers}))
        selected=cycle.preferences(self.project,'session-a',self.home,selected,answers_file=file,expected_revision=0,consent=True)
        self.assertEqual(selected['preferences']['onboarding_pending'],[])
        catalog=cycle.catalog(self.project,self.home);self.assertTrue(catalog['valid']);self.assertEqual(source_library.search()['status'],'not_configured')
        draft=self.f.base/'program.json';draft.write_text(json.dumps(sql_program()))
        args=NS(course=course,profile='default',session='session-a',reason='Learner explicitly requested SQL',expected_revision=0,expected_unit_revision=0,program_file=draft)
        proposed=learning_program.program(args);self.assertIsNone(proposed['plan']);self.assertEqual(proposed['proposal']['route_state'],'proposed')
        import study_units
        source=study_units.load(course)['units']['sql-select']['sources'][0]
        self.assertEqual(source['role'],'assistant');self.assertIn('model_knowledge',(course/source['snapshot']).read_text())
        not_accepted=cycle.continue_learning(self.project,'session-a',self.home,intent='next',explicit=True,workspace_root=self.project)
        self.assertEqual(not_accepted['status'],'selection_required')
        learning_intent.commit(NS(**(vars(args)|dict(expected_revision=proposed['revision']))),dict(accept_proposal=True))
        def write(unit,option,value,lesson=None,revision=None):
            args=NS(course=course,profile='default',session='session-a',unit_id=unit,lesson_id=lesson)
            current=unit_learning.learn_unit(args);p=self.f.base/'event.json';p.write_text(json.dumps(value))
            return unit_learning.learn_unit(NS(**(vars(args)|{option:p,'expected_revision':current['learning']['revision'] if revision is None else revision,'expected_unit_sha256':current['unit']['content_sha256']})))
        first=write('sql-select','lesson_context_file',dict(kind='new_topic',topic='SELECT',goal='Read selected columns',plan=['Explain','Example','Practice']))
        lesson=first['learning']['lesson_context']['event']['value']['id']
        write('sql-select','event_file',dict(stage='explained',details='Theory and example',question=None,answer=None,hints=0,criteria=[]),lesson)
        self.assertFalse(unit_learning.learn_unit(NS(course=course,profile='default',session='session-a',unit_id='sql-select',lesson_id=lesson))['learning']['all_criteria_demonstrated'])
        write('sql-select','practice_file',dict(action='task',id='select-task',question='Select name from users.',criteria=[1],rationale='Check first criterion'),lesson)
        write('sql-select','event_file',dict(stage='solved_independently',details='Checked actual answer',question='Select name from users.',answer='SELECT name FROM users;',hints=0,criteria=[1],task_id='select-task'),lesson)
        write('sql-select','lesson_state_file',dict(action='complete',checkpoint=dict(recap='SELECT demonstrated',next_step='WHERE',pending_question=None)),lesson)
        next_read=cycle.continue_learning(self.project,'session-a',self.home,intent='next',explicit=True,workspace_root=self.project)
        self.assertEqual(next_read['status'],'routed');self.assertEqual(next_read['handoff']['unit'],'sql-where')
        second=write('sql-where','lesson_context_file',dict(kind='new_topic',topic='WHERE',goal='Filter rows',plan=['Explain','Practice']))
        lesson2=second['learning']['lesson_context']['event']['value']['id'];question='Select adult names from users.'
        task=write('sql-where','practice_file',dict(action='task',id='where-task',question=question,criteria=[1],rationale='Check filter criterion'),lesson2)
        write('sql-where','lesson_state_file',dict(action='pause',checkpoint=dict(recap='WHERE explained',next_step='Answer saved task',pending_question=question)),lesson2)
        before=cycle.continue_learning(self.project,'session-a',self.home,intent='continue',explicit=True,workspace_root=self.project)
        return dict(course=str(course),lesson=lesson2,before=before,signal_state=receipt['state'],catalog_valid=catalog['valid'],basis='model_knowledge',proposal_explicitly_accepted=True)

    def test_sql_program_lessons_task_process_resume_answer_and_stale_session(self):
        import os
        env=dict(os.environ,PYTHONPATH=str(Path(cycle.__file__).parent),PYTHONDONTWRITEBYTECODE='1')
        process_a=subprocess.run([sys.executable,'-B',str(Path(__file__)), '--sql-prepare',str(self.project),str(self.home),str(self.f.base)],env=env,capture_output=True,text=True,timeout=20)
        self.assertEqual(process_a.returncode,0,process_a.stderr)
        prepared=json.loads(process_a.stdout);course=Path(prepared['course']);lesson2=prepared['lesson'];self.assertEqual(prepared['signal_state'],'confirmed')
        before_b=prepared['before']
        # Independent local process B, no memory of process A's task or lesson objects.
        worker=self.f.base/'session_b.py';worker.write_text("""import json,sys
from pathlib import Path
from types import SimpleNamespace as NS
import learning_cycle,unit_learning
project=Path(sys.argv[1]);home=Path(sys.argv[2]);r=learning_cycle.continue_learning(project,'session-b',home,intent='continue',explicit=True,workspace_root=project)
c=r['context'];t=c['pending_tasks'][0];assert t['question']=='Select adult names from users.'
args=NS(course=Path(c['binding']['course_path']),profile=c['binding']['profile'],session='session-b',unit_id=t['unit'],lesson_id=t['lesson_id'])
p=home/'resume-fixture.json';p.write_text(json.dumps(dict(action='resume')))
resumed=unit_learning.learn_unit(NS(**(vars(args)|dict(lesson_state_file=p,expected_revision=c['revisions']['journal'],expected_unit_sha256=t['unit_sha256']))))
p=home/'answer-fixture.json';p.write_text(json.dumps(dict(stage='solved_independently',details='Checked actual SQL answer',question=t['question'],answer='SELECT name FROM users WHERE age >= 18;',hints=0,criteria=[1],task_id=t['id'])))
result=unit_learning.learn_unit(NS(**(vars(args)|dict(event_file=p,expected_revision=resumed['learning']['revision'],expected_unit_sha256=t['unit_sha256']))))
print(json.dumps(dict(restored=r,after=result['learning']['revision'])))
""")
        import os
        env=dict(os.environ,PYTHONPATH=str(Path(cycle.__file__).parent),PYTHONDONTWRITEBYTECODE='1')
        child=subprocess.run([sys.executable,'-B',str(worker),str(self.project),str(self.home)],env=env,capture_output=True,text=True,timeout=15)
        self.assertEqual(child.returncode,0,child.stderr);restored=json.loads(child.stdout)
        self.assertEqual(restored['restored']['context']['current_lesson']['lesson_id'],lesson2)
        return_a=subprocess.run([sys.executable,'-B',cycle.__file__,'--action','continue','--project',str(self.project),'--workspace-root',str(self.project),'--home',str(self.home),'--chat','session-a','--intent','continue','--explicit'],env=env,capture_output=True,text=True,timeout=10)
        self.assertEqual(return_a.returncode,0,return_a.stderr);fresh=json.loads(return_a.stdout)
        self.assertGreater(fresh['context']['revisions']['journal'],before_b['context']['revisions']['journal']);self.assertEqual(fresh['context']['pending_tasks'],[]);self.assertEqual(fresh['context']['current_lesson']['status'],'active')
        old=before_b['context']['revisions']['journal']
        stale_file=self.f.base/'stale.json';stale_file.write_text(json.dumps(dict(action='resume')))
        with self.assertRaisesRegex(ValueError,'changed'):
            unit_learning.learn_unit(NS(course=course,profile='default',session='session-a',unit_id='sql-where',lesson_id=lesson2,lesson_state_file=stale_file,expected_revision=old,expected_unit_sha256=before_b['context']['unit_sha256']))


    def test_existing_course_general_preference_change_reaches_other_courses(self):
        self.f.complete();self.mode('primary');menu=self.begin()
        r=cycle.choose_course(self.project,'session-a',self.home,menu,choice='existing',course=self.f.a.course,consent=True)
        rev=r['preferences']['layers']['profile']['revision']
        r=cycle.preferences(self.project,'session-a',self.home,r,updates=['communication_language=English'],expected_revision=rev,consent=True)
        self.assertEqual(learning_tools.preferences(self.f.b)['effective']['communication_language'],'English')
    def test_change_only_selected_course_settings_without_repeating_known_answers(self):
        self.f.complete();self.mode('primary');r=self.new()
        file=self.f.base/'local.json';file.write_text(json.dumps({'answers':dict(outcome=['topics'],subject='SQL',self_assessment='zero',constraints={'selected':['free_pace'],'details':'SQL only'})}))
        r=cycle.preferences(self.project,'session-a',self.home,r,answers_file=file,expected_revision=0,consent=True)
        r=cycle.preferences(self.project,'session-a',self.home,r,course_settings='change',expected_revision=r['preferences']['layers']['profile']['revision'],consent=True)
        self.assertEqual(r['preferences']['onboarding_pending'],['learning_format','assistant_role','check_frequency','explanation_detail'])
        file.write_text(json.dumps({'answers':dict(learning_format='brief_then_practice',assistant_role='partner',check_frequency='end',explanation_detail='concise')}))
        r=cycle.preferences(self.project,'session-a',self.home,r,answers_file=file,updates=['style=partner'],expected_revision=r['preferences']['layers']['profile']['revision'],consent=True)
        self.assertEqual(r['preferences']['onboarding_pending'],[]);self.assertEqual(r['preferences']['effective']['style'],'partner')
        self.assertEqual(learning_tools.preferences(self.f.a)['effective']['style'],'teacher')


    def test_preview_input_fifo_is_refused_without_hanging(self):
        import os
        fifo=self.f.base/'preview.json';os.mkfifo(fifo)
        p=subprocess.run([sys.executable,'-B',cycle.__file__,'--action','choose-mode','--project',str(self.project),'--workspace-root',str(self.project),
              '--home',str(self.home),'--mode','primary','--accepted-file',str(fifo),'--consent'],capture_output=True,text=True,timeout=2)
        self.assertEqual(p.returncode,2);self.assertFalse((self.project/'.dosuti-mentor.json').exists())
        self.assertFalse(json.loads(p.stderr)['saved'])


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--sql-prepare':
        f=LearningCycle();f.project=Path(sys.argv[2]);f.home=Path(sys.argv[3]);f.f=NS(base=Path(sys.argv[4]))
        print(json.dumps(f.prepare_sql()))
    else:unittest.main()
