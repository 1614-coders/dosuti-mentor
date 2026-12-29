import json,unittest
from pathlib import Path
import autonomous_lecture as a

class GoalContract(unittest.TestCase):
    def test_requires_available_native_tools_and_explicit_consent(self):
        self.assertEqual(a.goal_contract(60,False,True,False)['action'],'request_consent')
        self.assertEqual(a.goal_contract(60,True,False,False)['action'],'manual_only')
        self.assertFalse(a.goal_contract(60,True,True,False)['native_goal_created'])
    def test_full_scope_and_stop_on_question(self):
        c=a.goal_contract(7200,True,True,True)
        self.assertEqual(c['scope'],[0,7200]);self.assertEqual(c['action'],'create_native_goal')
        self.assertIn('ответа ученика',c['objective']);self.assertIn('teach-lecture',c['objective'])
    def test_invalid_duration_and_bool_flags_rejected(self):
        for n in (0,-1,True,float('inf'),float('nan')):
            with self.assertRaises(ValueError):a.goal_contract(n,True,True,False)
        with self.assertRaises(ValueError):a.goal_contract(20,'yes',True,False)
    def test_no_lesson_without_request(self):
        self.assertIn('Не начинай урок',a.goal_contract(60,True,True,False)['objective'])
    def test_dedup_preserves_every_alias_and_speech(self):
        c=dict(frames=[dict(id='f1',sha256='a'*64,approx_seconds=0),dict(id='f2',sha256='a'*64,approx_seconds=20),dict(id='f3',sha256='b'*64,approx_seconds=21)],speech=[dict(text='x changes')],coverage=dict(complete=True),warnings=['check speech'],code_stages=[dict(version=1)])
        v=a.review_bundle(c)
        self.assertEqual(len(v['frames']),2);self.assertEqual(v['frame_occurrences']['a'*64],c['frames'][:2])
        self.assertEqual(v['speech'],c['speech']);self.assertEqual(v['code_stages'],c['code_stages'])
        self.assertEqual(len(c['frames']),3)
    def test_duplicate_occurrences_keep_complete_distinct_metadata_and_links(self):
        from copy import deepcopy
        frames=[
            dict(id='before',sha256='a'*64,approx_seconds=2,in_window=False,
                 selection='preceding_sample',origin={'packet':'old','source':'video-A'},
                 speech_ids=['s1'],code_stage_ids=['code-old'],absolute_path='/fixture/old.jpg',
                 future_metadata={'notes':[{'uncertain':True}]}),
            dict(id='inside',sha256='a'*64,approx_seconds=31,in_window=True,
                 selection='scene_change',origin={'scan':'new','source':'video-A'},
                 speech_ids=['s2'],code_stage_ids=['code-new'],absolute_path='/fixture/new.jpg',
                 future_metadata={'notes':[{'uncertain':False}]}),
            dict(id='similar',sha256='b'*64,approx_seconds=32,in_window=True,
                 selection='scene_change',origin={'scan':'new'},speech_ids=['s3'])]
        context=dict(frames=frames,speech=[dict(id='s1',frame_ids=['before']),
            dict(id='s2',frame_ids=['inside']),dict(id='s3',frame_ids=['similar'])],
            code_stages=[dict(id='code-old',frame_ids=['before']),dict(id='code-new',frame_ids=['inside'])],
            aliases={'legacy-frame':'inside'},visual_notes=[dict(frame_ids=['inside'],text='new code')])
        before=deepcopy(context);result=a.review_bundle(context)
        self.assertEqual(len(result['frames']),2)
        self.assertEqual([row['sha256'] for row in result['frames']],['a'*64,'b'*64])
        self.assertEqual(result['frame_occurrences']['a'*64],frames[:2])
        self.assertEqual(result['frame_occurrences']['b'*64],frames[2:])
        by_id={row['id']:row for group in result['frame_occurrences'].values() for row in group}
        self.assertEqual(set(by_id),{'before','inside','similar'})
        for field in ('speech','code_stages','aliases','visual_notes'):self.assertEqual(result[field],before[field])
        for speech in result['speech']:
            for frame_id in speech['frame_ids']:self.assertIn(speech['id'],by_id[frame_id]['speech_ids'])
        self.assertEqual(context,before)
        result['frame_occurrences']['a'*64][1]['future_metadata']['notes'][0]['uncertain']=None
        self.assertEqual(context,before)
    def test_same_time_different_hashes_and_optional_metadata_remain_distinct(self):
        frames=[dict(id='one',approx_seconds=4,sha256='a'*64,in_window=True),
                dict(id='two',approx_seconds=4,sha256='b'*64,in_window=True),
                dict(id='three',approx_seconds=4,sha256='a'*64,custom=None)]
        result=a.review_bundle(dict(frames=frames))
        self.assertEqual(len(result['frames']),2)
        self.assertEqual(result['frame_occurrences']['a'*64],[frames[0],frames[2]])
        self.assertNotIn('in_window',result['frame_occurrences']['a'*64][1])
        self.assertIsNone(result['frame_occurrences']['a'*64][1]['custom'])
    def test_incomplete_coverage_never_becomes_ready(self):
        c=dict(frames=[],speech=[],coverage=dict(complete=False),warnings=['missing'])
        self.assertFalse(a.review_bundle(c)['teaching_ready'])
    def test_oversize_never_silently_truncated(self):
        with self.assertRaisesRegex(ValueError,'smaller'):a.review_bundle(dict(frames=[],speech=['x'*300000]))
    def test_missing_frame_digest_is_not_deduplicated(self):
        with self.assertRaises(ValueError):a.review_bundle(dict(frames=[dict(id='x')]))

class LocalReview(unittest.TestCase):
    def test_real_validated_context_readonly(self):
        from test_learning_block_lecture import LectureBlocks
        from lecture_context import assemble
        import course,hashlib
        f=LectureBlocks();f.setUp()
        try:
            def snapshot():return {str(p.relative_to(f.root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in f.root.rglob('*') if p.is_file()}
            directory=f.root/'lessons/lesson-01'
            before=snapshot();data=course.read(directory/'lesson.json');context=assemble(directory,data,0,30)
            result=a.review_bundle(context)
            self.assertTrue(result['coverage']['complete']);self.assertTrue(result['speech'])
            self.assertEqual(result['speech'],context['speech']);self.assertFalse(result['teaching_ready'])
            self.assertEqual(before,snapshot())
        finally:f.doCleanups()
    def test_real_review_cli(self):
        import os,subprocess,sys
        from test_learning_block_lecture import LectureBlocks
        f=LectureBlocks();f.setUp()
        try:
            script=Path(a.__file__)
            result=subprocess.run([sys.executable,'-B',str(script),'review','--course',str(f.root),'--lesson','lesson-01','--time','0','--window','30'],capture_output=True,text=True,timeout=10,env=os.environ.copy())
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)['schema'],'lecture_goal_review_v1')
            self.assertFalse(json.loads(result.stdout)['teaching_ready'])
        finally:f.doCleanups()
    def test_tampered_frame_refused_by_real_assembler(self):
        from test_learning_block_lecture import LectureBlocks
        from lecture_context import assemble
        import course
        f=LectureBlocks();f.setUp()
        try:
            directory=f.root/'lessons/lesson-01';data=course.read(directory/'lesson.json')
            (f.f.folder/'frames/0.jpg').write_bytes(b'tampered isolated frame')
            with self.assertRaises(ValueError):a.review_bundle(assemble(directory,data,0,30))
        finally:f.doCleanups()
