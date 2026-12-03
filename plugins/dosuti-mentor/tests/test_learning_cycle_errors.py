"""D-AUD-01: CLI diagnostics through actual policy publication and cleanup."""
import contextlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import test_learning_cycle as fixtures
import learning_cycle as cycle
import project_mentor as pm


class LearningCycleErrors(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.LearningCycle();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.mode('off');self.project=self.f.project
        self.menu=self.f.begin();self.before=self.menu['policy']
        self.path=self.project/'.dosuti-mentor.json';self.old=self.path.read_bytes()
        self.foreign=self.project/'foreign';self.foreign.write_bytes(b'foreign instructions')
        self.home_before=self.home_bytes()
        self.accepted=self.f.f.base/'accepted-policy.json';self.accepted.write_text(json.dumps(self.menu))

    def home_bytes(self):
        return {str(p):p.read_bytes() for p in self.f.home.rglob('*') if p.is_file()}

    def cli(self,action='choose-mode',extra=None):
        argv=['learning_cycle','--action',action,'--project',str(self.project),'--workspace-root',str(self.project),
              '--home',str(self.f.home),'--accepted-file',str(self.accepted),'--consent']
        argv+=['--mode','primary'] if extra is None else extra
        out=io.StringIO();err=io.StringIO()
        with patch.object(sys,'argv',argv),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            rc=cycle.main()
        return rc,out.getvalue(),err.getvalue()

    def policy_fault(self,kind):
        old_set=pm.set_mode;old_flock=fcntl.flock;old_close=os.close;old_replace=os.replace
        reached=[];raised=[];armed=False
        def fault(point):
            nonlocal armed
            target='before_publish' if kind in ('before','before_plain') else 'after_publish' if kind=='interrupt' else 'verification'
            if point==target:
                reached.append(point);armed=True
                if kind=='confirmed':return
                if kind in ('before','interrupt'):raise KeyboardInterrupt('primary-'+kind)
                if kind!='publication_error':raise ValueError('primary-'+kind)
        def writer(*args,**kwargs):
            try:return old_set(*args,**kwargs,fault=fault)
            except BaseException as e:raised.append(e);raise
        def unlock(fd,operation):
            old_flock(fd,operation)
            if operation==fcntl.LOCK_UN and armed and kind in ('before','verification_unlock','confirmed'):
                reached.append('unlock');raise OSError(errno.EIO,'secondary-unlock')
        def close(fd):
            info=os.fstat(fd);parent=(info.st_dev,info.st_ino)==(self.before['directory']['device'],self.before['directory']['inode'])
            old_close(fd)
            # Report a secondary error after a real close, never leak the fixture FD.
            if armed and parent and kind=='verification_close':
                reached.append('parent_close');raise OSError(errno.EIO,'secondary-parent-close')
        def replace(*args,**kwargs):
            if kind=='publication_error':
                reached.append('replace');raise OSError(errno.EIO,'primary-publication')
            return old_replace(*args,**kwargs)
        with patch.object(pm,'set_mode',side_effect=writer) as calls,patch.object(fcntl,'flock',side_effect=unlock),\
             patch.object(os,'close',side_effect=close),patch.object(os,'replace',side_effect=replace) as publishes:
            rc,out,err=self.cli()
        self.assertEqual(calls.call_count,1,'Never replay an interrupted write')
        self.assertEqual(publishes.call_count,0 if kind in ('before','before_plain') else 1)
        self.assertEqual(rc,2);self.assertEqual(out,'');data=json.loads(err);self.assertIs(data['saved'],False)
        self.assertEqual(self.foreign.read_bytes(),b'foreign instructions');self.assertEqual(self.home_bytes(),self.home_before)
        actual=pm.probe(self.project,workspace_root=self.project)
        unchanged=kind in ('before','before_plain','publication_error')
        self.assertEqual(actual['revision'],self.before['revision']+(0 if unchanged else 1))
        self.assertEqual(actual['project_id'],self.before['project_id'])
        self.assertEqual(actual['mode'],'off' if unchanged else 'primary')
        if unchanged:self.assertEqual(self.path.read_bytes(),self.old)
        self.assertEqual(len(raised),1)
        if kind=='before_plain':
            self.assertEqual(data['error'],'ValueError');self.assertEqual(data['message'],'primary-before_plain')
            self.assertEqual(reached,['before_publish']);return
        error=raised[0]
        self.assertIsInstance(error,pm.CleanupFailure if kind=='before' else pm.CommitInterrupted)
        self.assertEqual(data['cause'],pm.error_details(error.cause))
        self.assertEqual(data['cleanup_errors'],[pm.error_details(e) for e in error.cleanup_errors])
        outcome='not_submitted' if kind=='before' else 'confirmed' if kind=='confirmed' else 'unverified'
        self.assertEqual(data['outcome'],outcome)
        self.assertEqual(data['receipt'],None if kind=='before' else error.receipt)
        self.assertEqual(data['error'],'project_write_not_submitted' if kind=='before' else 'project_write_not_confirmed')
        if kind!='before':
            self.assertEqual(data['receipt']['revision'],self.before['revision']+1)
            self.assertEqual(data['receipt']['project_id'],self.before['project_id'])
            if not unchanged:self.assertEqual(data['receipt']['sha256'],actual['settings_sha256'])
        expected={'before':['before_publish','unlock'],'interrupt':['after_publish'],
                  'verification_unlock':['verification','unlock'],'verification_close':['verification','parent_close'],
                  'confirmed':['verification','unlock'],'publication_error':['replace']}
        self.assertEqual(reached,expected[kind])
        secondary=kind in ('before','verification_unlock','verification_close')
        self.assertEqual(len(data['cleanup_errors']),1 if secondary else 0)
        if secondary:
            self.assertEqual(data['cleanup_errors'][0]['errno'],errno.EIO)
            self.assertIn('secondary-',data['cleanup_errors'][0]['message'])
        self.assertEqual(data['cause']['type'],'KeyboardInterrupt' if kind in ('before','interrupt') else 'OSError' if kind in ('confirmed','publication_error') else 'ValueError')

    def test_before_publication_interrupt_and_secondary_unlock_no_write(self):self.policy_fault('before')
    def test_after_publication_interrupt_retains_receipt_no_replay(self):self.policy_fault('interrupt')
    def test_verification_primary_and_unlock_secondary(self):self.policy_fault('verification_unlock')
    def test_verification_primary_and_parent_close_secondary(self):self.policy_fault('verification_close')
    def test_confirmed_commit_cleanup_failure_still_not_success(self):self.policy_fault('confirmed')
    def test_publication_error_is_unverified_not_assumed_not_submitted(self):self.policy_fault('publication_error')
    def test_plain_prepublication_error_keeps_diagnostic_and_old_bytes(self):self.policy_fault('before_plain')

    def test_successful_mode_change_once_keeps_identity_and_progress(self):
        with patch.object(pm,'set_mode',wraps=pm.set_mode) as writer:
            rc,out,err=self.cli()
        self.assertEqual(writer.call_count,1);self.assertEqual(rc,0);self.assertEqual(err,'')
        data=json.loads(out);actual=pm.probe(self.project,workspace_root=self.project)
        self.assertEqual(data['action'],'configured');self.assertEqual(data['mode'],'primary')
        for key in ('project_id','revision','settings_sha256','directory','mode'):self.assertEqual(data[key],actual[key])
        self.assertEqual(data['revision'],self.before['revision']+1);self.assertEqual(data['project_id'],self.before['project_id'])
        self.assertEqual(self.home_bytes(),self.home_before);self.assertEqual(self.foreign.read_bytes(),b'foreign instructions')

    def test_signal_writer_cli_retains_existing_error_contract(self):
        import project_signal as signal
        self.f.mode('primary');agents=self.project/'AGENTS.md';agents.write_bytes(b'User instructions\n')
        self.accepted.write_text(json.dumps(signal.preview(self.project,self.f.home)))
        original=signal.apply;entered=[];raised=[]
        def fault(point):
            if point=='after_replace':entered.append(point);raise KeyboardInterrupt('signal-primary')
        def apply(*args,**kwargs):
            try:return original(*args,**kwargs,fault=fault)
            except signal.PublishError as e:raised.append(e);raise
        with patch.object(signal,'apply',side_effect=apply) as writer:
            rc,out,err=self.cli('signal-apply',['--cooperative'])
        self.assertEqual(writer.call_count,1);self.assertEqual(entered,['after_replace'])
        self.assertEqual(rc,2);self.assertEqual(out,'');data=json.loads(err)
        self.assertEqual(data['error'],'project_signal_interrupted');self.assertIs(data['saved'],False)
        self.assertEqual(len(raised),1);self.assertEqual(data['receipt'],raised[0].receipt)
        self.assertEqual(data['cause'],pm.error_details(raised[0].cause))
        self.assertEqual(data['cleanup_errors'],[pm.error_details(e) for e in raised[0].cleanup_errors])
        self.assertTrue(agents.read_bytes().startswith(b'User instructions\n'));self.assertIn(signal.BEGIN,agents.read_bytes())
        self.assertEqual(self.foreign.read_bytes(),b'foreign instructions')
        # The signal writer adds only its own backup/receipt; existing course bytes survive.
        for path,raw in self.home_before.items():self.assertEqual(Path(path).read_bytes(),raw)
