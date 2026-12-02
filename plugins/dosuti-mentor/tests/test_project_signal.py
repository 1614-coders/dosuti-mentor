import hashlib,json,os,subprocess,tempfile,unittest,sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import project_mentor,managed_storage
import project_signal as signal


class ProjectSignal(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir='/private/tmp',prefix='mentor-signal-');self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve();self.root=self.base/'project';self.root.mkdir();self.home=managed_storage.initialize(self.base/'home')
        self.path=self.root/'AGENTS.md';self.mode('primary')
    def mode(self,mode):
        p=project_mentor.probe(self.root,workspace_root=self.root)
        return project_mentor.set_mode(self.root,mode,workspace_root=self.root,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)
    def preview(self):return signal.preview(self.root,self.home)
    def apply(self,p=None,**kw):return signal.apply(self.root,self.home,p or self.preview(),consent=True,cooperative=True,**kw)
    def test_preview_is_readonly_and_first_create_exclusive(self):
        before=set(self.root.iterdir());p=self.preview();self.assertEqual(set(self.root.iterdir()),before);self.assertFalse(self.path.exists())
        r=self.apply(p);self.assertEqual(r['state'],'confirmed');self.assertIn(signal.BEGIN,self.path.read_bytes());self.assertIsNone(r['backup'])
    def test_no_consent_or_cooperation_no_files(self):
        p=self.preview();before=set(self.root.iterdir())
        for consent,cooperative in ((False,True),(True,False)):
            with self.assertRaises(PermissionError):signal.apply(self.root,self.home,p,consent=consent,cooperative=cooperative)
        self.assertEqual(set(self.root.iterdir()),before)
    def test_existing_bytes_metadata_backup_and_restore(self):
        raw=b'\xef\xbb\xbfUser instruction\r\n';self.path.write_bytes(raw);self.path.chmod(0o640)
        subprocess.run(['/usr/bin/xattr','-w','com.dosuti.fixture','fixture',str(self.path)],check=True)
        from getpass import getuser
        subprocess.run(['/bin/chmod','+a',getuser()+' allow read',str(self.path)],check=True)
        old=signal.inspect_file(self.root);r=self.apply();self.assertTrue(self.path.read_bytes().startswith(raw))
        self.assertEqual(signal.inspect_file(self.root)['metadata'],old['metadata']);backup=Path(r['backup_root'])/r['backup']
        self.assertFalse(backup.is_relative_to(self.root));self.assertEqual(backup.read_bytes(),raw)
        restored=signal.restore(self.root,self.home,r,consent=True,cooperative=True)
        self.assertEqual(restored['state'],'confirmed');self.assertEqual(self.path.read_bytes(),raw);self.assertEqual(signal.inspect_file(self.root)['metadata'],old['metadata'])
    def test_idempotence_and_mode_changes_remove_only_owned_block(self):
        raw=b'User instructions\n';self.path.write_bytes(raw);self.apply();files=set(self.home.rglob('*'));self.assertEqual(self.apply()['state'],'unchanged');self.assertEqual(files,set(self.home.rglob('*')))
        self.mode('on-demand');self.assertEqual(self.apply()['state'],'unchanged');self.mode('off');self.apply();self.assertEqual(self.path.read_bytes(),raw)
    def test_off_does_not_create_agents(self):
        self.mode('off');self.assertEqual(self.apply()['state'],'unchanged');self.assertFalse(self.path.exists())
    def test_stale_preview_and_policy_conflict_preserve_foreign_bytes(self):
        self.path.write_bytes(b'User\n');p=self.preview();self.path.write_bytes(b'Editor\n')
        with self.assertRaises(ValueError):self.apply(p)
        self.assertEqual(self.path.read_bytes(),b'Editor\n');p=self.preview();self.mode('off')
        with self.assertRaises(ValueError):self.apply(p)
    def test_override_and_duplicate_unknown_blocks_refuse(self):
        (self.root/'AGENTS.override.md').write_bytes(b'override')
        with self.assertRaises(ValueError):self.preview()
        (self.root/'AGENTS.override.md').unlink()
        for raw in (signal.BEGIN+b'unknown\n',signal.BLOCK+signal.BLOCK):
            self.path.write_bytes(raw)
            with self.assertRaises(ValueError):self.preview()
            self.assertEqual(self.path.read_bytes(),raw)
    def test_symlink_hardlink_fifo_refuse_without_blocking(self):
        other=self.base/'foreign';other.write_bytes(b'foreign')
        self.path.symlink_to(other)
        with self.assertRaises((ValueError,OSError)):self.preview()
        self.path.unlink();os.link(other,self.path)
        with self.assertRaises((ValueError,OSError)):self.preview()
        self.path.unlink();os.mkfifo(self.path)
        with self.assertRaises((ValueError,OSError)):self.preview()
        self.assertEqual(other.read_bytes(),b'foreign')
    def test_initial_collision_preserves_foreign_file_no_retry(self):
        p=self.preview();entered=[]
        def fault(point):
            if point=='before_replace':entered.append(True);self.path.write_bytes(b'Foreign appeared')
        with self.assertRaises(signal.PublishError):self.apply(p,fault=fault)
        self.assertEqual(entered,[True]);self.assertEqual(self.path.read_bytes(),b'Foreign appeared')
    def test_write_flush_errors_and_interrupt_receipts(self):
        self.path.write_bytes(b'User\n')
        for point in ('stage_write','stage_flush','before_replace'):
            def fault(p):
                if p==point:raise OSError('injected '+p)
            with self.assertRaises(signal.PublishError):self.apply(fault=fault)
            self.assertEqual(self.path.read_bytes(),b'User\n')
        def fault(p):
            if p=='after_replace':raise KeyboardInterrupt('after commit')
        with self.assertRaises(signal.PublishError) as caught:self.apply(fault=fault)
        self.assertIsInstance(caught.exception.cause,KeyboardInterrupt)
        self.assertEqual(signal.inspect_receipt(self.root,caught.exception.receipt),'published_matching')
    def test_restore_refuses_foreign_edit_and_backup_tampering(self):
        self.path.write_bytes(b'User\n');r=self.apply();self.path.write_bytes(b'Editor\n')
        with self.assertRaises(ValueError):signal.restore(self.root,self.home,r,consent=True,cooperative=True)
        self.assertEqual(self.path.read_bytes(),b'Editor\n')
    def test_parent_swap_preserves_redirect(self):
        self.path.write_bytes(b'User\n');foreign=self.base/'foreign-parent';foreign.mkdir();(foreign/'AGENTS.md').write_bytes(b'Foreign\n');entered=[]
        def fault(p):
            if p=='before_cas':entered.append(True);self.root.rename(self.base/'held');foreign.rename(self.root)
        with self.assertRaises(signal.PublishError):self.apply(fault=fault)
        self.assertEqual(entered,[True]);self.assertEqual(self.path.read_bytes(),b'Foreign\n')
    def test_zero_and_short_write(self):
        self.path.write_bytes(b'User\n')
        with self.assertRaises(signal.PublishError):self.apply(write_fn=lambda fd,data:0)
        self.assertEqual(self.path.read_bytes(),b'User\n');self.assertEqual(self.apply(write_fn=lambda fd,data:os.write(fd,data[:2]))['state'],'confirmed')
    def test_metadata_copy_failure_refuses_without_changing_original(self):
        self.path.write_bytes(b'User\n');old=signal.inspect_file(self.root)
        with patch.object(signal.store,'copy_metadata',side_effect=OSError('metadata unsupported')):
            with self.assertRaises(signal.PublishError):self.apply()
        self.assertEqual(self.path.read_bytes(),b'User\n');self.assertEqual(signal.inspect_file(self.root),old)
    def test_backup_tamper_cannot_be_restored(self):
        self.path.write_bytes(b'User\n');r=self.apply();target=self.path.read_bytes();backup=Path(r['backup_root'])/r['backup'];backup.write_bytes(b'Foreign backup')
        with self.assertRaises(ValueError):signal.restore(self.root,self.home,r,consent=True,cooperative=True)
        self.assertEqual(self.path.read_bytes(),target);self.assertEqual(backup.read_bytes(),b'Foreign backup')
    def test_two_processes_share_lock_and_only_one_preview_commits(self):
        import selectors,sys,time
        self.path.write_bytes(b'User\n');p=self.preview();plan=self.base/'plan.json';plan.write_text(json.dumps(p))
        script='''import sys,json
from pathlib import Path
import project_signal as s
root,home,plan=map(Path,sys.argv[1:]);expected=json.loads(plan.read_text())
def fault(point):
 if point=='before_lock':
  print('READY',flush=True)
  if sys.stdin.readline().strip()!='GO':raise RuntimeError('barrier missing')
try:
 result=s.apply(root,home,expected,consent=True,cooperative=True,fault=fault);print(result['state']);sys.exit(0)
except s.PublishError as e:
 print(type(e.cause).__name__,str(e.cause));sys.exit(3 if isinstance(e.cause,s.store.Conflict) else 4)
'''
        env=dict(os.environ,PYTHONPATH=str(Path(signal.__file__).parent),PYTHONDONTWRITEBYTECODE='1');children=[];sel=selectors.DefaultSelector()
        try:
            for _ in range(2):
                child=subprocess.Popen([sys.executable,'-B','-c',script,str(self.root),str(self.home),str(plan)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env)
                children.append(child);sel.register(child.stdout,selectors.EVENT_READ,child)
            ready=[];deadline=time.monotonic()+5
            while len(ready)<2:
                events=sel.select(max(0,deadline-time.monotonic()));self.assertTrue(events,'native writers did not reach barrier')
                for key,_ in events:
                    line=key.fileobj.readline();self.assertEqual(line.strip(),'READY');ready.append(key.data);sel.unregister(key.fileobj)
            self.assertEqual(len(ready),2)
            for child in children:child.stdin.write('GO\n');child.stdin.flush()
            results=[]
            for child in children:
                out,err=child.communicate(timeout=10);results.append(child.returncode);self.assertFalse(err,err)
            self.assertEqual(sorted(results),[0,3]);self.assertEqual(self.path.read_bytes(),b'User\n'+signal.BLOCK)
        finally:
            sel.close()
            for child in children:
                if child.poll() is None:child.kill()
                child.wait(timeout=5)
                for stream in (child.stdin,child.stdout,child.stderr):
                    if stream:stream.close()
    def test_backup_and_stage_collisions_preserve_foreign_files(self):
        self.path.write_bytes(b'User\n');backups=signal.backup_directory(self.home)
        for kind,token in [('backup','0'*32),('stage','1'*32)]:
            foreign=(backups if kind=='backup' else self.root)/('.dosuti-agents-'+kind+'-'+token);foreign.write_bytes(b'Foreign')
            with patch.object(signal.store,'new_id',return_value=token) as called:
                with self.assertRaises(signal.PublishError):self.apply()
                self.assertEqual(called.call_count,1)
            self.assertEqual(foreign.read_bytes(),b'Foreign');self.assertEqual(self.path.read_bytes(),b'User\n')
    def test_partial_stage_and_cleanup_error_are_not_hidden(self):
        self.path.write_bytes(b'User\n')
        def fail(point):
            if point=='stage_flush':raise OSError('incomplete stage')
        with self.assertRaises(signal.PublishError):self.apply(fault=fail)
        stages=list(self.root.glob('.dosuti-agents-stage-*'));self.assertEqual(len(stages),1);old=stages[0].read_bytes()
        original=signal.store.os.close;state={'armed':False,'raised':False}
        def fault(point):
            if point=='verification':state['armed']=True
        def close(fd):
            original(fd)
            if state['armed'] and not state['raised']:
                state['raised']=True;raise OSError('cleanup close diagnostic')
        with patch.object(signal.store.os,'close',side_effect=close):
            with self.assertRaises(signal.PublishError) as caught:self.apply(fault=fault)
        self.assertTrue(state['raised']);self.assertEqual(caught.exception.receipt['state'],'confirmed')
        self.assertEqual(str(caught.exception.cleanup_errors[0]),'cleanup close diagnostic')
        self.assertEqual(stages[0].read_bytes(),old);self.assertEqual(self.path.read_bytes(),b'User\n'+signal.BLOCK)
