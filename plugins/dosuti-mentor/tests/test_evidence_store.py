"""Public snapshot behaviour with on-disk fixtures, real SQLite and processes."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_context
import course
from evidence_intake import build
from evidence_store import open_catalog, Conflict


class Store(unittest.TestCase):
    def setUp(self):
        self.f = test_context.ContextRegression()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.root = self.f.directory / 'private'
        self.folder = self.f.add('first', 0, 10, [(1, 4, 'Привет')], [(2, b'x')])
        self.options = dict(start=0, end=50)

    def open(self, **kw):
        return open_catalog(self.f.path, 'lesson-01', cache=self.root, **self.options, **kw)

    def compare(self, c):
        with build(self.f.path, 'lesson-01', **self.options) as clean:
            self.assertEqual(c.seal(), clean.seal())
            self.assertEqual(c.query(c.seal()), clean.query(clean.seal()))
            self.assertEqual(c.stats(), clean.stats())
            for row in clean.query(clean.seal())['records']:
                self.assertEqual(c.resolve(c.seal(), row['id']), clean.resolve(clean.seal(), row['id']))

    def test_build_hit_increment_and_version(self):
        with self.open() as first:
            self.compare(first)
            old = first.seal()
        with patch('evidence_store.build', side_effect=AssertionError('unexpected intake')):
            with self.open() as again:
                self.assertEqual(again.seal(), old)
                self.assertEqual(again.mode, 'hit')
        self.f.add('next', 8, 15, [], [(9, b'x')])
        with self.open() as c:
            self.assertEqual(c.reused, 1)
            self.compare(c)
            with self.assertRaises(Conflict):
                c.query(old)
        packet = course.read(self.folder / 'tutor_packet.json')
        packet['frames'][0]['text'] = 'updated'
        self.f.save_packet(self.folder, packet)
        with self.open() as c:
            self.assertEqual(c.reused, 1)
            self.compare(c)

    def test_manifest_only_change_and_late_asset_tamper(self):
        with self.open() as first:
            old = first.seal()
        name = self.folder / 'manifest.json'
        course.save(name, dict(course.read(name), annotation='new'))
        with self.open() as now:
            self.compare(now)
            self.assertNotEqual(now.seal(), old)
            token = now.seal()
        image = self.folder / 'frames/0.jpg'
        image.write_bytes(b'z')
        with self.assertRaises(ValueError):
            self.open()
        image.write_bytes(b'x')
        with self.open() as restored:
            self.assertEqual((restored.seal(), restored.mode), (token, 'hit'))

    def test_reorder_links_remove_and_retire_blobs(self):
        other = self.f.add('next', 8, 15, [], [(9, b'unique')])
        with self.open() as c:
            old = c.seal()
            blob = c.query(old, kind='frame')['records'][-1]['image_object']
        lesson = self.f.lesson / 'lesson.json'
        data = course.read(lesson)
        data['prepared_fragments'].reverse()
        course.save(lesson, data)
        course.save(self.folder / 'visual_notes.json', dict(observations=[
            dict(range=[1, 4], frame_ids=['f00001'], text='linked')]))
        with self.open() as c:
            self.assertEqual(c.reused, 2)
            self.compare(c)
            row = c.query(c.seal(), kind='review')['records'][0]
            self.assertTrue(c.resolve(c.seal(), row['id'])['edges'])
        data['prepared_fragments'].pop(0)
        course.save(lesson, data)
        with self.open() as c:
            self.compare(c)
            with self.assertRaises(ValueError):
                c.object_chunk(c.seal(), blob)
        self.assertEqual((other / 'frames/0.jpg').read_bytes(), b'unique')

    def test_wal_reader_isolation_and_query_only(self):
        with self.open() as old:
            token = old.seal()
            before = old.query(token)
            with self.assertRaises(sqlite3.OperationalError):
                old._db.execute('DELETE FROM inputs')
            self.f.add('next', 8, 15, [], [(9, b'y')])
            with self.open() as new:
                self.assertNotEqual(token, new.seal())
                self.assertEqual(before, old.query(token))
                self.compare(new)
                with self.assertRaises(Conflict):
                    new.query(token)

    def test_cache_scope_and_disappearing_optional_source(self):
        import shutil
        self.f.video.unlink()
        with self.open() as old:
            token = old.seal()
        self.f.video.write_bytes(b'Fixture video identity')
        with self.open() as now:
            self.assertNotEqual(token, now.seal())
            self.compare(now)
            clone = self.f.directory / 'copy'
            shutil.copytree(self.f.path, clone)
            with open_catalog(clone, 'lesson-01', cache=self.root, **self.options) as other:
                self.assertNotEqual(other.seal(), now.seal())
                with self.assertRaises(Conflict):
                    other.query(now.seal())

    def test_unsafe_root_database_and_sidecar(self):
        sentinel = self.f.directory / 'foreign'
        sentinel.write_bytes(b'keep')
        self.root.symlink_to(self.f.directory)
        with self.assertRaises((OSError, ValueError)):
            self.open()
        self.root.unlink()
        with self.open():
            pass
        path = next(self.root.glob('*.sqlite3'))
        wal = Path(str(path)+'-wal')
        wal.symlink_to(sentinel)
        with self.assertRaises(Conflict):
            self.open()
        wal.unlink()
        path.rename(self.root/'original')
        os.link(sentinel, path)
        with self.assertRaises(Conflict):
            self.open()
        self.assertEqual(sentinel.read_bytes(), b'keep')

    def test_fault_before_commit_rolls_back_no_stale_success(self):
        with self.open() as first:
            old = first.seal()
        self.f.add('next', 8, 15, [], [(9, b'z')])
        for fault in (MemoryError(), OSError(5, 'EIO'), KeyboardInterrupt()):
            with patch('evidence_store.Snapshot._digest', side_effect=fault):
                with self.assertRaises(type(fault)):
                    self.open()
            self.assertEqual(self.published(), old)
        with self.open() as c:
            self.assertEqual(c.reused, 1)
            self.compare(c)

    def published(self):
        import contextlib
        with contextlib.closing(sqlite3.connect(next(self.root.glob('*.sqlite3')))) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            if not db.execute('PRAGMA user_version').fetchone()[0]:
                return None
            return db.execute('SELECT token FROM state').fetchone()[0]

    def child(self, mode):
        program = """
