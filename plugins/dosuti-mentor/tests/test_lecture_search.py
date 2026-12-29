import os
import sys
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import course
import lecture_search as ls
import lecture_ranges as lr
import test_lecture_ranges as fixtures
from evidence_layer import Conflict, Catalog, sha, encoded
import evidence_search as es
from russian_snowball import stem


class Corpus(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/'search'

    def test_snowball(self):
        for word,expected in [('важнейшими','важн'),('важностью','важност'),
                              ('валяются','валя'),('вагона','вагон'),('павла','павл'),
                              ('бегавшая','бега'),('Ёлки','елк'),('loadUserById','loadUserById')]:
            self.assertEqual(stem(word),expected,word)

    def test_overlap(self):
        with ls.open_index(self.root,'a') as index:
            for i in range(2):
                with Catalog('course') as c:
                    sid=c.source(str(i),'a'*64,'packet',{},['speech'])
                    c.record(sid,'speech',0,'speech',dict(text='индекс SQL'),start=299.5,end=300.5)
                    c.record(sid,'speech',1,'speech',dict(text='индекс SQL'),start=i*300+5,end=i*300+6)
                    c.seal()
                    index.add(c,lr.Span(i*300,(i+1)*300,600),str(i))
            index.seal('snapshot')
            r=index.query('индекс')
            self.assertEqual(len(r['hits']),3)
            self.assertEqual(sorted(x['count'] for x in r['hits']),[1,1,2])

    def test_ocr_projection_shards_do_not_duplicate_speech(self):
        with ls.open_index(self.root,'ocr-shards') as index:
            for n in range(2):
                with Catalog('course') as c:
                    sid=c.source('packet','a'*64,'packet',{},['speech'])
                    c.record(sid,'speech',0,'speech',dict(text='Java terms'),start=1,end=2)
                    sid=c.source('ocr/'+str(n),'b'*64,'ocr',{},['lines'])
                    c.record(sid,'lines',0,'ocr',dict(text='Java OCR '+str(n)))
                    c.seal()
                    index.add(c,lr.Span(0,10,10),'packet',ocr_only=bool(n))
            index.seal('snapshot')
            rows=index.query('Java',budget=12000)['hits']
            self.assertEqual(len(rows),3)
            self.assertTrue(all(x['count']==1 for x in rows))
            self.assertEqual({x['kind'] for x in rows},{'ocr','speech'})

    def test_global_bm25_delta_equals_independent_clean_oracle(self):
        def run(version,rebuild=False):
            with ls.open_index(self.root,'test',rebuild) as index, Catalog('test') as all_docs:
                for n,size in enumerate((16,2,7)):
                    texts=['SQL '+('index '*((i+n)%4+1))+('table '*(i+1)) for i in range(size)]
                    if n==1:texts[0]=version
                    with Catalog('test') as c:
                        for target in (c,all_docs):
                            sid=target.source(str(n),sha(encoded(texts)),'packet',{},['lines'])
                            for i,text in enumerate(texts):
                                target.record(sid,'lines',i,'speech',dict(text=text),start=n*300+i,end=n*300+i+.5)
                        c.seal()
                        index.add(c,lr.Span(n*300,(n+1)*300,900),str(n))
                index.seal(version)
                all_docs.seal()
                for q in ('index','SQL table','index SQL'):
                    result=index.query(q,limit=5,budget=16000)
                    oracle=es.search(all_docs,q,root=self.root.parent/'oracle',limit=5,budget=16000,rebuild=True)
                    self.assertEqual([x['id'] for x in result['hits']],[x['id'] for x in oracle['hits']])
                return index.query('index',limit=5,budget=16000),index.reused
        run('obsolete')
        delta,reused=run('SQL index')
        self.assertEqual(reused,2)
        clean,_=run('SQL index',True)
        self.assertEqual(delta,clean)

    def test_separate_morphology_budget_and_identity(self):
        with ls.open_index(self.root,'test') as index, Catalog('test') as c:
            sid=c.source('mixed','a'*64,'packet',{},['lines'])
            for i,text in enumerate(['индекс SQL','Индексов SQL','индексы SQL','java_id','java_ids']):
                c.record(sid,'lines',i,'speech',dict(text=text),start=i,end=i+1)
            c.seal()
            index.add(c,lr.Span(0,20,20),'packet')
            index.seal('current')
            result=index.query('индекс SQL')
            self.assertEqual([h['excerpt'] for h in result['hits']],['индекс SQL'])
            self.assertEqual({h['excerpt'] for h in result['morphology']},{'Индексов SQL','индексы SQL'})
            self.assertTrue(all(h['basis']=='russian_snowball' for h in result['morphology']))
            self.assertEqual(index.query('java_id')['morphology'],[])
            size=len(es.wire(result))
            self.assertEqual(index.query('индекс SQL',budget=size),result)
            small=index.query('индекс SQL',budget=size-1)
            self.assertEqual(small['hits'],result['hits'])
            self.assertTrue(small['more'])
            self.assertLessEqual(len(es.wire(small)),size-1)
            with self.assertRaises(ValueError):index.query('индекс SQL',budget=256)

    def test_identifier_cannot_poison_additional_matches(self):
        with ls.open_index(self.root,'test') as index, Catalog('test') as c:
            sid=c.source('mixed','a'*64,'packet',{},['lines'])
            for i,text in enumerate(['индекс','индексы','code_индекс']):
                c.record(sid,'lines',i,'speech',dict(text=text),start=i,end=i+1)
            c.seal()
            index.add(c,lr.Span(0,20,20),'packet')
            index.seal('current')
            self.assertEqual([x['excerpt'] for x in index.query('индексы')['morphology']],['индекс'])
            self.assertEqual(len(index.query('индекс индексы')['morphology']),2)

    def test_scope_and_lost_delivery(self):
        with Catalog('scope') as c:
            sid=c.source('a','1'*64,'packet',{},['lines'])
            c.record(sid,'lines',0,'speech',dict(text='JDBC'),start=1,end=2)
            c.seal()
            with self.assertRaises(KeyboardInterrupt):
                with ls.open_index(self.root,'test') as index:
                    index.add(c,lr.Span(0,10,10),'packet')
                    index.seal('current')
                    expected=index.query('JDBC')
                raise KeyboardInterrupt
            with ls.open_index(self.root,'test') as index:
                index.add(c,lr.Span(0,10,10),'packet')
                index.seal('current')
                self.assertEqual(index.query('JDBC'),expected)
                self.assertEqual(index.inserted,0)
            with self.assertRaises(Conflict),ls.open_index(self.root,'test') as index,Catalog('other') as other:
                index.add(c,lr.Span(0,10,20),'packet')
                other.seal()
                index.add(other,lr.Span(10,20,20),'other')


class Integration(unittest.TestCase):
    def setUp(self):
        f=self.f=fixtures.Fixture('test_resume_and_coverage')
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.execute()
        self.root=f.root/'search'
        self.args=f.args
        vars(self.args).update(query='test',generation=None,ocr={},budget=8192,limit=8,rebuild=False)
        self.note=Path(course.read(f.registry)['prepared_fragments'][0]['folder'])/'visual_notes.json'

    def ask(self):
        with patch.object(lr,'probe_media',return_value={'video':{'end':self.f.duration}}), \
             patch('model_readiness.checked_model',return_value={'fingerprint':self.f.model}), \
             patch.object(course,'prepare',side_effect=AssertionError('worker replay')):
            return ls.search(self.args,root=self.root,cache=self.f.cache)

    def test_both_clis_reject_invalid_interval_before_opening_index(self):
        import subprocess
        for step in ('0.25','0.499999','0','-1','nan','inf'):
            for script,options in ((lr,['--inspect']),(ls,['--query','test'])):
                with self.subTest(step=step,script=script.__name__):
                    cmd=[sys.executable,'-B',script.__file__,'--course',str(self.args.course),
                         '--lesson',self.args.lesson,'--model-path',str(self.args.model_path),
                         '--frame-every',step,*options]
                    result=subprocess.run(cmd,capture_output=True,timeout=10,
                                          env=dict(os.environ,HOME=str(self.f.root)))
                    self.assertEqual(result.returncode,2,result.stderr)
                    self.assertEqual(result.stdout,b'')
                    self.assertIn(b'finite number' if step in ('nan','inf') else b'0.5 seconds',
                                  result.stderr)
                    self.assertFalse((self.f.root/'.dosuti-lecture-search').exists())

    def test_invalid_rebuild_preserves_published_generation(self):
        old=self.ask()
        db=next(self.root.glob('*.sqlite3'))
        before=db.read_bytes()
        self.args.frame_every=.25
        self.args.rebuild=True
        with patch.object(ls,'open_index',side_effect=AssertionError('opened index before validation')):
            with self.assertRaisesRegex(ValueError,'0.5 seconds'):
                self.ask()
        self.assertEqual(db.read_bytes(),before)
        self.args.frame_every=10
        self.args.rebuild=False
        self.assertEqual(self.ask(),old)

    def test_selective_and_changed(self):
        result=self.ask()
        self.assertEqual(len(result['hits']),3)
        hit=result['hits'][-1]
        vars(self.args).update(detail=hit['id'],window=hit['window'],occurrence=0,generation=result['generation'])
        with patch.object(ls,'open_catalog',wraps=ls.open_catalog) as opened:
            found=ls.detail(self.args,root=self.root,cache=self.f.cache)
            self.assertEqual(found['raw']['text'],'test')
            self.assertEqual(opened.call_count,1)
        course.save(self.note,dict(observations=[dict(text='изменения')]))
        with self.assertRaises(Conflict):self.ask()
        self.args.generation=None
        self.assertNotEqual(self.ask()['generation'],result['generation'])
        self.args.generation=result['generation']
        with self.assertRaises(Conflict):ls.detail(self.args,root=self.root,cache=self.f.cache)

    def test_interruption_and_delta(self):
        old=self.ask()
        with patch.object(ls,'put',side_effect=AssertionError('reindex')):
            self.assertEqual(old,self.ask())
        course.save(self.note,dict(observations=[dict(text='новый запрос')]))
        with patch.object(ls.Index,'query',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):self.ask()
        with sqlite3.connect(next(self.root.glob('*.sqlite3'))) as db:
            self.assertEqual(db.execute('SELECT generation FROM state').fetchone()[0],old['generation'])
        db.close()
        self.args.query='запросы'
        with patch.object(ls,'put',wraps=ls.put) as puts:
            delta=self.ask()
            self.assertEqual(puts.call_count,1)
        self.assertEqual(delta['morphology'][0]['matched'],'запрос')
        self.args.rebuild=True
        self.assertEqual(self.ask(),delta)

    def test_early_input_changed_before_commit(self):
        old=self.ask()
        original=ls.Index.query
        def change(index,*args):
            result=original(index,*args)
            course.save(self.note,dict(observations=[dict(text='changed')]))
            return result
        with patch.object(ls.Index,'query',change),self.assertRaisesRegex(ValueError,'snapshot'):
            self.ask()
        self.assertNotEqual(old['generation'],self.ask()['generation'])

    def test_missing_and_corruption(self):
        old=self.ask()
        self.args.prompt='unprepared'
        with self.assertRaises(Conflict):self.ask()
        self.args.prompt=''
        db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
        db.execute("UPDATE items SET body='forged'")
        db.commit()
        db.close()
        with self.assertRaises(Conflict):self.ask()
        self.args.rebuild=True
        self.assertEqual(old,self.ask())

    def test_wal_reader_and_rejected_stale_detail(self):
        old=self.ask()
        db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
        try:
            db.execute('BEGIN')
            def generation():
                return db.execute('SELECT generation FROM state').fetchone()[0]
            self.assertEqual(generation(),old['generation'])
            course.save(self.note,dict(observations=[dict(text='изменённая версия')]))
            hit=next(x for x in old['hits'] if x['window']==0)
            vars(self.args).update(detail=hit['id'],window=0,occurrence=0,generation=old['generation'])
            with self.assertRaises(Conflict):ls.detail(self.args,root=self.root,cache=self.f.cache)
            self.args.generation=None
            new=self.ask()
            self.assertNotEqual(new['generation'],old['generation'])
            self.assertEqual(generation(),old['generation'])
            db.rollback()
            self.assertEqual(generation(),new['generation'])
        finally:
            db.close()

    def test_bad_ocr_and_morphology_damage(self):
        old=self.ask()
        self.args.ocr={8:['a'*64]}
        with self.assertRaises(Conflict):self.ask()
        self.args.ocr={}
        db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
        try:
            db.execute("UPDATE forms SET words='подмена'")
            db.commit()
        finally:db.close()
        with self.assertRaises(Conflict):self.ask()
        self.args.rebuild=True
        self.assertEqual(old,self.ask())


class Admission(unittest.TestCase):
    def setUp(self):
        import contextlib
        import io
        import imageio_ffmpeg
        import model_readiness
        import subprocess
        from types import SimpleNamespace
        step = 0.5
        write=Path.write_bytes
        def create(p,data):
            if p.name=='synthetic.mp4' and data==b'isolated source':
                subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-f','lavfi','-i','color=size=64x64:rate=1:duration=60',
                                '-c:v','libx264','-preset','ultrafast',str(p)],check=True)
                return p.stat().st_size
            return write(p,data)
        f=fixtures.Fixture('test_resume_and_coverage')
        with patch.object(Path,'write_bytes',create):
            f.setUp()
        self.addCleanup(f.doCleanups)
        args=SimpleNamespace(**(vars(f.args)|dict(frame_every=step,start=0.,duration=60.,model='small',import_prepared=None,
            rebuild=False,ocr={},generation=None,query='test',limit=8,budget=4096)))
        def worker(cmd,**options):
            f.simulate(cmd,**options)
            folder=Path(cmd[cmd.index('--output')+1]); path=folder/'manifest.json'
            data=course.read(path);data['extraction']['frame_every']=step;course.save(path,data)
        model=f.args.model_path
        (model/'model.bin').write_bytes(b'fixture')
        (model/'vocabulary.txt').write_text('test')
        course.save(model/'config.json',dict(lang_ids=[1]))
        course.save(model/'tokenizer.json',dict(model=dict(vocab={'test':1})))
        f.model=model_readiness.checked_model(model)['fingerprint']
        with contextlib.redirect_stdout(io.StringIO()), patch.object(course,'preparation_run',side_effect=worker):
            course.prepare(args)
        self.base = ['--course',str(args.course),'--lesson',args.lesson]
        self.media = ['--model-path',str(model),'--frame-every',str(step)]
        self.home = f.root
        self.index = f.root/'.dosuti-lecture-search'

    def cli(self, module, args, success=False):
        import subprocess
        result = subprocess.run([sys.executable,'-B',module.__file__,*args], timeout=15,
                                env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        self.assertEqual(result.returncode, 0 if success else 2, (args,result.stderr))
        if success:
            return json.loads(result.stdout)
        self.assertEqual(result.stdout,b'')
        self.assertTrue(result.stderr)
        self.assertNotIn(b'Traceback',result.stderr)

    def test_modes_and_boundaries(self):
        base = self.base + self.media
        self.assertTrue(self.cli(lr,base+['--inspect','--details'],True)['technical_complete'])
        self.cli(lr,base+['--cpu-mode','economy'],True)
        for extra in (['--inspect','--cpu-mode','standard'],['--cpu-mode','fast'],
                      ['--inspect','--inspect'],['--query','test'],['--audio-track','-1'],
                      ['--audio-channel','8'],['--language',''],['--audio-track','0'],
                      ['--audio-channel','0']):
            with self.subTest(extra=extra):
                self.cli(lr,base+extra)
        self.assertFalse(self.index.exists())
        found = self.cli(ls,base+['--query','test','--limit','1','--budget','262144'],True)
        hit = found['hits'][0]
        token = ['--generation',found['generation']]
        self.cli(ls,base+token+['--query','absent','--limit','50','--budget','256','--rebuild'],True)
        detail = self.base+token+['--window',str(hit['window']),'--detail',hit['id']]
        value = self.cli(ls,detail+['--occurrence','0','--budget','262144'],True)
        self.assertEqual(value['raw']['text'],'test')
        before = self.files()
        for extra in (['--occurrence','1'],['--budget','256']):
            self.cli(ls,detail+extra)
            self.assertEqual(before,self.files())

    def files(self):
        return {p.name:p.read_bytes() for p in self.index.iterdir()}

    def test_rejected_matrix_is_side_effect_free(self):
        token = 'a'*64
        base = self.base + self.media
        query = base + ['--query','test']
        detail = self.base + ['--detail',token,'--generation',token,'--window','0']
        cases = [detail,base, self.base+['--query','test'], self.base+['--detail',token],
                 self.base+['--detail',token,'--generation',token],
                 self.base+['--detail',token,'--window','0'],
                 self.base+['--detail','bad','--generation',token,'--window','0'],
                 self.base+['--detail',token,'--generation',token,'--window','-1'],
                 self.base+['--detail',token,'--generation',token,'--window',str(2**63)],
                 ['--course','','--lesson','one',*self.media,'--query','test'],
                 ['--course',self.base[1],'--lesson','../one',*self.media,'--query','test'],
                 self.base+['--model-path','','--query','test'],
                 self.base+['--model-path','missing','--query','test']]
        cases += [base+['--query',q] for q in ('','***','a'*513,' '.join(map(str,range(17))))]
        cases += [query+extra for extra in (
            ['--audio-track','-1'],['--audio-channel','-1'],['--audio-channel','8'],
            ['--audio-track','0'],['--audio-channel','0'],['--language',' '],
            ['--window','0'],['--occurrence','0'],['--generation','bad'],['--detail',token],
            ['--limit','0'],['--limit','51'],['--budget','255'],['--budget','262145'],
            ['--ocr=-1:'+token],['--ocr','1:'+token],['--ocr','0:'+token],['--ocr','0:x'],['--ocr','x'],
            ['--ocr','0:'+token]*2,['--ocr',str(2**63)+':'+token],
            ['--query','test'],['--lim','1'],['--limit','0','--limit','8'],
            ['--inspect'],['--cpu-mode','standard'],['--details'],['--prompt','changed'])]
        cases += [detail+extra for extra in (
            ['--model-path',self.media[1]],['--language','ru'],['--prompt',''],
            ['--audio-track','0'],['--audio-channel','0'],['--frame-every','10'],
            ['--limit','8'],['--ocr','0:'+token],['--occurrence','-1'],
            ['--occurrence',str(2**63)],['--budget','255'],['--budget','262145'])]
        for warm in (False,True):
            if warm:
                saved = self.cli(ls,query,True)
                before = self.files()
            for extra in ([],['--rebuild']):
                for args in cases:
                    with self.subTest(warm=warm,args=args,extra=extra):
                        self.cli(ls,args+extra)
                        if warm:
                            self.assertEqual(self.files(),before)
                        else:
                            self.assertFalse(self.index.exists())
            if warm:
                self.assertEqual(self.cli(ls,query,True),saved)

    def test_path_rejections_never_open_search_database(self):
        from types import SimpleNamespace
        course_dir = Path(self.base[1])
        lesson = course_dir/'lessons'/self.base[3]
        model = Path(self.media[1])
        cache = self.home/'.dosuti-evidence-v1'
        other = self.home/'other'
        other.mkdir(mode=0o700)
        link = self.home/'linked'
        link.symlink_to(other, target_is_directory=True)
        wrong = self.home/'plain'
        wrong.write_bytes(b'foreign')
        invalid = [course_dir, course_dir/'new', self.home, self.index, self.index/'new',
                   self.home/'missing'/'cache', link, link/'child', wrong, wrong/'child',
                   model, self.home/'other'/'..'/'new']
        query = self.base+self.media+['--query','test']
        def reject(args, *, root=self.index, evidence=cache, detail=False):
            with patch.object(ls,'_open_private',side_effect=AssertionError('SQLite opened')) as opened, \
                 patch.object(ls,'open_index',side_effect=AssertionError('writer opened')) as writer:
                with self.assertRaises((ValueError,OSError)):
                    (ls.detail if detail else ls.search)(args,root=root,cache=evidence)
                opened.assert_not_called()
                writer.assert_not_called()

        args = SimpleNamespace(course=course_dir,lesson=lesson.name,model_path=model,
            frame_every=.5,audio_track=None,audio_channel=None,language='ru',prompt='',
            generation=None,ocr={},budget=4096,limit=8,query='test',rebuild=False)
        for warm in (False,True):
            if warm:
                saved = self.cli(ls,query,True)
                before = self.files()
                hit = saved['hits'][0]
                detail = SimpleNamespace(**(vars(args) | dict(generation=saved['generation'],
                    window=hit['window'],detail=hit['id'],occurrence=0,rebuild=False)))
            for rebuild in (False,True):
                args.rebuild = rebuild
                for bad in invalid:
                    with self.subTest(warm=warm,rebuild=args.rebuild,bad=bad):
                        reject(args,evidence=bad)
                        if warm and bad != model:
                            reject(detail,evidence=bad,detail=True)
                for bad in (course_dir,course_dir/'new',cache,link,link/'index',wrong):
                    reject(args,root=bad)
                for folder in (lesson,course_dir/'lessons',model):
                    moved = folder.with_name('held')
                    folder.rename(moved)
                    try:
                        for replacement in ('missing','symlink','file'):
                            if replacement == 'symlink':
                                folder.symlink_to(moved,target_is_directory=True)
                            if replacement == 'file':
                                folder.write_bytes(b'not a directory')
                            try:
                                reject(args)
                                if warm and folder != model:
                                    reject(detail,detail=True)
                            finally:
                                if replacement != 'missing':
                                    folder.unlink()
                    finally:
                        moved.rename(folder)
                if warm:
                    self.assertEqual(self.files(),before)
                else:
                    self.assertFalse(self.index.exists())
        self.assertEqual(wrong.read_bytes(),b'foreign')
        self.assertEqual(self.cli(ls,query,True),saved)

    def test_bad_cache_entries_and_permissions_before_sqlite(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io
        query = self.base+self.media+['--query','test']
        saved = self.cli(ls,query,True)
        hit = saved['hits'][0]
        detail = self.base+['--detail',hit['id'],'--window',str(hit['window']),
                            '--generation',saved['generation']]
        cache = self.home/'.dosuti-evidence-v1'
        before = self.files()
        def denied():
            for argv in (query,query+['--rebuild'],detail):
                with patch.object(Path,'home',return_value=self.home), \
                     patch.object(sys,'argv',['lecture_search',*argv]), \
                     patch.object(ls,'_open_private',side_effect=AssertionError('DB opened')) as opened, \
                     redirect_stdout(io.StringIO()) as out,redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ls.main(),2)
                    opened.assert_not_called()
                    self.assertFalse(out.getvalue())
                    self.assertTrue(err.getvalue())
        for folder in (cache,self.index):
            entry = folder/'unsafe.sqlite3-wal'
            for make in (lambda:os.mkfifo(entry),lambda:entry.symlink_to(self.home/'absent'),
                         lambda:os.link(self.home/'synthetic.mp4',entry)):
                make()
                try:
                    denied()
                finally:
                    entry.unlink()
            mode = folder.stat().st_mode
            try:
                folder.chmod(0o755)
                denied()
                folder.chmod(0o500)
                denied()
            finally:
                folder.chmod(mode)
        self.assertEqual(self.files(),before)
        self.assertEqual(self.cli(ls,query,True),saved)
