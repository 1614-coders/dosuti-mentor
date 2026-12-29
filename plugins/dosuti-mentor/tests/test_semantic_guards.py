import unittest
from unittest.mock import patch
import semantic_asr as sa
import preparation_thermal as thermal

class ThermalCLI(unittest.TestCase):
 def test_cli_rejects_serious_and_critical_before_work(self):
  for state in (2,3):
   with self.subTest(state=state),patch.object(thermal,'state',return_value=state),patch.object(sa,'recognize',return_value={}) as work, patch('sys.argv',['semantic_asr.py','--course','/course','--lesson','lesson','--packet','a'*64,'--token','b'*64,'--core','0','10','--start','0','--end','5','--model-path','/model']):
    with self.assertRaises(thermal.ThermalPause):sa.main()
    work.assert_not_called()

class FrameBinding(unittest.TestCase):
 def test_other_frame_same_time_cannot_confirm_ocr(self):
  # The guard must fail before attempting to open a receipt.
  item=dict(status='resolved',basis=['ocr:0','frames:1'],source_check=dict(finding='indirect',file='asr-'+'a'*64+'.json',sha256='b'*64,issue='negation',observation='indirect quote',visual='ocr:0',quote='quote',contradictions=[]))
  evidence=dict(diagnostic_spans=[(0,10)],ocr_rows=[dict(time=2,text='quote',frame='f0')],frames=[2,2],frame_rows=[dict(id='f0',approx_seconds=2),dict(id='f1',approx_seconds=2)])
  with self.assertRaisesRegex(ValueError,'belongs|bound|origin'):
   sa.validate_indirect('diagnostics:0',item,dict(ocr=1,frames=2),evidence)


class FullReview(unittest.TestCase):
 def test_full_review_checks_exact_frame_and_all_visual_times(self):
  import tempfile
  from pathlib import Path
  import goal_preparation as gp
  with tempfile.TemporaryDirectory() as root:
   directory=Path(root).resolve()
   name='asr-'+'c'*64+'.json'
   record=dict(schema='independent_asr_v1',token='a'*64,audio_sha256='b'*64,interval=[0,10],verified=False,secondary=[dict(start=0,end=10,text='not null')])
   with gp.journal(directory,create=True) as (guard,fd):gp.save(guard,fd,name,record)
   counts=dict(diagnostics=1,frames=3,ocr=1,speech=1)
   evidence=dict(directory=directory,token='a'*64,audio=[dict(sha256='b'*64)],diagnostic_spans=[(0,10)],frames=[2,2,20],frame_rows=[dict(id='f0',approx_seconds=2),dict(id='f1',approx_seconds=2),dict(id='f2',approx_seconds=20)],ocr_rows=[dict(time=2,frame='f0',text='not null')])
   check=dict(finding='indirect',file=name,sha256=gp.sha(gp.encoded(record)),issue='negation',observation='indirect: not null',visual='ocr:0',quote='not null',contradictions=[])
   review=dict(token='a'*64,core=[0,10],counts=counts,summary='comparison',claims=[dict(text='not null',basis=['speech:0'],verification='asr_unverified')],uncertainties=['indirect only'],blocking=[],diagnostics={'diagnostics:0':dict(status='resolved',reason='source comparison',basis=['ocr:0','frames:0'],source_check=check)})
   gp.validate_review(review,'a'*64,[0,10],counts,['diagnostics:0'],evidence=evidence)
   for basis in (['ocr:0','frames:1'],['ocr:0','frames:0','frames:2']):
    review['diagnostics']['diagnostics:0']['basis']=basis
    with self.subTest(basis=basis),self.assertRaises(ValueError):
     gp.validate_review(review,'a'*64,[0,10],counts,['diagnostics:0'],evidence=evidence)

 def test_thermal_during_blocked_child_stops_it(self):
  import os,tempfile,sys
  from pathlib import Path
  from preparation_control import run
  from preparation_thermal import ACTIVE,ThermalPause
  with tempfile.TemporaryDirectory() as root:
   path=Path(root)/'pid'
   calls=[]
   def state():
    calls.append(True)
    return 2 if path.exists() else 0
   token=ACTIVE.set(True)
   try:
    with patch.object(thermal,'state',side_effect=state),self.assertRaises(ThermalPause):
     run([sys.executable,'-c','import os,time,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(20)',str(path)],check=True,capture_output=True,timeout=10)
    pid=int(path.read_text())
    with self.assertRaises(ProcessLookupError):os.kill(pid,0)
   finally:ACTIVE.reset(token)
