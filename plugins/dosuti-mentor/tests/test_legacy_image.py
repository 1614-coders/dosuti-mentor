"""Native macOS image transaction contract; only owned temporary fixtures."""
import contextlib,hashlib,json,os,sqlite3,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import legacy_image as image
from learning_block_store import CommitInterrupted

class ImageContract(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.folder=self.root/'learners/default';self.folder.mkdir(parents=True)
        self.path=self.folder/'progress.sqlite3'
    def write(self,key='one',value='answer',expected=None):
        with image.writer(self.root,'default',key,{'value':value},expected=expected) as tx:
            if not tx.recovered:
                tx.connection.execute('CREATE TABLE IF NOT EXISTS answers(value TEXT)')
                tx.connection.execute('INSERT INTO answers VALUES(?)',(value,))
        return tx.receipt
    def rows(self):
        with image.reader(self.root,'default') as c:return [r[0] for r in c.execute('SELECT value FROM answers')]
    def test_roundtrip_dedup_and_recover_after_later_commit(self):
        a=self.write();self.write('two','later');self.write();self.assertEqual(self.rows(),['answer','later'])
        self.assertEqual(image.recover(self.root,'default','one',{'value':'answer'}),a)
        with self.assertRaisesRegex(ValueError,'payload'):self.write(value='different')
    def test_revision_conflict_preserves_bytes(self):
        self.write();before=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'revision'):self.write('two',expected=0)
        self.assertEqual(self.path.read_bytes(),before)
    def test_sidecars_and_corruption_fail_without_changes(self):
        self.write()
        for suffix in ('-journal','-wal','-shm'):
            p=Path(str(self.path)+suffix);p.write_bytes(b'foreign');before=self.path.read_bytes()
            with self.assertRaises(ValueError):self.write('two')
            self.assertEqual(p.read_bytes(),b'foreign');self.assertEqual(self.path.read_bytes(),before);p.unlink()
        self.path.write_bytes(b'broken')
        with self.assertRaises(ValueError):self.write('two')
        self.assertEqual(self.path.read_bytes(),b'broken')
    def test_namespace_swap_at_publication_preserves_foreign_files(self):
        self.write();other=self.root/'other';other.mkdir();sentinel=other/'progress.sqlite3-journal';sentinel.write_bytes(b'FOREIGN')
        original=self.folder.with_name('original');called=[]
        def swap(tx):
            called.append(True);self.folder.rename(original);self.folder.symlink_to(other,target_is_directory=True)
        with patch.object(image.ImageTransaction,'before_publish',swap):
            with self.assertRaises(CommitInterrupted):self.write('two')
        self.assertEqual(called,[True]);self.assertEqual(sentinel.read_bytes(),b'FOREIGN');self.assertFalse((other/'progress.sqlite3').exists())
    def test_before_submit_interrupt_preserves_database(self):
        self.write();before=self.path.read_bytes()
        with patch.object(image.ImageTransaction,'before_publish',side_effect=KeyboardInterrupt('before')):
            with self.assertRaises(CommitInterrupted) as e:self.write('two')
        self.assertEqual(e.exception.outcome,'not_submitted');self.assertEqual(self.path.read_bytes(),before)
    def test_after_submit_interrupt_recovers_without_replay(self):
        self.write();original=image.ImageTransaction.replace
        def interrupted(tx,*a):original(tx,*a);raise KeyboardInterrupt('after')
        with patch.object(image.ImageTransaction,'replace',interrupted):
            with self.assertRaises(CommitInterrupted) as e:self.write('two','new')
        self.assertEqual(e.exception.outcome,'confirmed');self.assertIsNotNone(e.exception.receipt)
        self.write('two','new');self.assertEqual(self.rows(),['answer','new'])
    def test_memory_error_preserves_old_image(self):
        self.write();before=self.path.read_bytes()
        with patch.object(image,'memory_database',side_effect=MemoryError('owned fixture')):
            with self.assertRaises(MemoryError):self.write('two')
        self.assertEqual(self.path.read_bytes(),before)
    def test_old_reader_image_is_stable(self):
        self.write()
        with image.reader(self.root,'default') as old:
            self.write('two','new');self.assertEqual([r[0] for r in old.execute('select value from answers')],['answer'])
        self.assertEqual(self.rows(),['answer','new'])
    def test_fifo_refused_without_blocking(self):
        os.mkfifo(self.path)
        with self.assertRaises(ValueError):self.write()
    def test_sql_cannot_attach_or_write_external_file(self):
        target=self.root/'foreign'
        with self.assertRaises(sqlite3.DatabaseError):
            with image.writer(self.root,'default','one',{}) as tx:tx.connection.execute('ATTACH DATABASE ? AS foreign',(str(target),))
        self.assertFalse(target.exists());self.assertFalse(self.path.exists())
    def test_native_writer_at_last_boundary_is_blocked_by_ofd(self):
        import select,subprocess
        self.write();code="""import sqlite3,sys,json
c=sqlite3.connect(sys.argv[1],timeout=0); print('OPEN',flush=True);input()
try:c.execute('insert into answers values(?)',('native',));c.commit();print('SAVED',flush=True)
except sqlite3.OperationalError as e:print(e.sqlite_errorname,flush=True)
finally:c.close()
"""
        p=subprocess.Popen([sys.executable,'-B','-c',code,str(self.path)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        def cleanup():
            if p.poll() is None:p.kill()
            p.communicate(timeout=5)
        self.addCleanup(cleanup)
        self.assertTrue(select.select([p.stdout],[],[],5)[0]);self.assertEqual(p.stdout.readline().strip(),'OPEN')
        reached=[]
        def native(tx):
            # A different descriptor close must not drop the inode's OFD lock.
            f=os.open(self.path,os.O_RDONLY);os.close(f)
            reached.append(True);p.stdin.write('\n');p.stdin.flush()
            self.assertTrue(select.select([p.stdout],[],[],5)[0]);self.assertEqual(p.stdout.readline().strip(),'SQLITE_BUSY')
        with patch.object(image.ImageTransaction,'before_publish',native):self.write('two','new')
        self.assertEqual(reached,[True]);self.assertEqual(self.rows(),['answer','new'])
    def test_incompatible_native_write_is_detected_before_next_update(self):
        self.write()
        with contextlib.closing(sqlite3.connect(self.path)) as c,c:c.execute('INSERT INTO answers VALUES(?)',('external',))
        before=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'Incompatible SQLite writer'):self.write('two')
        self.assertEqual(self.path.read_bytes(),before)
    def test_metadata_xattr_preserved(self):
        import subprocess
        self.write();subprocess.run(['/usr/bin/xattr','-w','com.dosuti.fixture','owned metadata',str(self.path)],check=True,timeout=5)
        self.write('two','new')
        self.assertEqual(subprocess.check_output(['/usr/bin/xattr','-p','com.dosuti.fixture',str(self.path)],timeout=5).strip(),b'owned metadata')
    def test_metadata_failure_and_zero_write_preserve_old_image(self):
        self.write();before=self.path.read_bytes()
        for target in ('copy_metadata','full_sync'):
            with self.subTest(target=target),patch.object(image,target,side_effect=OSError(target)):
                with self.assertRaises(CommitInterrupted):self.write('two')
            self.assertEqual(self.path.read_bytes(),before)
        with patch.object(image.os,'write',return_value=0):
            with self.assertRaises(CommitInterrupted):self.write('two')
        self.assertEqual(self.path.read_bytes(),before)
    def test_no_replace_first_creation_conflict_preserves_winner(self):
        reached=[]
        def competitor(tx):
            reached.append(True);self.path.write_bytes(b'FOREIGN WINNER')
        with patch.object(image.ImageTransaction,'before_publish',competitor):
            with self.assertRaises(CommitInterrupted):self.write()
        self.assertEqual(reached,[True]);self.assertEqual(self.path.read_bytes(),b'FOREIGN WINNER')
    def test_primary_and_close_error_preserve_receipt(self):
        self.write();original=image.ImageTransaction.cleanup;faults=[]
        def cleanup(tx):
            original(tx)
            if tx.state.receipt and not faults:
                faults.append(True);tx.state.failed(OSError('secondary close'))
        with patch.object(image.ImageTransaction,'before_publish',side_effect=KeyboardInterrupt('primary')),patch.object(image.ImageTransaction,'cleanup',cleanup):
            with self.assertRaises(CommitInterrupted) as e:self.write('two')
        self.assertIsInstance(e.exception.cause,KeyboardInterrupt)
        self.assertEqual(str(e.exception.cleanup_errors[0]),'secondary close');self.assertIsNotNone(e.exception.receipt)
    def test_real_kill_at_publication_boundaries(self):
        import select,subprocess
        self.write()
        code=r'''import sys
import legacy_image as m
phase,root,intent=sys.argv[1:]
def gate():print('READY',flush=True);input()
if phase=='before_sync':
 original=m.full_sync
 def hook(fd):gate();original(fd)
 m.full_sync=hook
elif phase=='before_submit':m.ImageTransaction.before_publish=lambda tx:gate()
elif phase=='after_submit':
 original=m.ImageTransaction.replace
 def hook(tx,name):original(tx,name);gate()
 m.ImageTransaction.replace=hook
else:
 original=m.ImageTransaction.cleanup
 def hook(tx):
  if tx.published:gate()
  original(tx)
 m.ImageTransaction.cleanup=hook
with m.writer(root,'default',intent,{'value':intent}) as tx:
 tx.connection.execute('INSERT INTO answers VALUES(?)',(intent,))
'''
        for phase in ('before_sync','before_submit','after_submit','after_verification'):
            with self.subTest(phase=phase):
                before=self.rows();p=subprocess.Popen([sys.executable,'-B','-c',code,phase,str(self.root),phase],cwd=Path(__file__).resolve().parents[1]/'scripts',stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                try:
                    self.assertTrue(select.select([p.stdout],[],[],5)[0],'crash barrier not reached')
                    self.assertEqual(p.stdout.readline().strip(),'READY')
                    p.kill();_,err=p.communicate(timeout=5);self.assertEqual(p.returncode,-9,err)
                finally:
                    if p.poll() is None:p.kill();p.communicate(timeout=5)
                found=image.recover(self.root,'default',phase,{'value':phase})
                if phase in ('after_submit','after_verification'):
                    self.assertTrue(found);self.assertEqual(self.rows(),before+[phase])
                else:
                    self.assertIsNone(found);self.assertEqual(self.rows(),before)
                self.assertFalse(Path(str(self.path)+'-journal').exists())
    def test_unavailable_ofd_lock_fails_closed(self):
        import errno
        self.write();before=self.path.read_bytes();original=image.fcntl.fcntl
        def fail(fd,command,*a):
            if command==image.F_OFD_SETLK:raise OSError(errno.ENOTSUP,'fixture unsupported')
            return original(fd,command,*a)
        with patch.object(image.fcntl,'fcntl',fail):
            with self.assertRaisesRegex(ValueError,'unavailable OFD'):self.write('two')
        self.assertEqual(self.path.read_bytes(),before)
    def test_lock_fifo_refused_without_blocking(self):
        os.mkfifo(self.folder/'.legacy-progress.lock')
        with self.assertRaisesRegex(ValueError,'lock must be'):self.write()
    def test_independent_writers_reach_same_lock_and_preserve_every_answer(self):
        import select,subprocess
        self.write();children=[]
        code=r'''import sys
import legacy_image as m
print('READY',flush=True);input()
original=m.fcntl.flock;reported=False
def lock(fd,mode):
 global reported
 try:return original(fd,mode)
 except BlockingIOError:
  if mode==(m.fcntl.LOCK_EX|m.fcntl.LOCK_NB) and not reported:print('BLOCKED',flush=True);reported=True
  raise
m.fcntl.flock=lock
i=sys.argv[2]
with m.writer(sys.argv[1],'default',i,{'value':i}) as t:t.connection.execute('INSERT INTO answers VALUES(?)',(i,))
print('DONE',flush=True)
'''
        for i in range(6):
            p=subprocess.Popen([sys.executable,'-B','-c',code,str(self.root),'child-'+str(i)],cwd=Path(__file__).resolve().parents[1]/'scripts',stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True);children.append(p)
        try:
            for p in children:
                self.assertTrue(select.select([p.stdout],[],[],5)[0]);self.assertEqual(p.stdout.readline().strip(),'READY')
            # Parent holds the exact same lock while releasing all participants.
            with image.writer(self.root,'default','parent',{'value':'parent'}) as tx:
                for p in children:p.stdin.write('\n');p.stdin.flush()
                for p in children:
                    self.assertTrue(select.select([p.stdout],[],[],5)[0]);self.assertEqual(p.stdout.readline().strip(),'BLOCKED')
                tx.connection.execute('INSERT INTO answers VALUES(?)',('parent',))
            for p in children:
                out,err=p.communicate(timeout=10);self.assertEqual(p.returncode,0,err);self.assertEqual(out.strip(),'DONE')
        finally:
            for p in children:
                if p.poll() is None:p.kill()
                p.communicate(timeout=5)
        self.assertEqual(sorted(self.rows()),sorted(['answer','parent']+['child-'+str(i) for i in range(6)]))
    def test_exact_retry_recovers_before_stale_revision_check(self):
        first=self.write(expected=0);self.assertEqual(self.write(expected=0),first)
        self.assertEqual(self.rows(),['answer'])
        self.assertEqual(image.recover(self.root,'default','one',{'value':'answer'},expected=0),first)
    def test_primary_error_plus_actual_parent_close_failure(self):
        self.write();parent=[];closed=[];original=image.os.close
        def fail_before(tx):parent.append(tx.parent);raise KeyboardInterrupt('primary verification')
        def close(fd):
            original(fd)
            if parent and fd==parent[0] and not closed:
                closed.append(fd);raise OSError('parent close failed after syscall')
        with patch.object(image.ImageTransaction,'before_publish',fail_before),patch.object(image.os,'close',close):
            with self.assertRaises(CommitInterrupted) as caught:self.write('two')
        self.assertIsInstance(caught.exception.cause,KeyboardInterrupt)
        self.assertEqual([str(e) for e in caught.exception.cleanup_errors],['parent close failed after syscall'])
        self.assertIsNotNone(caught.exception.receipt);self.assertEqual(caught.exception.outcome,'not_submitted')
        self.assertEqual(len(closed),1)
        with self.assertRaises(OSError):os.fstat(closed[0])
    def test_unlock_error_after_commit_keeps_receipt(self):
        self.write();real=image.fcntl.flock
        def unlock(fd,mode):
            if mode==image.fcntl.LOCK_UN:raise OSError('unlock fixture')
            return real(fd,mode)
        with patch.object(image.fcntl,'flock',unlock):
            with self.assertRaises(CommitInterrupted) as caught:self.write('two','new')
        self.assertEqual(caught.exception.outcome,'confirmed');self.assertIsNotNone(caught.exception.receipt)
        self.assertEqual(self.rows(),['answer','new'])
    def test_course_cli_delivery_after_commit_retains_receipt(self):
        import course,io
        from types import SimpleNamespace as NS
        with contextlib.redirect_stdout(io.StringIO()):
            course.init(NS(course=self.root,title='Fixture'))
            course.add_lesson(NS(course=self.root,lesson='lesson-01',title='Lecture',order=1,video=str(self.root/'lecture.mp4')))
        err=io.StringIO();real_print=print;reached=[]
        def interrupted(*a,**kw):
            if kw.get('file',sys.stdout) is sys.stdout:reached.append(True);raise KeyboardInterrupt('delivery')
            return real_print(*a,**kw)
        argv=['course.py','bind','--course',str(self.root),'--lesson','lesson-01','--chat','fixture-chat']
        with patch.object(sys,'argv',argv),patch.object(course,'print',interrupted,create=True),contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:course.main()
        self.assertEqual(caught.exception.code,2,err.getvalue());self.assertEqual(reached,[True])
        result=json.loads(err.getvalue());self.assertEqual(result['outcome'],'confirmed');self.assertTrue(result['receipt']);self.assertFalse(result['saved'])
        with image.reader(self.root,'default') as c:self.assertEqual(c.execute('SELECT chat FROM bindings').fetchone()[0],'fixture-chat')
    def test_native_writer_cannot_modify_new_inode_before_verification(self):
        import subprocess
        self.write();real=image.ImageTransaction.replace;reached=[]
        def native(tx,name):
            real(tx,name);reached.append(True)
            result=subprocess.run([sys.executable,'-B','-c',
                "import sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=0)\ntry:c.execute(\"insert into answers values('foreign')\");c.commit();print('SAVED')\nexcept sqlite3.OperationalError as e:print(e.sqlite_errorname)\nfinally:c.close()",str(self.path)],capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'SQLITE_BUSY')
        with patch.object(image.ImageTransaction,'replace',native):self.write('two','new')
        self.assertEqual(reached,[True]);self.assertEqual(self.rows(),['answer','new'])
    def test_namespace_swap_during_cleanup_never_deletes_redirect_sidecars(self):
        self.write();foreign=self.root/'foreign';foreign.mkdir()
        for suffix in ('','-journal','-wal','-shm'):(foreign/(image.NAME+suffix)).write_bytes(('foreign'+suffix).encode())
        before={p.name:p.read_bytes() for p in foreign.iterdir()};original=image.ImageTransaction.cleanup;reached=[]
        def cleanup(tx):
            if tx.published and not reached:
                reached.append(True);self.folder.rename(self.root/'old-profile');self.folder.symlink_to(foreign,target_is_directory=True)
            original(tx)
        with patch.object(image.ImageTransaction,'cleanup',cleanup):
            with self.assertRaises(CommitInterrupted) as caught:self.write('two','new')
        self.assertEqual(caught.exception.outcome,'confirmed');self.assertIsNotNone(caught.exception.receipt)
        self.assertEqual(reached,[True]);self.assertEqual({p.name:p.read_bytes() for p in foreign.iterdir()},before)
    def test_native_acl_is_preserved(self):
        import subprocess
        self.write()
        entry='everyone allow read,readattr,readextattr,readsecurity'
        subprocess.run(['/bin/chmod','+a',entry,str(self.path)],check=True,capture_output=True,timeout=5)
        before=subprocess.check_output(['/bin/ls','-le',str(self.path)],text=True,timeout=5).splitlines()[1:]
        self.assertTrue(before)
        self.write('two','new')
        after=subprocess.check_output(['/bin/ls','-le',str(self.path)],text=True,timeout=5).splitlines()[1:]
        self.assertEqual(after,before);self.assertEqual(self.rows(),['answer','new'])
    def test_repeated_writes_do_not_leak_descriptors(self):
        import gc
        self.write();gc.collect();before=len(list(Path('/dev/fd').iterdir()))
        for i in range(20):self.write('many-'+str(i),str(i))
        gc.collect();self.assertEqual(len(list(Path('/dev/fd').iterdir())),before)
    def test_short_writes_complete_without_partial_image(self):
        real=image.os.write
        with patch.object(image.os,'write',lambda fd,raw:real(fd,raw[:7])):self.write()
        self.assertEqual(self.rows(),['answer'])
    def test_unknown_stage_is_never_deleted(self):
        residue=self.folder/'progress.sqlite3.unknown.tmp';residue.write_bytes(b'FOREIGN RESIDUE')
        self.write();self.write('two','later');self.assertEqual(residue.read_bytes(),b'FOREIGN RESIDUE')
    def test_pinned_course_lock_rejects_replaced_root_before_profile_creation(self):
        lesson=self.root/'lessons/one';lesson.mkdir(parents=True)
        foreign=self.root.parent/(self.root.name+'-foreign');foreign.mkdir();self.addCleanup(foreign.rmdir)
        old=self.root.parent/(self.root.name+'-old');reached=[]
        try:
            with self.assertRaises((ValueError,CommitInterrupted)):
                with image.authority_lock(self.root,lesson,'.lesson.lock'):
                    reached.append(True);self.root.rename(old);foreign.rename(self.root)
                    with image.writer(self.root,'default','changed',{}):pass
            self.assertEqual(reached,[True]);self.assertEqual(list(self.root.iterdir()),[])
        finally:
            if old.exists():self.root.rename(foreign);old.rename(self.root)
    def test_pinned_legacy_cursor_swap_preserves_foreign_file(self):
        self.write();(self.folder/'cursor.json').write_text('{"revision":0}')
        foreign=self.root/'foreign';foreign.mkdir();sentinel=foreign/'cursor.json';sentinel.write_bytes(b'FOREIGN CHECKPOINT')
        with image.writer(self.root,'default','resume',{},publish_on_exit=False) as tx:
            tx.read_document('cursor.json');old=self.folder.with_name('old-profile');self.folder.rename(old);self.folder.symlink_to(foreign,target_is_directory=True)
            with self.assertRaises(ValueError):tx.publish_document('cursor.json',{'revision':1})
            self.folder.unlink();old.rename(self.folder)
        self.assertEqual(sentinel.read_bytes(),b'FOREIGN CHECKPOINT')
    def test_memory_close_error_before_publication_is_not_repeated(self):
        self.write();before=self.path.read_bytes();real=image.memory_database;calls=[]
        class Closing:
            def __init__(self,c):self.c=c
            def __getattr__(self,name):return getattr(self.c,name)
            def close(self):
                calls.append(True);self.c.close();raise OSError('memory close')
        first=[]
        def database(raw=None):
            c=real(raw)
            if not first:first.append(True);return Closing(c)
            return c
        with patch.object(image,'memory_database',database):
            with self.assertRaises(CommitInterrupted) as caught:self.write('two')
        self.assertEqual(calls,[True]);self.assertEqual(caught.exception.outcome,'not_submitted')
        self.assertEqual(self.path.read_bytes(),before)
    def cli_fixture(self):
        import course,io
        from types import SimpleNamespace as NS
        with contextlib.redirect_stdout(io.StringIO()):
            course.init(NS(course=self.root,title='Fixture'))
            course.add_lesson(NS(course=self.root,lesson='lesson-01',title='Lecture',order=1,video=str(self.root/'lecture.mp4')))
        return course,['course.py','bind','--course',str(self.root),'--lesson','lesson-01','--chat','fixture-chat']
    def test_course_cli_flush_error_keeps_actual_commit(self):
        import io
        course,argv=self.cli_fixture();err=io.StringIO();reached=[]
        class Output(io.StringIO):
            def flush(self):reached.append(True);raise KeyboardInterrupt('stdout flush')
        with patch.object(sys,'argv',argv),contextlib.redirect_stdout(Output()),contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:course.main()
        self.assertEqual(caught.exception.code,2);self.assertEqual(reached,[True])
        result=json.loads(err.getvalue());self.assertEqual(result['outcome'],'confirmed');self.assertTrue(result['receipt']);self.assertFalse(result['saved'])
    def test_course_cli_baseexception_after_commit_keeps_receipt(self):
        import io
        course,argv=self.cli_fixture();err=io.StringIO();reached=[]
        class DeliveryAbort(BaseException):pass
        class Output(io.StringIO):
            def write(self,raw):reached.append(True);raise DeliveryAbort('delivery')
        with patch.object(sys,'argv',argv),contextlib.redirect_stdout(Output()),contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:course.main()
        self.assertEqual(caught.exception.code,2);self.assertTrue(reached)
        result=json.loads(err.getvalue());self.assertEqual(result['cause']['type'],'DeliveryAbort');self.assertEqual(result['outcome'],'confirmed');self.assertTrue(result['receipt'])
