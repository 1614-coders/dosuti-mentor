"""Actual legacy files, pinned read-only intake, indexed projection and reassembly."""
import base64,contextlib,hashlib,io,json,os,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import course,test_context
from evidence_intake import build,Reads
from evidence_layer import Conflict

class EvidenceIntake(unittest.TestCase):
    def setUp(self):
        self.f=test_context.ContextRegression();self.f.setUp();self.addCleanup(self.f.tearDown)
        home=patch.dict(os.environ, HOME=str(self.f.directory))
        home.start();self.addCleanup(home.stop)
        self.expected=[];self.folders=[]
        for name,left,frames in [('a',0,[(10,b'SAME'),(20,b'SAME')]),('b',5,[(10,b'SAME'),(25,b'SAME!')])]:
            folder=self.f.add(name,left,40,[(9,30,'Explain '+name)],frames)
            packet=course.read(folder/'tutor_packet.json')
            for i,frame in enumerate(packet['frames']):frame.update(origin={'packet':name,'number':i},in_window=name=='b',future={'unknown':[None,name]})
            self.f.save_packet(folder,packet);self.expected.append(packet);self.folders.append(folder)
            course.save(folder/'visual_notes.json',dict(observations=[dict(range=[9,30],frame_ids=['f00001'],text='Review '+name)],uncertainties=[dict(range=[9,30],text='Uncertain '+name)]))
    def open(self,**kw):return build(self.f.path,'lesson-01',start=0,end=30,**kw)
    def snapshot(self):return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.f.path.rglob('*') if p.is_file()}
    def test_packets_roundtrip_projection_selective_detail_and_shared_images(self):
        before=self.snapshot()
        with self.open() as c:
            t=c.seal();page=c.query(t,kind='frame');self.assertEqual(len(page['images']),2);self.assertEqual(len(page['records']),4)
            frames=[c.resolve(t,row['id']) for row in page['records']]
            self.assertEqual([x['raw'] for x in frames],[x for p in self.expected for x in p['frames']])
            self.assertEqual(len({x['id'] for x in frames}),4)
            for row in c._db.execute("SELECT id FROM sources WHERE kind='packet' ORDER BY rowid"):
                restored=c.restore_source(t,row[0]);self.assertEqual(restored,self.expected.pop(0))
            self.assertEqual(c.stats()['image_objects'],2)
            blob=c.object_chunk(t,page['images'][0]['object']);self.assertEqual(base64.b64decode(blob['base64']),b'SAME')
            with patch.object(Reads,'read',side_effect=AssertionError('no source reread within catalog')):
                c.query(t,kind='speech');c.resolve(t,frames[0]['id'])
        self.assertEqual(self.snapshot(),before)
    def test_links_reviews_and_no_automatic_verification(self):
        with self.open() as c:
            t=c.seal();rows=c.query(t,kind='speech')['records']
            for row in rows:
                detail=c.resolve(t,row['id']);self.assertTrue(detail['edges'])
                self.assertTrue(all(x['confidence'] in ('candidate','source_assertion') for x in detail['edges']))
            self.assertEqual(len(c.query(t,kind='uncertainty')['records']),2)
            self.assertEqual(len(c.query(t,kind='review')['records']),2)
    def test_changed_source_token_and_course_isolation(self):
        with self.open() as c:
            token=c.seal();rid=c.query(token,kind='frame')['records'][0]['id']
        packet=course.read(self.folders[0]/'tutor_packet.json');packet['frames'][0]['future']['unknown'].append('new version');self.f.save_packet(self.folders[0],packet)
        with self.open() as c:
            self.assertNotEqual(c.seal(),token)
            with self.assertRaises(Conflict):c.resolve(token,rid)
    def test_tampering_symlink_hardlink_and_fifo_fail_closed(self):
        path=self.folders[0]/'frames/0.jpg';original=path.read_bytes();foreign=self.f.directory/'foreign';foreign.write_bytes(original)
        for kind in ('bytes','symlink','hardlink','fifo'):
            with self.subTest(kind=kind):
                path.unlink()
                if kind=='bytes':path.write_bytes(b'changed')
                elif kind=='symlink':path.symlink_to(foreign)
                elif kind=='hardlink':os.link(foreign,path)
                else:os.mkfifo(path)
                with self.assertRaises((ValueError,OSError)):self.open()
                self.assertEqual(foreign.read_bytes(),original);path.unlink();path.write_bytes(original)
    def test_parent_swap_during_read_is_detected_without_writes(self):
        original=Reads.read;done=[];folder=self.folders[0];other=self.f.directory/'foreign-dir';other.mkdir();sentinel=other/'sentinel';sentinel.write_bytes(b'FOREIGN')
        def swap(reader,path,*args,**kw):
            raw=original(reader,path,*args,**kw)
            if str(path).endswith('tutor_packet.json') and not done:
                done.append(True);folder.rename(folder.with_name('held'));folder.symlink_to(other,target_is_directory=True)
            return raw
        with patch.object(Reads,'read',swap):
            with self.assertRaises((ValueError,OSError)):self.open()
        self.assertTrue(done);self.assertEqual(sentinel.read_bytes(),b'FOREIGN')
    def test_screen_receipt_and_ocr_preserve_originals(self):
        directory=self.f.lesson;folder=directory/'screens/one';(folder/'frames').mkdir(parents=True)
        raw=b'SAME';(folder/'frames/one.jpg').write_bytes(raw);h=hashlib.sha256(raw).hexdigest()
        receipt=dict(schema_version=1,requested_interval=[0,30],sample_count=1,overviews=[],limitations=['synthetic receipt'],source_sha256=course.file_hash(self.f.video),settings={'language':'en-US'},frames=[dict(id='scan1',file='frames/one.jpg',sha256=h,approx_seconds=10,review_candidate=True,provenance={'raw':True})])
        course.save(folder/'screen.json',receipt);data=course.read(directory/'lesson.json');data['screen_scans']=[dict(folder=str(folder),requested_interval=[0,30],receipt_sha256=course.file_hash(folder/'screen.json'))];course.save(directory/'lesson.json',data)
        from screen_ocr import signature
        fid='p'+hashlib.sha256('prepared/a'.encode()).hexdigest()[:16]+':f00001'
        binding=dict(lesson='lesson-01',video_sha256=course.file_hash(self.f.video),frame_id=fid,frame_sha256=h,frame_seconds=10)
        engine=dict(name='apple_vision',source_sha256='a'*64,os='Darwin',os_version='test',machine='arm64',language='en-US',correction=False)
        candidate=dict(schema='screen_ocr_v1',binding=binding,region=None,engine=engine,lines=[dict(text='x = 1',confidence=.75,box=dict(x=0,y=0,width=1,height=1))],verification='ocr_candidate_only')
        key=signature(dict(binding=binding,region=None,engine=engine));candidate['sha256']=signature(candidate)
        path=directory/'evidence/ocr'/(key+'.json');course.save(path,candidate)
        event=dict(revision=1,at='2026-12-09',candidate_sha256=candidate['sha256'],value=dict(text='x = 1',notes='Read original',uncertainties=['Possibly l instead of 1']))
        event['sha256']=signature(event)
        review=dict(schema='ocr_review_v1',revision=1,events=[event]);course.save(path.with_name(key+'.review.json'),review)
        with self.open(ocr_keys=[key]) as c:
            t=c.seal();source=c._db.execute("SELECT id FROM sources WHERE kind='screen'").fetchone()[0]
            self.assertEqual(c.restore_source(t,source),receipt)
            source=c._db.execute("SELECT id FROM sources WHERE kind='ocr'").fetchone()[0]
            self.assertEqual(c.restore_source(t,source),candidate)
            row=c.query(t,kind='ocr')['records'][0];detail=c.resolve(t,row['id'])
            self.assertEqual(detail['raw']['confidence'],.75);self.assertEqual(next(edge for edge in detail['edges'] if edge['kind']=='ocr_of')['confidence'],'candidate')
            self.assertEqual(c.stats()['image_objects'],2)
            rs=c._db.execute("SELECT id FROM sources WHERE kind='ocr_review'").fetchone()[0]
            self.assertEqual(c.restore_source(t,rs),review)
            review_records=c._db.execute('SELECT id FROM records WHERE source=?',(rs,)).fetchall()
            self.assertEqual(c.resolve(t,review_records[0][0])['edges'][0]['confidence'],'assistant_annotation')
    def test_code_snapshot_stage_links_and_history_unchanged(self):
        import code_stages
        def attach(text):
            path=self.f.directory/'example.py';path.write_text(text)
            with contextlib.redirect_stdout(io.StringIO()):course.attach(NS(**(vars(self.f.args)|dict(kind='code',source=str(path),none=False,ref=None))))
        attach('x=1');data=course.read(self.f.lesson/'lesson.json');version=data['code']['content_sha256']
        stage=dict(id='first',title='Example',start=0,end=30,code_sha256=version,file='example.py',screen_file='main.py',match='partial',notes='Observed',frames=[dict(time=10,sha256=course.file_hash(self.folders[0]/'frames/0.jpg'))])
        path=self.f.directory/'stage.json';path.write_text(json.dumps(stage));code_stages.code_stage(NS(**(vars(self.f.args)|dict(stage_file=path))))
        attach('x=2');before=self.snapshot()
        with self.open() as c:
            t=c.seal();row=c.query(t,kind='code_stage')['records'][0];detail=c.resolve(t,row['id'])
            self.assertTrue(any(x['kind']=='code_version' for x in detail['edges']))
            edge=next(x for x in detail['edges'] if x['kind']=='code_version');file=c.resolve(t,edge['dst'])
            self.assertEqual(base64.b64decode(c.object_chunk(t,file['raw']['content_object'])['base64']),b'x=1')
            self.assertEqual(file['raw']['version'],version)
        self.assertEqual(before,self.snapshot())
        data=course.read(self.f.lesson/'lesson.json');data['code_stages']['first']['source_sha256']='f'*64;course.save(self.f.lesson/'lesson.json',data)
        with self.open() as c:
            t=c.seal();detail=c.resolve(t,c.query(t,kind='code_stage')['records'][0]['id'])
            self.assertFalse(any(edge['kind']=='screen_code' for edge in detail['edges']))
            self.assertTrue(any(edge['kind']=='stale_source' for edge in detail['edges']))
    def test_selective_cli_then_detail_and_scope_conflict(self):
        import subprocess,sys
        from evidence_layer import __file__ as source
        script=Path(source).with_name('evidence.py')
        args=[sys.executable,'-B',str(script),'--course',str(self.f.path),'--lesson','lesson-01','--start','0','--end','30']
        before=self.snapshot()
        page=subprocess.run(args+['--kind','frame','--limit','1'],capture_output=True,text=True,timeout=10)
        self.assertEqual(page.returncode,0,page.stderr);page=json.loads(page.stdout)
        detail=subprocess.run(args+['--record',page['records'][0]['id'],'--token',page['token']],capture_output=True,text=True,timeout=10)
        self.assertEqual(detail.returncode,0,detail.stderr)
        self.assertEqual(json.loads(detail.stdout)['raw'],self.expected[0]['frames'][0])
        bad=subprocess.run(args+['--record',page['records'][0]['id'],'--token','0'*64],capture_output=True,text=True,timeout=10)
        self.assertEqual(bad.returncode,2);self.assertEqual(bad.stdout,'');self.assertFalse(json.loads(bad.stderr)['saved'])
        self.assertEqual(before,self.snapshot())
    def test_memory_error_closes_partial_catalog(self):
        from evidence_layer import Catalog
        original=Catalog.close;closed=[]
        def close(c):closed.append(True);return original(c)
        with patch.object(Catalog,'_put',side_effect=MemoryError('owned fault')),patch.object(Catalog,'close',close):
            with self.assertRaises(MemoryError):self.open()
        self.assertEqual(closed,[True])
    def test_repeated_builds_do_not_leak_fds(self):
        before=len(os.listdir('/dev/fd'))
        for n in range(20):
            with self.open() as c:c.query(c.seal(),limit=1)
        self.assertLessEqual(len(os.listdir('/dev/fd')),before+1)

    def test_copied_course_same_uuid_has_different_scope(self):
        import shutil
        clone=self.f.directory/'clone';shutil.copytree(self.f.path,clone)
        with self.open() as first,build(clone,'lesson-01',start=0,end=30) as second:
            self.assertNotEqual(first.seal(),second.seal())
            with self.assertRaises(Conflict):second.query(first.seal())
    def test_invalid_packet_structure_preserves_foreign_data(self):
        packet=course.read(self.folders[0]/'tutor_packet.json');packet['frames']={};self.f.save_packet(self.folders[0],packet)
        before=self.snapshot()
        with self.assertRaises(ValueError):self.open()
        self.assertEqual(self.snapshot(),before)

    def test_available_original_video_change_is_not_silently_accepted(self):
        self.f.video.write_bytes(b'changed original video')
        before=self.snapshot()
        with self.assertRaisesRegex(ValueError,'SHA256'):self.open()
        self.assertEqual(self.snapshot(),before)

    def cli_page(self,*args):
        import subprocess,sys
        return subprocess.run([sys.executable,'-B',str(Path(course.__file__).with_name('evidence.py')),
            '--course',str(self.f.path),'--lesson','lesson-01','--start','0','--end','30',
            *args],capture_output=True,timeout=10)

    def test_cli_snapshot_required_across_packet_replacement(self):
        args=['--kind','frame','--limit','1']
        first=json.loads(self.cli_page(*args).stdout)
        cursor=['--after',str(first['next_after'])]
        token=['--token',first['token']]
        second=json.loads(self.cli_page(*args,*cursor,*token).stdout)
        self.assertEqual(second['token'],first['token'])
        self.assertNotEqual(second['records'][0]['id'],first['records'][0]['id'])
        packet=self.expected[0]
        packet['frames'][1]['revision']='changed'
        self.f.save_packet(self.folders[0],packet)
        self.assertNotEqual(json.loads(self.cli_page(*args).stdout)['token'],first['token'])
        for option in ([],token):
            with self.subTest(option=option):
                failed=self.cli_page(*args,*cursor,*option)
                self.assertEqual((failed.returncode,failed.stdout),(2,b''))
                self.assertIn('token',json.loads(failed.stderr)['message'])

    def test_cli_unicode_wire_boundaries(self):
        from evidence_layer import encoded
        packet=self.expected[0]
        packet['frames'][0]['text']='Пример 🧪 "例"\n'
        self.f.save_packet(self.folders[0],packet)
        page=json.loads(self.cli_page('--kind','frame','--limit','1').stdout)
        self.assertEqual(page['records'][0]['preview'],packet['frames'][0]['text'])
        for args in (['--kind','frame','--limit','1'],
                     ['--record',page['records'][0]['id'],'--token',page['token']]):
            wire=encoded(json.loads(self.cli_page(*args).stdout))+b'\n'
            for delta in (0,-1,1):
                with self.subTest(delta=delta,lookup=args[0]):
                    result=self.cli_page(*args,'--budget',str(len(wire)+delta))
                    self.assertEqual(result.returncode,2 if delta<0 else 0)
                    self.assertEqual(result.stdout,b'' if delta<0 else wire)

    def test_code_identity_overlapping_windows_and_mapping_order(self):
        folder=self.f.directory/'code';folder.mkdir()
        for name in 'ab':(folder/(name+'.py')).write_text(name+'=1')
        with contextlib.redirect_stdout(io.StringIO()):
            course.attach(NS(**(vars(self.f.args)|dict(kind='code',source=str(folder),none=False,ref=None))))
        lesson=self.f.lesson/'lesson.json';data=course.read(lesson)
        data['code_stages']={name:dict(id=name,start=t,end=t+10,file=name+'.py',
            code_sha256=data['code']['content_sha256'],source_sha256=course.file_hash(self.f.video),
            match='partial',frames=[]) for name,t in [('a',0),('b',20)]}
        def identities(start,end):
            with build(self.f.path,'lesson-01',start=start,end=end) as c:
                token=c.seal();found={};after=0
                while True:
                    page=c.query(token,after=after,limit=1)
                    for row in page['records']:
                        if row['collection'] in ('files','stages'):
                            raw=c.resolve(token,row['id'])['raw']
                            found[row['collection'],raw['file']]=row['id']
                    after=page['next_after']
                    if after is None:return found
        lesson.write_text(json.dumps(data))
        left=identities(0,16);right=identities(14,30);both=identities(0,30)
        self.assertNotEqual(left['files','a.py'],right['files','b.py'])
        self.assertEqual(left|right,both)
        data['code_stages']=dict(reversed(data['code_stages'].items()))
        lesson.write_text(json.dumps(data))
        self.assertEqual(identities(0,30),both)

    def test_cli_byte_budget_splits_page_without_losing_last_record(self):
        args=['--kind','frame']
        full=self.cli_page(*args)
        expected=json.loads(full.stdout)
        size=len(full.stdout)-1
        first=self.cli_page(*args,'--budget',str(size))
        self.assertLessEqual(len(first.stdout),size)
        page=json.loads(first.stdout)
        self.assertEqual(len(page['records']),3)
        tail=self.cli_page(*args,'--token',page['token'],'--after',str(page['next_after']))
        last=json.loads(tail.stdout)
        self.assertIsNone(last['next_after'])
        self.assertEqual(page['records']+last['records'],expected['records'])
        exact=self.cli_page(*args,'--budget',str(len(full.stdout)))
        self.assertEqual(exact.stdout,full.stdout)
