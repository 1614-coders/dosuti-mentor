"""Risk-first native gate for the accepted cooperative lock protocol.

This test is not a backend and does not import the unsafe adapter. It checks
whether the proposed flock + final image-CAS can reject an incompatible native
SQLite writer at the last publication boundary. All files are owned fixtures.
"""
import fcntl,json,os,select,sqlite3,subprocess,sys,tempfile,unittest
from pathlib import Path

WRITER = r'''
import json,sqlite3,sys
c=sqlite3.connect(sys.argv[1],timeout=1)
print('OPEN',flush=True)
sys.stdin.readline()
try:
 c.execute('BEGIN IMMEDIATE')
 c.execute('INSERT INTO events(details) VALUES(?)',('independent native answer',))
 c.commit()
 print(json.dumps({'saved':True}),flush=True)
except BaseException as e:
 print(json.dumps({'saved':False,'error':str(e),'code':getattr(e,'sqlite_errorcode',None),'name':getattr(e,'sqlite_errorname',None)}),flush=True)
finally:c.close()
'''

class IncompatibleWriterGate(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.path=self.root/'progress.sqlite3'
        self.connection=sqlite3.connect(self.path)
        self.connection.execute('CREATE TABLE events(id INTEGER PRIMARY KEY,details TEXT NOT NULL)')
        self.connection.execute('INSERT INTO events(details) VALUES(?)',('original answer',))
        self.connection.commit();self.connection.close()
        self.children=[];self.addCleanup(self.stop_children)
    def stop_children(self):
        for p in self.children:
            if p.poll() is None:p.kill()
            p.communicate(timeout=5)
    def child(self):
        p=subprocess.Popen([sys.executable,'-B','-c',WRITER,str(self.path)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        self.children.append(p);self.assertEqual(self.line(p),'OPEN');return p
    def line(self,p):
        self.assertTrue(select.select([p.stdout],[],[],5)[0],'native writer barrier timeout')
        result=p.stdout.readline()
        if not result:self.fail('native writer exited early: '+p.stderr.read())
        return result.strip()
    def prepare(self):
        raw=self.path.read_bytes();c=sqlite3.connect(':memory:')
        try:
            c.deserialize(raw);c.execute('INSERT INTO events(details) VALUES(?)',('new image answer',));c.commit();candidate=c.serialize()
        finally:c.close()
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        self.addCleanup(os.close,fd)
        stage=os.open('stage',os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=fd)
        try:
            offset=0
            while offset<len(candidate):
                n=os.write(stage,candidate[offset:]);self.assertGreater(n,0);offset+=n
            os.fsync(stage);os.lseek(stage,0,os.SEEK_SET);self.assertEqual(os.read(stage,len(candidate)+1),candidate)
        finally:os.close(stage)
        # Last source check. The following interleaving is the risk under test.
        self.assertEqual(self.path.read_bytes(),raw)
        return fd
    def rows(self):
        c=sqlite3.connect(':memory:')
        try:c.deserialize(self.path.read_bytes());return [r[0] for r in c.execute('SELECT details FROM events ORDER BY id')]
        finally:c.close()
    def test_negative_control_unbridged_protocol_loses_native_history(self):
        p=self.child()
        with (self.root/'.legacy-progress.lock').open('a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            fd=self.prepare();p.stdin.write('\n');p.stdin.flush()
            native=json.loads(self.line(p))
            # Native writer has completed while the proposed common lock is held.
            self.assertTrue(native['saved'],native)
            c=sqlite3.connect(':memory:')
            try:
                c.deserialize(self.path.read_bytes())
                self.assertIn('independent native answer',[r[0] for r in c.execute('SELECT details FROM events')])
            finally:c.close()
            os.replace('stage','progress.sqlite3',src_dir_fd=fd,dst_dir_fd=fd)
            os.fsync(fd)
            rows=self.rows()
            print(json.dumps({'native_writer_reached':True,'native_saved':native['saved'],
                'profile_lock_held':True,'final_rows':rows,'native_answer_survived':'independent native answer' in rows}),flush=True)
            # Negative control: this deliberately unbridged fixture must FAIL
            # the preservation assertion. Real backend OFD protection is tested
            # independently in ImageContract, not inferred from this control.
            with self.assertRaisesRegex(AssertionError,'did not reject incompatible'):
                self.assertIn('independent native answer',rows,'Proposed lock/image-CAS did not reject incompatible writer and lost committed history')
    def test_dormant_native_writer_after_replace_refuses_dbmoved(self):
        p=self.child();fd=self.prepare()
        os.replace('stage','progress.sqlite3',src_dir_fd=fd,dst_dir_fd=fd);os.fsync(fd)
        p.stdin.write('\n');p.stdin.flush();result=json.loads(self.line(p))
        self.assertFalse(result['saved']);self.assertEqual(result['name'],'SQLITE_READONLY_DBMOVED')
        self.assertEqual(self.rows(),['original answer','new image answer'])
    def test_native_transaction_is_not_serialized_by_profile_flock(self):
        p=self.child()
        with (self.root/'.legacy-progress.lock').open('a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            p.stdin.write('\n');p.stdin.flush();result=json.loads(self.line(p))
            self.assertTrue(result['saved'],result)
        self.assertEqual(self.rows(),['original answer','independent native answer'])
