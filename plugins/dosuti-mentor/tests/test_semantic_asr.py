import tempfile,unittest
from pathlib import Path
from semantic_asr import check_record,validate_indirect
from goal_preparation import encoded,sha,journal,save

class IndirectReview(unittest.TestCase):
 def test_material_issues_need_scoped_independent_and_visual_evidence(self):
  with tempfile.TemporaryDirectory() as root:
   directory=Path(root).resolve()
   record=dict(schema='independent_asr_v1',token='a'*64,audio_sha256='b'*64,interval=[115,158],verified=False,
               primary=[dict(start=120,end=130,text='runtime')],secondary=[dict(start=120,end=130,text='Нет, на компиляции')])
   name='asr-'+'c'*64+'.json'
   with journal(directory,create=True) as (guard,fd):save(guard,fd,name,record)
   evidence=dict(directory=directory,token='a'*64,audio=[dict(sha256='b'*64)],
                 diagnostic_spans=[(120,145)],frames=[140],frame_rows=[dict(id='f0',approx_seconds=140)],ocr_rows=[dict(time=140,frame='f0',text='cannot find symbol filter')])
   check=dict(finding='indirect',file=name,sha256=sha(encoded(record)),issue='contradiction',
              observation='indirect: compiler shows cannot find symbol filter',visual='ocr:0',
              quote='cannot find symbol filter',contradictions=[])
   item=dict(status='resolved',reason='Compiler and independent correction agree',basis=['ocr:0','frames:0'],source_check=check)
   validate_indirect('diagnostics:0',item,dict(ocr=1,frames=1),evidence)
   for field,value in [('contradictions',['runtime versus compile-time remains unresolved']),('quote','NoSuchMethodError'),('sha256','d'*64)]:
    with self.subTest(field=field),self.assertRaises(ValueError):
     validate_indirect('diagnostics:0',dict(item,source_check=check|{field:value}),dict(ocr=1,frames=1),evidence)
   with self.assertRaises(ValueError):validate_indirect('diagnostics:0',item|{'status':'non_material'},dict(ocr=1,frames=1),evidence)
   validate_indirect('diagnostics:0',dict(item,status='non_material',source_check=check|{'issue':'spelling'}),dict(ocr=1,frames=1),evidence)
   with self.assertRaises(ValueError):validate_indirect('diagnostics:0',item,dict(ocr=1,frames=1),evidence|{'diagnostic_spans':[(200,210)]})

 def test_agreement_does_not_make_record_verified(self):
  record=dict(schema='independent_asr_v1',token='a'*64,audio_sha256='b'*64,interval=[0,5],verified=False,
              primary=[dict(text='not null')],secondary=[dict(start=0,end=5,text='not null')])
  self.assertFalse(check_record(record,'a'*64,dict(sha256='b'*64),0,5)['verified'])
  for change in ({'verified':True},{'token':'c'*64},{'secondary':[]}):
   with self.assertRaises(ValueError):check_record(record|change,'a'*64,dict(sha256='b'*64),0,5)
