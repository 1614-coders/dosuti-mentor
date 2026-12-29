import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
import subprocess
import os
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import course
import evidence_search as search
from evidence_layer import Catalog, Conflict, encoded, sha
from evidence_store import open_catalog
import test_evidence_intake


def sample(n=0, scope='java', extra=''):
    c = Catalog(scope)
    src = c.source('packet','a'*64,'packet',{},['lines'])
    texts = [
        ('speech','Индекс базы данных SQL ускоряет поиск по таблице'),
        ('speech','Индекс массива Java начинается с нуля'),
        ('ocr','SELECT customer_id FROM Orders WHERE order_id = 7'),
        ('code_stage','HashMap.computeIfAbsent(key, loadUserById)'),
        ('review','Внешнее соединение LEFT JOIN в PostgreSQL'),
        ('uncertainty','Проверить ArrayList и NullPointerException'),
        ('speech','Ёмкость очереди и потоки Java'),
    ]
    ids = []
    for i,(kind,body) in enumerate(texts):
        ids.append(c.record(src,'lines',i,kind,dict(text=body),start=i,end=i+1))
    frame=c.record(src,'lines',7,'frame',dict(file='a.jpg'),start=2,image=b'image')
    c.edge(ids[2],frame,'ocr_of','candidate',{})
    for i in range(n):
        c.record(src,'lines',i+8,'speech',dict(text=f'Запись {i} о вводе и выводе данных'))
    if extra:
        src=c.source('note',sha(extra.encode()),'notes',{},['notes'])
        c.record(src,'notes',0,'review',dict(text=extra))
    c.seal()
    return c, ids


