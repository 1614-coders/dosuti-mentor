import unittest
from evidence_layer import Catalog
import evidence_search as es
import lecture_search as ls

class BatchMetadata(unittest.TestCase):
 def test_matches_individual_queries_with_many_edges(self):
  with Catalog('course') as c:
   sid=c.source('packet','a'*64,'packet',{},['speech'])
   ids=[c.record(sid,'speech',i,'speech',dict(text='Java SQL'),start=i,end=i+1) for i in range(8)]
   for peer in ids[1:]:
    c.edge(ids[0],peer,'example','source_assertion',dict(note='link'))
   token=c.seal()
   entries=list(es.entries(c,{}))
   expected=[es.describe(c,{},token,rid,fp) for rid,fp in entries]
   self.assertEqual(list(ls.describe_batch(c,{},token,entries)),expected)

 def test_tokenization_preserves_exact_and_morphological_terms(self):
  from unittest.mock import patch
  import sqlite3
  db=sqlite3.connect(':memory:')
  for statement in ls.DDL.values():db.execute(statement)
  body='Переменные loadUserById SQL переменными'
  with patch.object(es,'tokens',wraps=es.tokens) as tokens:
   ls.put(db,'id',body)
   # aliases calls tokens on identifier pieces, while the full body is tokenized once.
   self.assertEqual(sum(call.args==(body,) for call in tokens.call_args_list),1)
  self.assertEqual(db.execute('SELECT body FROM items').fetchone()[0],body)
  db.close()

class PinnedHashReuse(unittest.TestCase):
 def test_reuse_within_fence_rejects_mutation_and_wrong_hash(self):
  import tempfile
  from pathlib import Path
  from evidence_intake import Reads
  from lecture_snapshot import Fence
  from evidence_layer import sha
  with tempfile.TemporaryDirectory() as root:
   path=Path(root).resolve()/'source'
   path.write_bytes(b'original')
   with Fence() as fence,fence.collecting():
    with Reads() as reads:reads.read(path,retain=False)
    with Reads() as reads:
     self.assertEqual(reads.read(path,retain=False),sha(b'original'))
     self.assertEqual(reads.read_bytes,0)
     with self.assertRaises(ValueError):reads.read(path,expected='f'*64,retain=False)
    path.write_bytes(b'changed')
    with self.assertRaises(ValueError),Reads() as reads:reads.read(path,retain=False)
   with Fence() as fence,fence.collecting(),Reads() as reads:
    reads.read(path,retain=False)
    self.assertGreater(reads.read_bytes,0)
