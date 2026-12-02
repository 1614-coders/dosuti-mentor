"""B-AUD-01/02: bounded real FIFO processes and real CLI publication/cleanup paths."""
import contextlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import project_mentor as pm


class ProjectMentorAudit(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='mentor-audit-regression-',dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve()

    def cli(self,code=None,args=()):
        command=([sys.executable,'-B',pm.__file__] if code is None else [sys.executable,'-B','-c',code])
        env=dict(os.environ,PYTHONPATH=str(Path(pm.__file__).parent),PYTHONDONTWRITEBYTECODE='1')
        # subprocess.run kills and reaps a blocked child on timeout. No FIFO writer.
        return subprocess.run(command+list(args),env=env,capture_output=True,text=True,timeout=2)

    def fifo(self,name):
        path=self.root/name;os.mkfifo(path,0o600);before=path.lstat()
        p=self.cli(args=['--cwd',str(self.root),'--workspace-root',str(self.root)])
        self.assertEqual(p.returncode,2,p.stderr);self.assertEqual(p.stdout,'')
        error=json.loads(p.stderr);self.assertEqual(error['error'],'ValueError')
        self.assertIn('ordinary',error['reason'])
        self.assertEqual(path.lstat().st_ino,before.st_ino)
        self.assertEqual({q.name for q in self.root.iterdir()},{name})

    def test_current_fifo_without_writer_cli_refuses_without_hang(self):
        self.fifo('.dosuti-mentor.json')

    def test_legacy_fifo_without_writer_cli_refuses_without_hang(self):
        self.fifo('.lecture-tutor.json')

    def test_regular_to_fifo_at_open_boundary_still_refuses(self):
        code='''import os,sys
from pathlib import Path
import project_mentor as p
root=Path(sys.argv[1]);name=sys.argv[2];original=p.os.open;invoked=False
# Real namespace substitution immediately before the settings open syscall.
def swapped(path,flags,*args,**kwargs):
 global invoked
 if path==name and not invoked:
  invoked=True;(root/name).unlink();os.mkfifo(root/name,0o600)
 return original(path,flags,*args,**kwargs)
p.os.open=swapped
sys.argv=['project_mentor','--cwd',str(root),'--workspace-root',str(root)]
p.main()
'''
        for name in ['.dosuti-mentor.json','.lecture-tutor.json']:
            with self.subTest(name=name):
                path=self.root/name;path.write_text('{}')
                p=self.cli(code,[str(self.root),name])
                self.assertEqual(p.returncode,2,p.stderr);self.assertEqual(json.loads(p.stderr)['error'],'ValueError')
                self.assertIn('ordinary',json.loads(p.stderr)['reason'])
                self.assertEqual({q.name for q in self.root.iterdir()},{name})
                path.unlink()  # Own disposable FIFO, no foreign object.

    def test_regular_to_symlink_at_open_boundary_does_not_follow(self):
        code='''import os,sys
from pathlib import Path
import project_mentor as p
root=Path(sys.argv[1]);original=p.os.open;invoked=False
def swapped(path,flags,*args,**kwargs):
 global invoked
 if path=='.dosuti-mentor.json' and not invoked:
  invoked=True;(root/path).unlink();(root/path).symlink_to(root/'foreign')
 return original(path,flags,*args,**kwargs)
p.os.open=swapped
sys.argv=['project_mentor','--cwd',str(root),'--workspace-root',str(root)]
p.main()
'''
        (self.root/'.dosuti-mentor.json').write_text('{}');foreign=self.root/'foreign';foreign.write_bytes(b'foreign')
        p=self.cli(code,[str(self.root)]);self.assertEqual(p.returncode,2,p.stderr)
        self.assertEqual(foreign.read_bytes(),b'foreign');self.assertTrue((self.root/'.dosuti-mentor.json').is_symlink())

    def run_fault_cli(self,kind):
        first=pm.probe(self.root,workspace_root=self.root)
        pm.set_mode(self.root,'off',workspace_root=self.root,consent=True,expected_revision=0,
                    expected_sha256=None,expected_directory=first['directory'])
        before=pm.probe(self.root,workspace_root=self.root)
        old_bytes=(self.root/'.dosuti-mentor.json').read_bytes()
        foreign=self.root/'foreign';foreign.write_bytes(b'foreign')
        progress=self.root/'progress.sqlite3';progress.write_bytes(b'progress fixture')
        original_set=pm.set_mode;original_flock=fcntl.flock;original_close=pm.os.close
        entered=[];armed=False
        def fault(point):
            nonlocal armed
            if kind=='confirmed_unlock' and point=='verification':armed=True
            if kind in ('verification_unlock','verification_close') and point=='verification':
                entered.append(point);armed=True;raise ValueError('primary-verification')
            if kind=='before_submit' and point=='before_publish':
                entered.append(point);armed=True;raise ValueError('primary-before-submit')
            if kind=='keyboard_interrupt' and point=='after_publish':
                entered.append(point);raise KeyboardInterrupt('primary-interrupt')
        def set_mode(*args,**kwargs):return original_set(*args,**kwargs,fault=fault)
        def flock(fd,operation):
            original_flock(fd,operation)
            if operation==fcntl.LOCK_UN and armed and kind in ('verification_unlock','confirmed_unlock','before_submit'):
                entered.append('unlock');raise OSError(errno.EIO,'secondary-unlock')
        def close(fd):
            info=os.fstat(fd);is_parent=(info.st_dev,info.st_ino)==(before['directory']['device'],before['directory']['inode'])
            original_close(fd)
            if kind=='verification_close' and armed and is_parent:
                entered.append('parent_close');raise OSError(errno.EIO,'secondary-parent-close')
        argv=['project_mentor','--cwd',str(self.root),'--workspace-root',str(self.root),'--set-mode','primary',
              '--consent','--expected-revision',str(before['revision']),'--expected-sha256',before['settings_sha256'],
              '--expected-device',str(before['directory']['device']),'--expected-inode',str(before['directory']['inode'])]
        out=io.StringIO();err=io.StringIO()
        with patch.object(sys,'argv',argv),patch.object(pm,'set_mode',side_effect=set_mode),patch.object(fcntl,'flock',side_effect=flock),patch.object(pm.os,'close',side_effect=close),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:pm.main()
        self.assertEqual(caught.exception.code,2);self.assertEqual(out.getvalue(),'')
        result=json.loads(err.getvalue())
        self.assertEqual(foreign.read_bytes(),b'foreign');self.assertEqual(progress.read_bytes(),b'progress fixture')
        after=pm.probe(self.root,workspace_root=self.root)
        if kind=='before_submit':
            self.assertEqual(result['outcome'],'not_submitted');self.assertIsNone(result['receipt'])
            self.assertEqual((self.root/'.dosuti-mentor.json').read_bytes(),old_bytes)
            self.assertEqual(result['cause']['type'],'ValueError');self.assertEqual(result['cause']['message'],'primary-before-submit')
            self.assertEqual(entered,['before_publish','unlock'])
        else:
            self.assertEqual(result['error'],'project_write_not_confirmed')
            self.assertEqual(result['outcome'],'confirmed' if kind=='confirmed_unlock' else 'unverified')
            self.assertEqual(after['mode'],'primary');self.assertEqual(after['revision'],before['revision']+1)
            self.assertEqual(result['receipt']['sha256'],after['settings_sha256'])
            self.assertEqual(result['receipt']['project_id'],after['project_id'])
            if kind=='keyboard_interrupt':
                self.assertEqual(result['cause']['type'],'KeyboardInterrupt');self.assertEqual(result['cause']['message'],'primary-interrupt')
                self.assertEqual(entered,['after_publish'])
            elif kind=='confirmed_unlock':
                self.assertEqual(result['cause']['type'],'OSError');self.assertIn('secondary-unlock',result['cause']['message']);self.assertEqual(result['cause']['errno'],errno.EIO)
                self.assertEqual(entered,['unlock'])
            else:
                self.assertEqual(result['cause']['type'],'ValueError');self.assertEqual(result['cause']['message'],'primary-verification')
                self.assertEqual(entered,['verification','parent_close' if kind=='verification_close' else 'unlock'])
        expected_secondary=[] if kind in ('confirmed_unlock','keyboard_interrupt') else ['secondary-parent-close' if kind=='verification_close' else 'secondary-unlock']
        self.assertEqual(len(result['cleanup_errors']),len(expected_secondary))
        for record,message in zip(result['cleanup_errors'],expected_secondary):
            self.assertEqual(record['type'],'OSError');self.assertIn(message,record['message']);self.assertEqual(record['errno'],errno.EIO)

    def test_cli_verification_primary_and_unlock_secondary(self):
        self.run_fault_cli('verification_unlock')

    def test_cli_verification_primary_and_parent_close_secondary(self):
        self.run_fault_cli('verification_close')

    def test_cli_confirmed_commit_cleanup_error_still_exits_nonzero(self):
        self.run_fault_cli('confirmed_unlock')

    def test_cli_before_submit_primary_and_unlock_secondary_no_write(self):
        self.run_fault_cli('before_submit')

    def test_cli_keyboard_interrupt_after_publication_retains_receipt(self):
        self.run_fault_cli('keyboard_interrupt')