class Search(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'index'

    def ask(self,c,q,**kw):
        return search.search(c,q,root=self.root,**kw)

    def test_canonical_unicode_both_directions(self):
        import unicodedata
        for word in ('Край','Ёмкость','Café','Ångström','résumé_id','한글','Straße'):
            for form in ('NFC','NFD'):
                original=unicodedata.normalize(form,word)
                with self.subTest(word=word,form=form), Catalog('canonical') as c:
                    text='prefix '*75 + original + ' Java'
                    sid=c.source('lecture',sha(encoded(text)),'packet',{},['speech'])
                    rid=c.record(sid,'speech',0,'speech',dict(text=text),start=5,end=6)
                    token=c.seal()
                    for q in (word,unicodedata.normalize('NFD',word),word.upper()):
                        hit=self.ask(c,q)['hits'][0]
                        self.assertEqual((hit['id'],hit['source'],hit['start']),(rid,sid,5))
                        self.assertIn(original,hit['excerpt'])
                        self.assertIn(hit['excerpt'],text)
                        self.assertEqual(c.resolve(token,rid)['raw']['text'],text)

    def test_real_cli_canonical_and_detail(self):
        import test_context
        case=test_context.ContextRegression()
        case.setUp()
        self.addCleanup(case.tearDown)
        original='Краи\u0306 Java'
        case.add('window',0,20,[(5,6,original)],[])
        def cli(*args):
            cmd=[sys.executable,search.__file__,'--course',str(case.path),'--lesson','lesson-01',
                 '--start','0','--end','20',*args]
            return json.loads(subprocess.check_output(cmd,env=dict(os.environ,HOME=str(case.directory)),timeout=15))
        a=cli('--query','Край')
        self.assertEqual(a,cli('--query','Краи\u0306'))
        hit=a['hits'][0]
        self.assertIn(original,hit['excerpt'].splitlines())
        self.assertEqual(cli('--detail',hit['id'],'--token',a['token'])['raw']['text'],original)

    def test_v1_projection_cannot_be_a_v2_hit(self):
        from evidence_store import _open_private
        from contextlib import closing
        with Catalog('migration') as c:
            sid=c.source('lecture','b'*64,'packet',{},['speech'])
            original='Краи\u0306'
            rid=c.record(sid,'speech',0,'speech',dict(text=original))
            token=c.seal()
            namespace=sha(encoded(['fts-v1',c.scope,c.scope,0.0,1e30]))
            with closing(_open_private(self.root,namespace,application=search.APP)) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(search.STATE)
                db.execute(search.DDL)
                db.execute(f'PRAGMA application_id={search.APP}')
                db.execute('PRAGMA user_version=1')
                fp=sha(encoded(dict(text=original)))
                db.execute('INSERT INTO docs VALUES(?,?,?,?)',(original,'',rid,fp))
                db.execute('SAVEPOINT postings')
                db.execute('RELEASE postings')
                db.execute('INSERT INTO state VALUES(?,?,?)',(namespace,token,search.checksum(db,namespace,token)))
                db.commit()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM docs WHERE docs MATCH 'край'").fetchone()[0],0)
            old=self.root/(namespace+'.sqlite3')
            before=old.read_bytes()
            with patch.object(search,'insert',wraps=search.insert) as insert:
                first=self.ask(c,'Край')
                self.assertEqual(first['hits'][0]['id'],rid)
                self.assertEqual(first,self.ask(c,original))
                self.assertEqual(insert.call_count,1)
            self.assertEqual(old.read_bytes(),before)
            self.assertEqual(len(list(self.root.glob('*.sqlite3'))),2)

    def test_cli_source_spans_and_byte_budget(self):
        import test_context
        case=test_context.ContextRegression()
        case.setUp()
        self.addCleanup(case.tearDown)
        rows=[
            ('пояснение—'*40,'Край','Край'),
            ('ß…'*260,'Cafe\u0301','CAFÉ'),
            ('е\u0308🔥'*190,'Краи\u0306ний','крайний'),
            ('각\u200b'*180,'Straße','STRASSE'),
            ('foo_bar_'*55,'userId','user'),
            ('loadValue'*52,'HTTPServer','HTTP'),
            ('пример、'*90,'re\u0301sume\u0301_id','résumé_id'),
            ('xx|ß→'*95,'a\u0315\u0300bc','à\u0315bc'),
            ('ab::'*125,'Z'*235,'Z'*235),
        ]
        lines=[(i,i+.75,prefix+original+' конец') for i,(prefix,original,_) in enumerate(rows)]
        case.add('group',0,20,lines,[])
        def cli(*args,code=0):
            cmd=[sys.executable,search.__file__,'--course',str(case.path),'--lesson','lesson-01',
                 '--start','0','--end','20',*args]
            r=subprocess.run(cmd,capture_output=True,env=dict(os.environ,HOME=str(case.directory)),timeout=15)
            self.assertEqual(r.returncode,code,r.stderr)
            if code:self.assertEqual(r.stdout,b'')
            return r.stdout
        for i,(_,original,q) in enumerate(rows):
            with self.subTest(query=q):
                raw=cli('--query',q)
                result=json.loads(raw)
                hit,=result['hits']
                self.assertIn(original,hit['excerpt'])
                self.assertLessEqual(len(hit['excerpt']),240)
                self.assertIn(hit['excerpt'],lines[i][2])
                self.assertEqual((hit['start'],hit['end']),lines[i][:2])
                detail=json.loads(cli('--detail',hit['id'],'--token',result['token']))
                self.assertEqual(detail['raw']['text'],lines[i][2])
                self.assertEqual(detail['source'],hit['source'])
                self.assertEqual(cli('--query',q,'--budget',str(len(raw))),raw)
                cli('--query',q,'--budget',str(len(raw)-1),code=2)

    def test_quality(self):
        c,ids=sample()
        with c:
            for q,i in [('индекс SQL',0),('ИНДЕКС Java',1),('customer_id',2),
                        ('computeIfAbsent',3),('load user',3),('LEFT JOIN',4),
                        ('null pointer',5),('емкость',6)]:
                with self.subTest(q=q):
                    self.assertEqual(self.ask(c,q)['hits'][0]['id'],ids[i])
            self.assertEqual({x['id'] for x in self.ask(c,'индекс')['hits']},set(ids[:2]))
            self.assertFalse(self.ask(c,'unknown OR Java')['hits'])
            with self.assertRaises(ValueError):self.ask(c,'***')

    def test_links_and_budget(self):
        c,ids=sample()
        with c:
            r=self.ask(c,'customer_id')
            self.assertEqual(r['hits'][0]['related'][0]['kind'],'frame')
            self.assertEqual(r['hits'][0]['related'][0]['confidence'],'candidate')
            size=len(search.wire(r))
            self.assertEqual(search.wire(self.ask(c,'customer_id',budget=size)),search.wire(r))
            with self.assertRaises(ValueError):self.ask(c,'customer_id',budget=size-1)
            self.assertLessEqual(len(search.wire(self.ask(c,'индекс',budget=700))),700)
            with self.assertRaises(Conflict):self.ask(c,'Java',token='bad')

    def test_incremental_recovery_isolation(self):
        a,_=sample()
        b,_=sample(extra='newSymbol')
        other,_=sample(scope='other')
        with a,b,other:
            self.ask(a,'Java')
            with patch.object(search,'insert',side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):self.ask(b,'newSymbol')
            with patch.object(search,'insert',wraps=search.insert) as insert:
                self.assertFalse(self.ask(a,'newSymbol')['hits'])
                self.assertTrue(self.ask(b,'newSymbol')['hits'])
                self.assertEqual(insert.call_count,1)
            self.assertFalse(self.ask(other,'newSymbol')['hits'])
            self.assertFalse(self.ask(a,'newSymbol')['hits'])

    def test_damage(self):
        c,_=sample()
        with c:
            first=self.ask(c,'Java')
            db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
            try:
                db.execute("UPDATE docs SET body='forged'")
                db.commit()
            finally:db.close()
            with self.assertRaises(Conflict):self.ask(c,'forged')
            self.assertEqual(first,self.ask(c,'Java',rebuild=True))

    def test_existing_code_and_ocr_paths(self):
        def indexed(root,lesson,**opts):
            c=open_catalog(root,lesson,cache=self.root.parent/'evidence',**opts)
            try:
                ocr=bool(opts.get('ocr_keys'))
                hits=self.ask(c,'x 1')['hits']
                wanted='ocr' if ocr else 'code_snapshot'
                row=next(x for x in hits if x['kind']==wanted)
                if ocr:
                    self.assertIn('frame',[x['kind'] for x in row['related']])
                else:
                    stage=self.ask(c,'Observed')['hits'][0]
                    kinds={x['relation'] for x in stage['related']}
                    if 'stale_source' in kinds:
                        self.assertEqual(row['related'],[])
                    else:
                        self.assertIn('code_stage',[x['kind'] for x in row['related']])
                        self.assertIn('screen_code',kinds)
                self.assertEqual(c.resolve(c.seal(),row['id'])['kind'],wanted)
                return c
            except BaseException:
                c.close()
                raise
        for name in ('test_screen_receipt_and_ocr_preserve_originals',
                     'test_code_snapshot_stage_links_and_history_unchanged'):
            case=test_evidence_intake.EvidenceIntake(name)
            with self.subTest(name=name),patch.object(test_evidence_intake,'build',indexed):
                case.setUp()
                try:getattr(case,name)()
                finally:case.doCleanups()

    def test_real_cli_and_updated_notes(self):
        case=test_evidence_intake.EvidenceIntake()
        case.setUp()
        self.addCleanup(case.doCleanups)
        path=case.f.lesson/'lesson.json'
        data=course.read(path)
        data['term_notes']={'one':dict(term='Абстракция',asr_text='Explain a',notes='класс',
                                        start=9,end=30,basis='hypothesis',id='one')}
        course.save(path,data)
        before=case.snapshot()
        def cli(q,*args,ok=True,detail=False):
            cmd=[sys.executable,search.__file__,'--course',str(case.f.path),'--lesson','lesson-01',
                 '--start','0','--end','30','--detail' if detail else '--query',q,*args]
            r=subprocess.run(cmd,capture_output=True,timeout=15,env=dict(os.environ,HOME=str(case.f.directory)))
            self.assertEqual(r.returncode,0 if ok else 2,r.stderr)
            if not ok:
                self.assertEqual(r.stdout,b'')
                return
            self.assertEqual(search.wire(json.loads(r.stdout)),r.stdout)
            return r.stdout
        raw=cli('абстракция')
        result=json.loads(raw)
        self.assertEqual(result['hits'][0]['status'],'interpretation_requires_review')
        rid=result['hits'][0]['id']
        cli(rid,detail=True,ok=False)
        self.assertEqual(json.loads(cli(rid,'--token',result['token'],detail=True))['raw']['term'],'Абстракция')
        self.assertEqual(cli('абстракция','--budget',str(len(raw))),raw)
        cli('абстракция','--budget',str(len(raw)-1),ok=False)
        self.assertEqual(case.snapshot(),before)
        self.assertTrue(any(x['related'] for x in json.loads(cli('Explain'))['hits'] if x['kind']=='speech'))
        course.save(case.folders[0]/'visual_notes.json',dict(observations=[dict(text='JDBC драйвер')]))
        cli('JDBC','--token',result['token'],ok=False)
        self.assertEqual(json.loads(cli('JDBC'))['hits'][0]['kind'],'review')
        (case.folders[0]/'frames/0.jpg').write_bytes(b'damaged')
        cli('JDBC',ok=False)

    def test_postings_damage_and_rebuild(self):
        c,_=sample()
        with c:
            expected=self.ask(c,'Java')
            db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
            try:
                db.execute('DELETE FROM docs_data WHERE id>10')
                db.commit()
            finally:db.close()
            with self.assertRaises((Conflict,sqlite3.DatabaseError)):self.ask(c,'Java')
            self.assertEqual(self.ask(c,'Java',rebuild=True),expected)

    def test_rank_and_cap(self):
        c,_=sample(extra='Java '+'введение '*100)
        with c:
            result=self.ask(c,'Java',limit=1)
            self.assertTrue(result['more'])
            self.assertEqual(result['hits'][0]['kind'],'speech')
            self.assertEqual(result,self.ask(c,'Java',limit=1))

    def test_isolated_window_and_detail(self):
        c,ids=sample()
        with c:
            t=self.ask(c,'SQL')['token']
            self.assertEqual(search.detail(c,t,ids[0],0,10,4096)['raw']['text'].split()[0],'Индекс')
            with self.assertRaises(Conflict):search.detail(c,'wrong',ids[0],0,10,4096)
            search.search(c,'SQL',root=self.root,start=0,end=10)
            self.assertEqual(len(list(self.root.glob('*.sqlite3'))),2)

    def test_foreign_db_not_reset(self):
        c,_=sample()
        with c:
            self.ask(c,'Java')
            db=sqlite3.connect(next(self.root.glob('*.sqlite3')))
            try:
                db.execute('PRAGMA application_id=42')
                db.commit()
                with self.assertRaises(Conflict):self.ask(c,'Java',rebuild=True)
                self.assertEqual(db.execute('PRAGMA application_id').fetchone()[0],42)
            finally:db.close()

    def test_concurrent_processes(self):
        case=test_evidence_intake.EvidenceIntake()
        case.setUp()
        self.addCleanup(case.doCleanups)
        cmd=[sys.executable,search.__file__,'--course',str(case.f.path),'--lesson','lesson-01',
             '--start','0','--end','30','--query','Explain']
        children=[]
        try:
            for _ in range(3):
                children.append(subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                                 env=dict(os.environ,HOME=str(case.f.directory))))
            results=[p.communicate(timeout=20) for p in children]
            self.assertEqual([p.returncode for p in children],[0]*3,results)
            self.assertEqual(len({out for out,err in results}),1)
            self.assertTrue(json.loads(results[0][0])['hits'])
        finally:
            for process in children:
                if process.poll() is None:process.kill()
                process.wait(timeout=5)
