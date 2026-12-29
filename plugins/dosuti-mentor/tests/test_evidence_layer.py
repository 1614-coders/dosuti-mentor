import json,unittest
from evidence_layer import Catalog,Conflict

class EvidenceContract(unittest.TestCase):
    def setUp(self):self.c=Catalog('course-A/lesson');self.addCleanup(self.c.close)
    def source(self,key='packet',version='a'*64):return self.c.source(key,version,'packet',dict(source='video'),['frames','speech'])
    def test_lossless_duplicate_objects_distinct_occurrences(self):
        s=self.source();raw=[dict(id='x',t=10,in_window=False,extra=None),dict(id='y',t=10,unknown={'origin':['v']})]
        ids=[self.c.record(s,'frames',i,'frame',r,start=10,image=b'one-image') for i,r in enumerate(raw)]
        self.assertNotEqual(*ids);token=self.c.seal();v=self.c.query(token)
        self.assertEqual(len(v['images']),1);self.assertEqual(len(v['records']),2)
        self.assertEqual([self.c.resolve(token,r['id'])['raw'] for r in v['records']],raw)
        self.assertEqual(self.c.restore_source(token,s),dict(source='video',frames=raw,speech=[]))
        self.assertEqual(self.c.stats()['image_objects'],1)
    def test_versions_scope_and_reused_local_id_do_not_merge(self):
        x=self.c.record(self.source(),'frames',0,'frame',dict(id='same'),start=2,image=b'x')
        y=self.c.record(self.source(version='b'*64),'frames',0,'frame',dict(id='same'),start=2,image=b'x')
        self.assertNotEqual(x,y);token=self.c.seal()
        with Catalog('course-B/lesson') as other:
            with self.assertRaises(Conflict):other.query(token)
    def test_typed_links_do_not_claim_meaning(self):
        s=self.source();x=self.c.record(s,'frames',0,'frame',dict(id='f'),start=2,image=b'x')
        y=self.c.record(s,'speech',0,'speech',dict(text='x'),start=1,end=3)
        self.c.edge(y,x,'temporal','candidate',dict(method='overlap'))
        token=self.c.seal();v=self.c.resolve(token,y)
        self.assertEqual(v['edges'][0]['confidence'],'candidate')
        self.assertNotIn('teaching_ready',v)
    def test_token_staleness_no_mutation_after_seal(self):
        s=self.source();self.c.record(s,'frames',0,'frame',{},image=b'x');token=self.c.seal()
        with self.assertRaises(Conflict):self.c.query('0'*64)
        with self.assertRaises(Conflict):self.c.source('new','c'*64,'packet',{},[])
        self.assertEqual(token,self.c.seal())
    def test_pagination_roundtrip_and_bytes_chunks(self):
        s=self.source();ids=[self.c.record(s,'frames',i,'frame',dict(id=i),start=i,image=b'one') for i in range(5)]
        t=self.c.seal();a=self.c.query(t,limit=2);b=self.c.query(t,after=a['next_after'],limit=3)
        self.assertEqual([x['id'] for x in a['records']+b['records']],ids)
        h=a['images'][0]['object'];chunk=self.c.object_chunk(t,h,0,2)
        import base64
        nxt=self.c.object_chunk(t,h,chunk['next_offset'],2)
        self.assertEqual(base64.b64decode(chunk['base64'])+base64.b64decode(nxt['base64']),b'one')
    def test_oversized_raw_can_be_fetched_without_full_context(self):
        s=self.source();x=self.c.record(s,'speech',0,'speech',dict(text='x'*300000),start=0,end=1)
        t=self.c.seal();self.assertLess(len(json.dumps(self.c.query(t))),3000)
        with self.assertRaisesRegex(ValueError,'budget'):self.c.resolve(t,x)
    def test_reject_bad_time_duplicate_and_missing_links(self):
        s=self.source();self.c.record(s,'frames',0,'frame',dict(id='x'))
        with self.assertRaises(Conflict):self.c.record(s,'frames',0,'frame',dict(id='changed'))
        with self.assertRaises(ValueError):self.c.record(s,'speech',0,'speech',{},start=float('nan'))
        with self.assertRaises(ValueError):self.c.edge('absent','absent','related','candidate',{})
    def test_bounds_and_no_sql_file_fallback(self):
        import sqlite3
        with self.assertRaises(sqlite3.DatabaseError):self.c._db.execute("ATTACH ':memory:' AS other")
        with self.assertRaises(ValueError):self.c._put(b'x'*(8*1024*1024+1))
    def test_small_page_budget_has_no_lost_records(self):
        s=self.source();ids=[self.c.record(s,'speech',i,'speech',dict(text=str(i)*200),start=i,end=i+1) for i in range(20)]
        t=self.c.seal();after=0;found=[]
        for n in range(30):
            page=self.c.query(t,after=after,limit=20,budget=1500)
            self.assertLessEqual(len(json.dumps(page,separators=(',',':')).encode()),1500)
            found.extend(x['id'] for x in page['records'])
            if page['next_after'] is None:break
            self.assertGreater(page['next_after'],after);after=page['next_after']
        self.assertEqual(found,ids)
    def test_json_roundtrip_order_different_hashes_and_partial_fetch(self):
        s=self.source();ids=[self.c.record(s,'frames',i,'frame',dict(id='same',nested=[i,None]),start=10,image=image) for i,image in enumerate((b'x',b'x!',b'x'))]
        token=self.c.seal();page=json.loads(json.dumps(self.c.query(token)))
        self.assertEqual(len(page['images']),2);self.assertEqual([x['id'] for x in page['records']],ids)
        first=page['images'][0]['object'];again=self.c.query(token,known_objects=[first])
        self.assertEqual(len(again['images']),1)
        for i,row in enumerate(page['records']):self.assertEqual(self.c.resolve(token,row['id'])['raw']['nested'],[i,None])

    def test_many_relations_paginate_and_origins_remain_retrievable(self):
        s=self.source();root=self.c.record(s,'speech',0,'speech',{'text':'anchor'})
        for i in range(120):
            target=self.c.record(s,'frames',i,'frame',{'id':i},image=b'x')
            self.c.edge(root,target,'related','candidate',dict(ordinal=i))
        token=self.c.seal();detail=self.c.resolve(token,root)
        self.assertEqual(len(detail['edges']),50);self.assertIsNotNone(detail['edges_next_after'])
        after='';edges=[]
        for n in range(10):
            page=self.c.relations(token,root,after=after,limit=20);edges+=page['edges']
            if page['next_after'] is None:break
            after=page['next_after']
        self.assertEqual(len({x['id'] for x in edges}),120)
        import base64
        origins=[json.loads(base64.b64decode(self.c.object_chunk(token,x['origin_object'])['base64'])) for x in edges]
        self.assertEqual({x['ordinal'] for x in origins},set(range(120)))
