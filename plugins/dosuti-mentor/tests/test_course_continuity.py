"""Project selection is shared; progress is read fresh, never copied between chats."""
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
import test_shared_learner
import learning_start
import connection


class CourseContinuity(unittest.TestCase):
    setUp = test_shared_learner.SharedLearner.setUp
    make_course = test_shared_learner.SharedLearner.make_course
    save = test_shared_learner.SharedLearner.save
    complete = test_shared_learner.SharedLearner.complete

    def select(self, project, chat, course, profile='default'):
        menu = learning_start.start(project, chat, self.home, profile=profile)
        return learning_start.start(project, chat, self.home, choice='existing', course=course,
                                    profile=profile, expected_revision=menu['revision'])

    def test_same_project_new_chat_restores_selected_course_without_onboarding(self):
        self.complete()
        project = self.base / 'java'; project.mkdir()
        self.select(project, 'chat-a', self.a.course)
        before = {str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        other = learning_start.start(project, 'chat-b', self.home)
        self.assertEqual(other['start_action'], 'continue')
        self.assertEqual(other['binding']['course_path'], str(self.a.course))
        self.assertTrue(other['continuation']['valid'])
        self.assertEqual(before, {str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()})

    def test_conflicting_project_courses_require_explicit_choice_for_new_chat(self):
        self.complete()
        project = self.base / 'ambiguous'; project.mkdir()
        self.select(project, 'a', self.a.course)
        self.select(project, 'b', self.b.course)
        self.assertEqual(learning_start.start(project, 'c', self.home)['start_action'], 'choose_course')
        self.assertEqual(learning_start.start(project, 'a', self.home)['binding']['course_path'], str(self.a.course))
        self.assertEqual(learning_start.start(project, 'b', self.home)['binding']['course_path'], str(self.b.course))

    def test_different_project_and_learner_do_not_inherit_course(self):
        self.complete()
        project = self.base / 'one'; project.mkdir()
        self.select(project, 'a', self.a.course)
        second = self.base / 'two'; second.mkdir()
        self.assertEqual(learning_start.start(second, 'b', self.home)['start_action'], 'choose_course')
        self.assertNotEqual(learning_start.start(project, 'c', self.home, profile='other')['binding'],
                            learning_start.start(project, 'a', self.home)['binding'])

    def test_corrupt_progress_reports_error_and_preserves_bytes(self):
        self.complete()
        project = self.base / 'broken'; project.mkdir()
        self.select(project, 'a', self.a.course)
        journal = self.a.course / 'learners/default/unit-learning.json'
        journal.write_text('[')
        state = learning_start.start(project, 'b', self.home)
        self.assertEqual(state['start_action'], 'continue')
        self.assertFalse(state['continuation']['valid'])
        self.assertTrue(state['continuation']['reason'])
        self.assertEqual(journal.read_text(), '[')

    def test_old_100_binding_remains_readable_without_guessing_other_chat(self):
        self.complete()
        project = self.base / 'legacy'; project.mkdir()
        connection.dispatch(NS(project=project, action='connect', scope='project',
            course=self.a.course, profile='default', expected_revision=0))
        before = (project / '.dosuti-mentor.json').read_bytes()
        for chat in ('a','b'):
            self.assertEqual(learning_start.start(project,chat,self.home)['binding']['course_path'], str(self.a.course))
        self.assertEqual((project / '.dosuti-mentor.json').read_bytes(), before)

    def test_java_backend_a_b_a_restores_tasks_pause_and_rejects_stale_write(self):
        import learning_program
        import learning_intent
        import unit_learning
        from test_learning_program import LearningProgram
        import os
        import subprocess
        import sys
        import course as cli
        self.complete()
        project=self.base/'backend';project.mkdir()
        self.select(project,'chat-a',self.a.course)
        args=NS(course=self.a.course,profile='default',session='chat-a',reason='Learner chose Java Backend',
                expected_revision=0,expected_unit_revision=0)
        draft=LearningProgram.draft(self)
        file=self.base/'program.json';file.write_text(json.dumps(draft))
        proposed=learning_program.program(NS(**(vars(args)|dict(program_file=file))))
        learning_intent.commit(NS(**(vars(args)|dict(expected_revision=proposed['revision']))),dict(accept_proposal=True))
        unit='java-variables';lesson=None
        def read(session='chat-a'):
            return unit_learning.learn_unit(NS(course=self.a.course,profile='default',session=session,unit_id=unit,lesson_id=lesson))
        def write(option,value,session='chat-a',revision=None):
            current=read(session);file=self.base/'event.json';file.write_text(json.dumps(value))
            return unit_learning.learn_unit(NS(course=self.a.course,profile='default',session=session,unit_id=unit,lesson_id=lesson,
                **{option:file},expected_revision=current['learning']['revision'] if revision is None else revision,
                expected_unit_sha256=current['unit']['content_sha256']))
        initial=write('lesson_context_file',dict(kind='new_topic',topic='Java variables',goal=draft['modules'][0]['lessons'][0]['goal'],
                    plan=['Short theory','One example','One independent exercise']))
        lesson=initial['learning']['lesson_context']['event']['value']['id']
        write('event_file',dict(stage='explained',details='Theory and example shown',question=None,answer=None,hints=0,criteria=[]))
        self.assertFalse(read()['learning']['all_criteria_demonstrated'])
        question='Declare a Java int port equal to 8080.'
        write('practice_file',dict(action='task',id='first',question=question,criteria=[1],rationale='Check the lesson criterion'))
        write('event_file',dict(stage='solved_independently',details='Actual learner answer checked',question=question,
                    answer='int port = 8080;',hints=0,criteria=[1],task_id='first'))
        write('practice_file',dict(action='task',id='second',question='Change the port to 9090.',criteria=[1],rationale='Apply the same concept'))
        checkpoint=dict(recap='Declared port independently; reassignment remains',next_step='Complete second task',pending_question='Change the port to 9090.')
        write('lesson_state_file',dict(action='pause',checkpoint=checkpoint))
        # A separate interpreter represents chat B; no in-memory conversation is shared.
        process=subprocess.run([sys.executable,'-B',learning_start.__file__,'--project',str(project),'--chat','chat-b','--home',str(self.home)],
            capture_output=True,text=True,timeout=30,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(process.returncode,0,process.stderr)
        other=json.loads(process.stdout)
        self.assertEqual(other['binding']['course_path'],str(self.a.course))
        context=other['continuation']
        self.assertEqual(context['continuations'][0]['lesson_id'],lesson)
        self.assertEqual(context['continuations'][0]['status'],'paused')
        self.assertEqual(context['continuations'][0]['checkpoint']['next_step'],'Complete second task')
        tasks={t['id']:t for t in context['saved_units'][0]['practice']}
        self.assertEqual(tasks['first']['next_action'],'choose_next_or_pause')
        self.assertIsNone(tasks['second']['last_attempt'])
        stale=read('chat-a')['learning']['revision']
        write('lesson_state_file',dict(action='resume'),session='chat-b')
        write('event_file',dict(stage='solved_independently',details='Reassignment answer checked',question='Change the port to 9090.',
                    answer='port = 9090;',hints=0,criteria=[1],task_id='second'),session='chat-b')
        before={str(p):p.read_bytes() for p in self.a.course.rglob('*') if p.is_file()}
        with self.assertRaisesRegex(ValueError,'changed'):
            write('checkpoint_file',checkpoint,revision=stale)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.a.course.rglob('*') if p.is_file()})
        returned=learning_start.start(project,'chat-a',self.home)['continuation']
        self.assertGreater(returned['journal_revision'],context['journal_revision'])
        tasks={t['id']:t for t in returned['saved_units'][0]['practice']}
        self.assertEqual(tasks['second']['last_attempt']['answer'],'port = 9090;')
        write('review_file',dict(choice='skip',criteria=[1],until=None,reason='Learner explicitly skips review today'))
        self.assertEqual(read()['learning']['practice'][0]['last_attempt']['stage'],'solved_independently')
        self.assertEqual(learning_start.start(project,'chat-b',self.home)['start_action'],'continue')

    def test_legacy_checkpoint_from_other_chat_is_restored_without_rewriting(self):
        import test_unit_learning
        import adaptive_learning
        f=test_unit_learning.UnitLearning();f.setUp();self.addCleanup(f.tearDown)
        f.save(dict(recap='Already discussed maps',next_step='Try a second map',pending_question='How many keys?'),checkpoint=True,session='a')
        before=f.path.read_bytes()
        state=adaptive_learning.study_next(f.args(session='b'))
        self.assertEqual(state['continuations'][0]['checkpoint']['event']['session'],'a')
        self.assertEqual(state['continuations'][0]['checkpoint']['event']['value']['next_step'],'Try a second map')
        self.assertEqual(f.path.read_bytes(),before)

    def test_two_learners_share_sources_but_never_tasks_answers_or_checkpoint(self):
        import test_unit_learning
        import unit_learning
        import adaptive_learning
        f=test_unit_learning.UnitLearning();f.setUp();self.addCleanup(f.tearDown)
        f.save()
        f.save(dict(recap='Learner A answer',next_step='A next task',pending_question=None),checkpoint=True,session='a')
        root=f.args().course
        before={str(p):p.read_bytes() for p in root.rglob('*') if p.is_file()}
        other=unit_learning.learn_unit(f.args(profile='second-person',session='b'))
        self.assertEqual(other['learning']['attempt_count'],0)
        self.assertFalse(other['learning']['all_criteria_demonstrated'])
        self.assertEqual(other['learning']['practice'],[])
        self.assertIsNone(other['learning']['checkpoint']['event'])
        self.assertEqual(adaptive_learning.study_next(f.args(profile='second-person',session='b'))['continuations'],[])
        self.assertEqual(before,{str(p):p.read_bytes() for p in root.rglob('*') if p.is_file()})
        self.assertTrue(f.read()['learning']['all_criteria_demonstrated'])