import os,sys
import evidence_store as s
mode,course,cache=sys.argv[1:]
if mode=='before':
    s.Snapshot._digest=lambda self:os._exit(71)
if mode=='after':
    s.Snapshot.pin=lambda self,t:os._exit(72)
if mode=='commit':
    connect=s._connect
    def trace(path):
        db=connect(path)
        db.set_trace_callback(lambda sql:os._exit(73) if sql=='COMMIT' else None)
        return db
    s._connect=trace
if mode=='race':
    print('ready',flush=True)
    assert input()=='go'
with s.open_catalog(course,'lesson-01',start=0,end=50,cache=cache) as c:
    print(c.mode,c.seal(),flush=True)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(course.__file__).parent))
        return subprocess.Popen([sys.executable, '-B', '-c', program, mode,
                                 str(self.f.path), str(self.root)], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def test_process_death_first_build_and_refresh(self):
        for generation in range(2):
            last = self.published() if generation else None
            if generation:
                self.f.add('next', 8, 15, [], [(9, b'y')])
            for mode, expected in [('before', 71), ('commit', 73), ('after', 72)]:
                with self.child(mode) as p:
                    out, err = p.communicate(timeout=10)
                    self.assertEqual((p.returncode, out), (expected, ''), err)
                if mode != 'after':
                    self.assertEqual(self.published(), last)
            with patch('evidence_store.build', side_effect=AssertionError('replayed')):
                with self.open() as restored:
                    self.assertEqual(restored.mode, 'hit')
                    self.assertEqual(restored.seal(), self.published())
                    self.assertNotEqual(last, restored.seal())
                    self.compare(restored)

    def test_independent_contenders_one_publisher(self):
        import select
        for expected in ('cold', 'incremental'):
            if expected == 'incremental':
                self.f.add('next', 8, 15, [], [(9, b'y')])
            children = []
            try:
                for _ in range(4):
                    children.append(self.child('race'))
                for p in children:
                    self.assertTrue(select.select([p.stdout], [], [], 10)[0])
                    self.assertEqual(p.stdout.readline().strip(), 'ready')
                for p in children:
                    p.stdin.write('go\n')
                    p.stdin.flush()
                results = []
                for p in children:
                    out, err = p.communicate(timeout=15)
                    self.assertEqual(p.returncode, 0, err)
                    results.append(out.split())
                self.assertCountEqual([row[0] for row in results], [expected]+['hit']*3)
                self.assertEqual({row[1] for row in results}, {self.published()})
            finally:
                for p in children:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)
                    for stream in (p.stdin, p.stdout, p.stderr):
                        stream.close()

    def test_dependency_manifest_corruption_refused(self):
        import contextlib
        with self.open():
            pass
        path = next(self.root.glob('*.sqlite3'))
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("DELETE FROM inputs WHERE path LIKE '%lesson.json'")
            db.commit()
        with self.assertRaisesRegex(Conflict, 'manifest damaged'):
            self.open()

    def test_old_ocr_code_and_review_contract_across_reopen(self):
        import test_evidence_intake as legacy

        def persisted(root, lesson, **options):
            with open_catalog(root, lesson, cache=self.root, **options) as first:
                token = first.seal()
                with build(root, lesson, **options) as reference:
                    self.assertEqual(token, reference.seal())
            with open_catalog(root, lesson, cache=self.root, **options) as second:
                self.assertEqual(second.mode, 'hit')
                self.assertEqual(second.seal(), token)
            # Changing only review metadata must preserve OCR and frame links.
            path = root / 'lessons' / lesson / 'prepared/a/visual_notes.json'
            if options.get('ocr_keys'):
                course.save(path, dict(course.read(path), revision='changed'))
            with open_catalog(root, lesson, cache=self.root, **options) as refreshed:
                with build(root, lesson, **options) as clean:
                    self.assertEqual(refreshed.seal(), clean.seal())
                if options.get('ocr_keys'):
                    self.assertEqual(refreshed.reused, 2)
            return open_catalog(root, lesson, cache=self.root, **options)

        for name in ('test_screen_receipt_and_ocr_preserve_originals',
                     'test_code_snapshot_stage_links_and_history_unchanged'):
            case = legacy.EvidenceIntake(name)
            with self.subTest(case=name), patch.object(legacy, 'build', persisted):
                case.setUp()
                try:
                    getattr(case, name)()
                finally:
                    case.doCleanups()

    def test_sqlite_commit_refusal_keeps_previous_generation(self):
        import evidence_store
        with self.open() as first:
            old = first.seal()
        self.f.add('next', 8, 15, [], [(9, b'z')])
        real = evidence_store._connect
        denied = []

        def connect(path):
            db = real(path)
            def gate(action, name, *_):
                if action == sqlite3.SQLITE_TRANSACTION and name == 'COMMIT':
                    denied.append(name)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(gate)
            return db

        with patch.object(evidence_store, '_connect', connect):
            with self.assertRaises(sqlite3.DatabaseError):
                self.open()
        self.assertEqual(denied, ['COMMIT'])
        self.assertEqual(self.published(), old)
        with self.open() as recovered:
            self.compare(recovered)

    def test_existing_foreign_database_is_not_initialized(self):
        import contextlib
        with self.open():
            pass
        db = next(self.root.glob('*.sqlite3'))
        db.rename(self.root/'prior')
        with contextlib.closing(sqlite3.connect(db)) as foreign:
            foreign.execute('CREATE TABLE unrelated(note TEXT)')
            foreign.execute("INSERT INTO unrelated VALUES('keep')")
            foreign.commit()
        before = db.read_bytes()
        with self.assertRaises(Conflict):
            self.open()
        self.assertEqual(db.read_bytes(), before)

    def test_unchanged_packet_does_not_reenter_json_parser(self):
        from evidence_intake import Reads
        with self.open():
            pass
        self.f.add('next', 8, 15, [], [(9, b'y')])
        original = Reads.json
        parsed = []
        def check(reader, path, *args, **kw):
            if path.name == 'tutor_packet.json':
                parsed.append(path.parent.name)
            return original(reader, path, *args, **kw)
        with patch.object(Reads, 'json', check):
            with self.open() as c:
                self.assertEqual(c.reused, 1)
        self.assertEqual(parsed, ['next'])

    def test_missing_and_corrupt_snapshot_inputs_no_stale_fallback(self):
        with self.open() as c:
            old = c.seal()
        packet = self.folder/'tutor_packet.json'
        packet.rename(self.folder/'held')
        with self.assertRaises(FileNotFoundError):
            self.open()
        packet.symlink_to(self.folder/'held')
        with self.assertRaises(OSError):
            self.open()
        self.assertEqual(self.published(), old)

    def mutate(self, statement):
        import contextlib
        with contextlib.closing(sqlite3.connect(next(self.root.glob('*.sqlite3')))) as db:
            changed = db.execute(statement)
            if statement.startswith(('UPDATE', 'DELETE')):
                self.assertGreater(changed.rowcount, 0)
            db.commit()
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])

    def test_logical_corruption_matrix_and_explicit_recovery(self):
        with self.open() as initial:
            token = initial.seal()
            expected = initial.query(token, kind='frame', start=0, end=5)
            self.assertTrue(expected['records'])
        for sql in (
            "UPDATE facts SET t0=49 WHERE kind='frame'",
            "UPDATE facts SET preview='wrong' WHERE kind='speech'",
            "UPDATE facts SET id='other' WHERE kind='frame'",
            "UPDATE sources SET version='other' WHERE kind='packet'",
            "UPDATE positions SET seq=seq+1000",
            "DELETE FROM positions WHERE seq=1",
            "DELETE FROM edges",
            "UPDATE blocks SET links=99",
            "UPDATE blocks SET assets=x'7b7d'",
            "DELETE FROM retained",
            "UPDATE objects SET body=x'79' WHERE body=x'78'",
            "INSERT INTO objects VALUES('extra',x'00')",
            "UPDATE state SET token='invalid'",
        ):
            with self.subTest(sql=sql):
                self.mutate(sql)
                with self.assertRaises(Conflict):
                    with self.open():
                        self.fail('damaged projection exposed')
                with self.open(rebuild=True) as restored:
                    self.assertEqual(restored.reused, 0)
                    self.assertEqual(restored.seal(), token)
                    self.assertEqual(restored.query(token, kind='frame', start=0, end=5), expected)
                    self.compare(restored)

    def test_damage_cannot_enter_incremental_reuse(self):
        with self.open() as reader:
            token = reader.seal()
            before = reader.query(token)
            self.mutate("UPDATE facts SET t0=49 WHERE kind='frame'")
            self.f.add('next', 8, 15, [], [(9, b'new')])
            with self.assertRaises(Conflict):
                with self.open():
                    self.fail('invalid block reused')
            with self.open(rebuild=True) as recovered:
                self.assertNotEqual(token, recovered.seal())
                self.compare(recovered)
            self.assertEqual(reader.query(token), before)

    def test_postcommit_pin_detects_same_token_mutation(self):
        from evidence_store import Snapshot
        pin = Snapshot.pin
        def damaged(c, token):
            self.mutate("UPDATE facts SET t0=49 WHERE kind='frame'")
            pin(c, token)
        with patch.object(Snapshot, 'pin', damaged), self.assertRaises(Conflict):
            with self.open():
                self.fail('pin returned damaged projection')

    def test_unknown_index_and_schema_fail_closed(self):
        with self.open():
            pass
        self.mutate('CREATE INDEX foreign_index ON facts(preview)')
        for rebuild in (False, True):
            with self.assertRaises(Conflict):
                with self.open(rebuild=rebuild):
                    self.fail('unknown schema accepted')

    def test_cli_no_partial_stdout_and_atomic_repair(self):
        env = dict(os.environ, HOME=str(self.f.directory))
        self.root = self.f.directory / '.dosuti-evidence-v1'
        def cli(*extra):
            return subprocess.run([sys.executable, '-B', str(Path(course.__file__).with_name('evidence.py')),
                                   '--course', str(self.f.path), '--lesson', 'lesson-01',
                                   '--start', '0', '--end', '50', '--kind', 'frame', *extra],
                                  env=env, capture_output=True, timeout=15)
        first = cli()
        self.assertEqual(first.returncode, 0, first.stderr)
        token = json.loads(first.stdout)['token']
        self.mutate("UPDATE facts SET t0=80 WHERE kind='frame'")
        for extra in ([], ['--token', token], ['--token', token, '--rebuild']):
            result = cli(*extra)
            self.assertEqual((result.returncode, result.stdout), (2, b''))
            self.assertFalse(json.loads(result.stderr)['saved'])
        image = self.folder/'frames/0.jpg'
        image.write_bytes(b'wrong')
        failed = cli('--rebuild')
        self.assertEqual((failed.returncode, failed.stdout), (2, b''))
        self.assertEqual(self.published(), token)
        image.write_bytes(b'x')
        self.assertEqual(cli().returncode, 2)
        repaired = cli('--rebuild')
        self.assertEqual((repaired.returncode, repaired.stdout), (0, first.stdout))
        self.assertEqual(cli().stdout, first.stdout)

    def test_unsealed_legacy_cache_requires_checked_rebuild(self):
        import hashlib
        import contextlib
        from evidence_layer import encoded
        with self.open() as first:
            token = first.seal()
        with contextlib.closing(sqlite3.connect(next(self.root.glob('*.sqlite3')))) as db:
            h = hashlib.sha256(encoded(db.execute('SELECT namespace,scope,token,bytes FROM state').fetchone()))
            for row in db.execute('SELECT * FROM inputs ORDER BY path'):
                h.update(encoded(row))
            db.execute('UPDATE state SET checksum=?', (h.hexdigest(),))
            db.commit()
        with self.assertRaisesRegex(Conflict, 'rebuild'):
            self.open()
        with self.open(rebuild=True) as restored:
            self.assertEqual(restored.seal(), token)
            self.compare(restored)

    def test_repair_interrupted_before_commit_and_wrong_namespace(self):
        with self.open() as initial:
            token = initial.seal()
        self.mutate("UPDATE blocks SET descriptor=x'00'")
        with patch('evidence_store.Snapshot._digest', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.open(rebuild=True)
        self.assertEqual(self.published(), token)
        with self.assertRaises(Conflict):
            self.open()
        self.mutate("UPDATE state SET namespace='unrelated'")
        with self.assertRaisesRegex(Conflict, 'namespace'):
            self.open(rebuild=True)

    def test_physical_index_damage_refused_even_for_rebuild(self):
        import contextlib
        with self.open():
            pass
        path = next(self.root.glob('*.sqlite3'))
        with contextlib.closing(sqlite3.connect(path)) as db:
            page = db.execute("SELECT rootpage FROM sqlite_schema WHERE type='index' "
                              "AND tbl_name='positions'").fetchone()[0]
            size = db.execute('PRAGMA page_size').fetchone()[0]
            self.assertEqual(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
        # Discard one index cell in this tiny disposable fixture only.
        self.assertGreater(page, 1)
        with path.open('r+b') as out:
            out.seek((page - 1) * size)
            header = out.read(8)
            self.assertEqual(header[0], 10)
            count = int.from_bytes(header[3:5], 'big')
            self.assertGreater(count, 0)
            out.seek((page - 1) * size + 3)
            out.write((count - 1).to_bytes(2, 'big'))
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assertNotEqual(db.execute('PRAGMA integrity_check(1)').fetchone(), ('ok',))
        for rebuild in (False, True):
            with self.assertRaises((Conflict, sqlite3.DatabaseError)):
                with self.open(rebuild=rebuild):
                    self.fail('broken physical index accepted')
