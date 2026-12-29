import unittest
from copy import deepcopy
import goal_preparation as gp

class ContextDecisions(unittest.TestCase):
 def setUp(self):
  self.counts=dict(speech=2,frames=1,ocr=0,sources=0,diagnostics=2,audio=1)
  self.e=dict(audio=[dict(coverage=[0,50],sha256='a'*64)],speech_times=[(0,10),(15,30)],frames=[12],ocr_times=[],
    diagnostic_spans=[(10,15),(0,50)],diagnostic_rows=[dict(collection='recognition.assessment',field='review_intervals',value=dict(start=10,end=15,reason='coverage_unverified')),dict(collection='audio_quality',field='warnings',value='asr_intervals_require_review')])
  self.v=dict(token='b'*64,core=[0,50],counts=self.counts,summary='Diagram explanation',
   claims=[dict(text='Diagram source remains available',basis=['frames:0'],verification='source_checked')],
   uncertainties=['The pause has not been listened to; words not claimed'],blocking=[],diagnostics={
    'diagnostics:0':dict(status='non_material',reason='No substantive conflict in surrounding explanation',basis=['speech:0','speech:1','frames:0'],
      source_check=dict(finding='context',assessment='non_material_gap',observation='Statement before and after concerns the same diagram',impact='No missing proposition is assumed or taught',contradictions=[])),
    'diagnostics:1':dict(status='non_material',reason='All component intervals assessed',basis=['speech:0','speech:1','frames:0'],
      source_check=dict(finding='context',assessment='aggregate',observation='All per-interval decisions considered',impact='Unverified audio retained',contradictions=[]))})
 def validate(self,v=None):gp.validate_review(v or self.v,self.v['token'],self.v['core'],self.counts,['diagnostics:0','diagnostics:1'],evidence=self.e)
 def test_context_and_aggregate(self):self.validate()
 def test_material_issues_never_dismissed_as_gap(self):
  for reason in ['possible_omission','negation','contradiction','uncertain_language']:
   self.e['diagnostic_rows'][0]['value']['reason']=reason
   with self.subTest(reason=reason),self.assertRaises(ValueError):self.validate()
 def test_empty_or_irrelevant_context_and_conflict_refused(self):
  for change in [dict(basis=[]),dict(basis=['frames:0']),dict(status='resolved')]:
   v=deepcopy(self.v);v['diagnostics']['diagnostics:0'].update(change)
   with self.subTest(change=change),self.assertRaises(ValueError):self.validate(v)
  for key,val in [('contradictions',['material contradiction']),('observation',''),('impact','')]:
   v=deepcopy(self.v);v['diagnostics']['diagnostics:0']['source_check'][key]=val
   with self.subTest(key=key),self.assertRaises(ValueError):self.validate(v)
 def test_child_cannot_be_hidden_by_aggregate(self):
  self.v['diagnostics']['diagnostics:0']=dict(status='unresolved',reason='Missing condition',basis=[])
  self.v['blocking']=['Missing condition']
  with self.assertRaises(ValueError):self.validate()
 def test_keeps_existing_unresolved_gate(self):
  self.v['diagnostics']['diagnostics:0']=dict(status='unresolved',reason='Missing condition',basis=[])
  self.v['diagnostics']['diagnostics:1']=dict(status='unresolved',reason='Incomplete',basis=[])
  with self.assertRaises(ValueError):self.validate()
  self.v['blocking']=['Missing condition'];self.validate()
 def test_remote_evidence_cannot_cover_gap(self):
  self.e['frames']=[49]
  with self.assertRaises(ValueError):self.validate()
  self.e['frames']=[12];self.e['speech_times']=[(0,1),(40,50)]
  with self.assertRaises(ValueError):self.validate()

