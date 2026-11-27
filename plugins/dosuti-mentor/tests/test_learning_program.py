"""A program is proposed from explicit input, never accepted by merely writing it."""
import copy
import json
from types import SimpleNamespace as NS
import unittest
import test_study_units
import learning_intent
import study_units


class LearningProgram(unittest.TestCase):
    def setUp(self):
        self.f=test_study_units.StudyUnits();self.f.setUp();self.addCleanup(self.f.tearDown)
        self.root=self.f.f.path
        self.args=self.f.args(profile='default',session='a',reason='Discussed Java Backend',expected_revision=0,
                              expected_unit_revision=0)

    def draft(self):
        return dict(goal='Build Java Backend services',level='beginner',basis='model_knowledge',modules=[
            dict(title='Java foundations',lessons=[dict(id='java-variables',title='Variables',
                goal='Declare and change a variable',criteria=['Predict a new variable value'],
                theory='A variable stores a typed value.',example='int port = 8080;',
                practice='Declare a variable for a server port.',sources=[])])])

    def propose(self,value=None,**options):
        import learning_program
        p=self.f.f.directory/'program.json';p.write_text(json.dumps(value or self.draft()))
        return learning_program.program(NS(**(vars(self.args)|options|dict(program_file=p))))

    def test_model_program_is_saved_proposed_then_explicitly_accepted(self):
        result=self.propose()
        self.assertIsNone(result['plan'])
        self.assertEqual(result['proposal']['curriculum']['level'],'beginner')
        self.assertEqual(result['proposal']['route_state'],'proposed')
        row=study_units.unit(self.f.args(unit_id='java-variables'))['unit']
        self.assertEqual(row['sources'][0]['role'],'assistant')
        self.assertIn('model_knowledge',row['source_contexts'][0]['text'])
        self.assertIn('Practice',row['source_contexts'][0]['text'])
        self.assertEqual(row['mastery'],'not_assessed')
        learning_intent.commit(NS(**(vars(self.args)|dict(expected_revision=result['revision']))),dict(accept_proposal=True))
        plan=learning_intent.view(self.args)['plan']
        self.assertEqual(plan['curriculum']['modules'][0]['lessons'][0]['id'],'java-variables')
        self.assertNotIn('java-variables',learning_intent.view(self.args)['learning_progress']['demonstrated_units'])

    def test_material_based_program_preserves_actual_sources(self):
        draft=self.draft();draft['basis']='provided_materials'
        draft['modules'][0]['lessons'][0]['sources']=self.f.card()['sources']
        self.propose(draft)
        row=study_units.unit(self.f.args(unit_id='java-variables'))['unit']
        self.assertEqual(row['sources'][0]['role'],'external')
        self.assertIn('keys and values',row['source_contexts'][0]['text'])
        self.assertEqual(self.f.text.read_text(),'Heading\nA map stores keys and values\nPractice\n')

    def test_invalid_or_stale_program_never_overwrites_existing_data(self):
        import learning_program
        draft=self.draft();draft['modules'][0]['lessons'][0]['example']=''
        before={str(p):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with self.assertRaises(ValueError):self.propose(draft)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        result=self.propose();before=(self.root/'study-units.json').read_bytes()
        with self.assertRaisesRegex(ValueError,'changed|exists'):self.propose(expected_revision=result['revision'])
        self.assertEqual((self.root/'study-units.json').read_bytes(),before)

    def test_provided_basis_cannot_silently_use_model_only_material(self):
        draft=self.draft();draft['basis']='provided_materials'
        with self.assertRaisesRegex(ValueError,'source'):self.propose(draft)
        self.assertFalse((self.root/'study-units.json').exists())

    def files(self):return {str(p):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def test_multiple_modules_preserve_order_and_lesson_structure(self):
        draft=self.draft();second=copy.deepcopy(draft['modules'][0]);second['title']='HTTP services'
        second['lessons'][0].update(id='java-http',title='HTTP handlers',goal='Return a response')
        draft['modules'].append(second)
        result=self.propose(draft)
        self.assertEqual([m['title'] for m in result['proposal']['curriculum']['modules']],['Java foundations','HTTP services'])
        self.assertEqual(result['proposal']['step_bases'],[dict(unit_ids=['java-variables']),dict(unit_ids=['java-http'])])
        unit=study_units.unit(self.f.args(unit_id='java-http'))['unit']
        body=unit['source_contexts'][0]['text']
        for stage in ('Goal','Theory','Example','Practice','Check','Feedback','Save'):self.assertIn(stage,body)
        self.assertEqual(unit['mastery'],'not_assessed')

    def test_goal_conflict_is_rejected_before_creating_units(self):
        learning_intent.commit(self.args,dict(goal=dict(description='Learn Python instead')))
        before=self.files()
        with self.assertRaisesRegex(ValueError,'goal differs'):self.propose(expected_revision=1)
        # The intent lock exists already; no unit or source may have been created.
        self.assertEqual(before,self.files())

    def test_failure_before_proposal_preserves_prepared_units_and_prevents_replay(self):
        from unittest.mock import patch
        with patch('learning_intent.atomic_json',side_effect=OSError('simulated save failure')):
            with self.assertRaisesRegex(OSError,'simulated'):self.propose()
        row=study_units.unit(self.f.args(unit_id='java-variables'))['unit']
        self.assertFalse(row['stale'])
        self.assertIsNone(learning_intent.view(self.args)['proposal'])
        before=self.files()
        with self.assertRaisesRegex(ValueError,'changed|exists'):self.propose()
        self.assertEqual(before,self.files())

    def test_interrupt_after_committed_proposal_is_visible_and_not_replayed(self):
        from unittest.mock import patch
        real=learning_intent.atomic_json
        def interrupted(path,value):
            real(path,value)
            raise KeyboardInterrupt('after actual commit')
        with patch('learning_intent.atomic_json',side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):self.propose()
        state=learning_intent.view(self.args)
        self.assertTrue(state['valid']);self.assertIsNotNone(state['proposal']);self.assertIsNone(state['plan'])
        before=self.files()
        with self.assertRaisesRegex(ValueError,'changed|exists'):self.propose()
        self.assertEqual(before,self.files())

    def test_explicit_accept_uses_current_revision_and_preserves_old_plan_on_conflict(self):
        result=self.propose()
        learning_intent.commit(NS(**(vars(self.args)|dict(expected_revision=result['revision']))),dict(session='Discuss first lesson'))
        before=self.files()
        with self.assertRaisesRegex(ValueError,'changed'):
            learning_intent.commit(NS(**(vars(self.args)|dict(expected_revision=result['revision']))),dict(accept_proposal=True))
        self.assertEqual(before,self.files());self.assertIsNone(learning_intent.view(self.args)['plan'])

    def test_cli_program_uses_existing_course_and_cannot_auto_accept(self):
        import os
        import subprocess
        import sys
        import course
        p=self.f.f.directory/'outline.json';p.write_text(json.dumps(self.draft()))
        result=subprocess.run([sys.executable,'-B',course.__file__,'program','--course',str(self.root),
            '--profile','default','--session','a','--program-file',str(p),'--expected-revision','0',
            '--expected-unit-revision','0','--reason','Explicit program discussion'],capture_output=True,text=True,timeout=30,
            env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(result.returncode,0,result.stderr)
        value=json.loads(result.stdout)
        self.assertIsNone(value['plan']);self.assertEqual(value['proposal']['curriculum']['basis'],'model_knowledge')

    def test_100_intent_can_be_read_and_appended_without_erasing_history(self):
        learning_intent.commit(self.args,dict(goal=dict(description=self.draft()['goal'])))
        journal,state=learning_intent.load(learning_intent.path_for(self.args));old=copy.deepcopy(journal['events'])
        self.assertEqual(journal['schema'],'learning_intent_v1')
        self.propose(expected_revision=1)
        upgraded,_=learning_intent.load(learning_intent.path_for(self.args))
        self.assertEqual(upgraded['schema'],'learning_intent_v7')
        self.assertEqual(upgraded['events'][:len(old)],old)
        learning_intent.commit(NS(**(vars(self.args)|dict(expected_revision=2))),dict(session='Choose first lesson'))
        self.assertTrue(learning_intent.view(self.args)['valid'])

    def test_program_metadata_requires_v7_without_mutating_valid_journal(self):
        self.propose()
        path=learning_intent.path_for(self.args)
        data=json.loads(path.read_text());data['schema']='learning_intent_v6'
        bad=self.f.f.directory/'wrong-schema.json';bad.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError,'v7'):learning_intent.load(bad)
        self.assertTrue(learning_intent.view(self.args)['valid'])
