"""Bounded receipts can cover one long diagnostic without certifying its meaning."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import goal_preparation as gp
from semantic_asr import validate_indirect

class IndirectParts(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.directory=Path(tmp.name).resolve();self.end=290.5142466666667
        self.counts=dict(speech=1,frames=1,ocr=1,diagnostics=1)
        self.evidence=dict(directory=self.directory,token='a'*64,
            audio=[dict(sha256='b'*64,coverage=[0,self.end])],diagnostic_spans=[(0,self.end)],
            frames=[140],frame_rows=[dict(id='f0',approx_seconds=140)],
            ocr_rows=[dict(time=140,frame='f0',text='role checks')])
        self.check=dict(finding='indirect',issue='contradiction',observation='indirect: role checks; scoped comparison only',
                        visual='ocr:0',quote='role checks',contradictions=[])
        self.parts=[self.part(a,min(a+60,self.end)) for a in range(0,290,60)]

    def part(self,start,end,**changes):
        record=dict(schema='independent_asr_v1',token='a'*64,audio_sha256='b'*64,
            interval=[start,end],verified=False,primary=[dict(text='role checks')],
            secondary=[dict(start=start,end=end,text='role checks')])|changes
        name='asr-'+gp.sha(gp.encoded(record))+'.json'
        with gp.journal(self.directory,create=True) as (guard,fd):gp.save(guard,fd,name,record)
        return dict(file=name,sha256=gp.sha(gp.encoded(record)),observation='Read both hypotheses for this interval; meaning remains independently assessed')

    def item(self,parts=None):
        return dict(status='resolved',reason='Scoped source comparison',basis=['ocr:0','frames:0'],
                    source_check=self.check|dict(parts=self.parts if parts is None else parts))
    def validate(self,item):validate_indirect('diagnostics:0',item,self.counts,self.evidence)

    def test_long_diagnostic_accepts_complete_bounded_parts(self):
        self.validate(self.item())
    def test_overlapping_parts_and_fractional_end(self):
        self.validate(self.item([self.part(0,60),self.part(59,119),self.part(118,178),self.part(177,237),self.part(236,self.end)]))
    def test_gaps_missing_edges_duplicates_and_wrong_order_refuse(self):
        for parts in [self.parts[1:],self.parts[:-1],self.parts[:1]+[self.part(61,120)]+self.parts[2:],
                      self.parts[:1]+self.parts,list(reversed(self.parts)),[]]:
            with self.subTest(parts=parts),self.assertRaises(ValueError):self.validate(self.item(parts))
    def test_mixed_stale_corrupt_and_wrong_audio_refuse(self):
        for change in [dict(token='c'*64),dict(audio_sha256='c'*64),dict(verified=True)]:
            parts=deepcopy(self.parts);parts[1]=self.part(60,120,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.validate(self.item(parts))
        parts=deepcopy(self.parts);parts[1]['sha256']='c'*64
        with self.assertRaises(ValueError):self.validate(self.item(parts))
    def test_unbounded_and_unreviewed_parts_refuse(self):
        for parts in [[self.part(0,self.end)], [self.part(0,60),self.part(60,self.end+1)],
                      [self.part(-1,59)]+self.parts[1:]]:
            with self.subTest(parts=parts),self.assertRaises(ValueError):self.validate(self.item(parts))
        for change in [dict(observation=''),dict(observation=17),dict(extra='ignored')]:
            parts=deepcopy(self.parts);parts[0].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.validate(self.item(parts))
    def test_legacy_single_receipt_and_mixed_format(self):
        self.evidence['diagnostic_spans']=[(0,60)]
        single=dict(self.check,file=self.parts[0]['file'],sha256=self.parts[0]['sha256'])
        self.evidence.update(frames=[30],frame_rows=[dict(id='f0',approx_seconds=30)],ocr_rows=[dict(time=30,frame='f0',text='role checks')])
        self.validate(self.item()|dict(source_check=single))
        with self.assertRaises(ValueError):self.validate(self.item()|dict(source_check=single|dict(parts=self.parts)))
    def test_complete_coverage_never_removes_contradiction_or_readiness_gate(self):
        item=self.item();item['source_check']['contradictions']=['разграничиваются / не разграничиваются']
        with self.assertRaisesRegex(ValueError,'contradiction'):self.validate(item)
        review=dict(token='a'*64,core=[0,self.end],counts=self.counts,summary='Partial meaning review',
            claims=[dict(text='Roles mentioned',basis=['speech:0'],verification='asr_unverified')],
            uncertainties=['Negation unresolved'],blocking=['Material contradiction'],
            diagnostics={'diagnostics:0':dict(status='unresolved',reason='Cannot choose negation',basis=['speech:0'])})
        gp.validate_review(review,'a'*64,review['core'],self.counts,['diagnostics:0'],evidence=self.evidence)
        with self.assertRaisesRegex(ValueError,'Unresolved'):
            gp.validate_blocks({'a'*64:review},[dict(title='Roles',explanation='Evidence',question='Which role?',ranges=['a'*64])],self.end)

class PartsCLI(unittest.TestCase):
    def test_saved_parts_resume_and_full_review_stays_blocked_on_conflict(self):
        from test_goal_audit import ReviewCLI
        f=ReviewCLI();f.setUp();self.addCleanup(f.doCleanups)
        d=f.descriptor;required,=d['required_checks']
        parts=[]
        for a,b in [(20,21),(21,22)]:
            record=dict(schema='independent_asr_v1',token=d['token'],audio_sha256=gp.sha(f.audio.read_bytes()),
                interval=[a,b],verified=False,primary=[dict(text='primary')],secondary=[dict(start=a,end=b,text='проверка')])
            name='asr-'+gp.sha(gp.encoded(record))+'.json'
            with gp.journal(f.fixture.lesson,create=True) as (guard,fd):gp.save(guard,fd,name,record)
            parts.append(dict(file=name,sha256=gp.sha(gp.encoded(record)),observation='Compared both hypotheses; punctuation only'))
        review=dict(token=d['token'],core=d['core'],counts=d['counts'],summary='Scoped meaning review',
            claims=[dict(text='Title',basis=['speech:0'],verification='asr_unverified')],uncertainties=['indirect only'],blocking=[],
            diagnostics={row['id']:dict(status='non_material',reason='Metadata',basis=[]) for row in f.rows if row['id'].startswith('diagnostics:')})
        review['diagnostics'][required]=dict(status='resolved',reason='Scoped review',basis=['ocr:1','frames:1'],source_check=dict(
            finding='indirect',parts=parts,issue='spelling',observation='indirect: проверка',visual='ocr:1',quote='проверка',contradictions=[]))
        # Select OCR by its actual bound frame; fixture ordering is not assumed.
        frame=next(row for row in f.rows if row['id']=='frames:1')['value']
        ocr=next(row for row in f.rows if row['id'].startswith('ocr:') and row['value']['frame']==frame['id'])
        review['diagnostics'][required]['basis']=['frames:1',ocr['id']]
        review['diagnostics'][required]['source_check']['visual']=ocr['id']
        def save(value,previous=None):
            args=f.cli('save',*(['--expected-review',gp.sha(gp.encoded(previous))] if previous else []))
            return subprocess.run(args,input=json.dumps(value),capture_output=True,text=True,timeout=10)
        incomplete=deepcopy(review);incomplete['diagnostics'][required]['source_check']['parts']=parts[:1]
        p=save(incomplete);self.assertEqual((p.returncode,p.stdout),(2,''))
        p=save(review);self.assertEqual(p.returncode,0,p.stderr)
        p=save(review);self.assertEqual(p.returncode,0,p.stderr)
        conflict=deepcopy(review);conflict['diagnostics'][required]['source_check']['contradictions']=['unresolved negation']
        p=save(conflict,review);self.assertEqual((p.returncode,p.stdout),(2,''))
        unresolved=deepcopy(review);unresolved['diagnostics'][required]=dict(status='unresolved',reason='Negation remains',basis=['speech:0']);unresolved['blocking']=['Negation remains']
        p=save(unresolved,review);self.assertEqual(p.returncode,0,p.stderr)
        with self.assertRaisesRegex(ValueError,'Unresolved'):
            gp.finalize(f.fixture.lesson,dict(technical_complete=True,snapshot='b'*64,duration=50),[d],
                [dict(title='Review',explanation='Retained evidence',question='Why?',ranges=[d['token']])],lambda:None,{})