class ContextCLI(unittest.TestCase):
 def test_cli_accepts_scoped_report_refuses_material_and_preserves_receipt(self):
  from test_goal_audit import ReviewCLI
  import json,subprocess
  f=ReviewCLI();f.setUp();self.addCleanup(f.doCleanups)
  d=f.descriptor;required,=d['required_checks']
  v=dict(token=d['token'],core=d['core'],counts=d['counts'],summary='The diagram and title',
   claims=[dict(text='Visible diagram remains available',basis=['frames:1'],verification='source_checked')],
   uncertainties=['The interval was not heard; title and diagram supply the teaching context'],blocking=[],
   diagnostics={x['id']:dict(status='non_material',reason='Informational metadata',basis=[]) for x in f.rows if x['id'].startswith('diagnostics:')})
  v['diagnostics'][required]=dict(status='non_material',reason='No claim from the unverified interval',basis=['speech:0','frames:1'],
   source_check=dict(finding='context',assessment='non_material_gap',observation='Title before interval and original diagram',impact='No missing proposition claimed',contradictions=[]))
  # The title in this fixture is remote. It must not be used to dismiss the gap.
  p=subprocess.run(f.cli('save'),input=json.dumps(v),capture_output=True,text=True,timeout=10)
  self.assertEqual((p.returncode,p.stdout),(2,''))
  v['diagnostics'][required]=dict(status='unresolved',reason='Insufficient adjacent speech',basis=['frames:1']);v['blocking']=['Insufficient context']
  p=subprocess.run(f.cli('save'),input=json.dumps(v),capture_output=True,text=True,timeout=10)
  self.assertEqual(p.returncode,0,p.stderr)
  p=subprocess.run(f.cli('saved'),capture_output=True,text=True,timeout=10)
  self.assertEqual(json.loads(p.stdout),v)

 def test_cli_scoped_context_roundtrip_and_finalize(self):
  from test_goal_audit import ReviewCLI
  import json,subprocess,course
  f=ReviewCLI();f.setUp();self.addCleanup(f.doCleanups)
  packet=course.read(f.folder/'tutor_packet.json')
  packet['speech']=[dict(start=18,end=20,text='Before the same diagram'),dict(start=22,end=25,text='After the same diagram')]
  f.fixture.save_packet(f.folder,packet)
  data=course.read(f.registry)
  with gp.Reads() as reads:
   f.descriptor,f.rows=gp.range_evidence(f.fixture.lesson,data,data['prepared_fragments'][0],[0.,50.],reads,materialize=True)
  d=f.descriptor;required,=d['required_checks']
  v=dict(token=d['token'],core=d['core'],counts=d['counts'],summary='Diagram context assessed',claims=[dict(text='Original diagram',basis=['frames:1'],verification='source_checked')],uncertainties=['Unheard audio remains unverified'],blocking=[],diagnostics={x['id']:dict(status='non_material',reason='Metadata',basis=[]) for x in f.rows if x['id'].startswith('diagnostics:')})
  v['diagnostics'][required]=dict(status='non_material',reason='No unverified claim taught',basis=['speech:0','speech:1','frames:1'],source_check=dict(finding='context',assessment='non_material_gap',observation='Before and after concern the same diagram',impact='No missing proposition supplied',contradictions=[]))
  for _ in range(2):
   p=subprocess.run(f.cli('save'),input=json.dumps(v),capture_output=True,text=True,timeout=10);self.assertEqual(p.returncode,0,p.stderr)
  p=subprocess.run(f.cli('saved'),capture_output=True,text=True,timeout=10);self.assertEqual(json.loads(p.stdout),v)
  self.assertTrue(gp.finalize(f.fixture.lesson,dict(technical_complete=True,snapshot='b'*64,duration=50),[d],[dict(title='Diagram',explanation='Scoped explanation',question='Which role?',ranges=[d['token']])],lambda:None,{})['meaning_review_reported'])
  changed=deepcopy(v);changed['diagnostics'][required]['source_check']['contradictions']=['A missing condition changes the result']
  p=subprocess.run(f.cli('save','--expected-review',gp.sha(gp.encoded(v))),input=json.dumps(changed),capture_output=True,text=True,timeout=10)
  self.assertEqual((p.returncode,p.stdout),(2,''))
  p=subprocess.run(f.cli('saved'),capture_output=True,text=True,timeout=10);self.assertEqual(json.loads(p.stdout),v)
