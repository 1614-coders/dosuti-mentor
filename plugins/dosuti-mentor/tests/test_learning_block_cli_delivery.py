"""Real commits with only CLI delivery interrupted; never mock begin/submit/Receipt."""
import builtins,contextlib,io,json,sys
from pathlib import Path
import unittest
from unittest.mock import patch
import test_learning_block as fixtures
import learning_block as block
import learning_block_store as store
import unit_learning as ul


class CLIDelivery(unittest.TestCase):
    def run_case(self,action,fault):
        fixture=fixtures.LearningBlock();fixture.setUp()
        try:
            operation='delivery-'+action
            argv=['learning_block',action,'--project',str(fixture.project),'--workspace-root',str(fixture.project),'--session','synthetic','--operation-id',operation]
            block_id=operation if action=='begin' else 'block-a'
            if action!='begin':
                b=fixture.begin();fixture.b=b
                revision=b['revision'];value=fixture.packet()
                if action=='result':
                    r=fixture.submit();revision=r['revision']
                    value=dict(answer='The existing value is replaced',stage='solved_independently',details='Actual synthetic practice answer',hints=0,help=[])
                p=fixture.course.parent/'delivery-packet.json';p.write_text(json.dumps(value))
                argv+=['--block-id',block_id,'--expected-revision',str(revision),'--packet-file',str(p)]
            previous=fixture.f.path.read_bytes();before=ul.load(fixture.f.path)['revision'];fired=[]
            error=KeyboardInterrupt('delivery interrupted') if 'interrupt' in fault else BrokenPipeError('delivery pipe closed')
            real_dump=json.dumps
            def output(*args,**kwargs):
                if kwargs.get('file',sys.stdout) is sys.stdout:
                    fired.append(True);raise error
                return builtins.print(*args,**kwargs)
            def serialize(value,*a,**kw):
                if isinstance(value,dict) and value.get('commit_id')==operation and value.get('outcome')=='confirmed':
                    fired.append(True);raise error
                return real_dump(value,*a,**kw)
            class Buffered(io.StringIO):
                def flush(self):fired.append(True);raise error
            out=Buffered() if fault.startswith('flush_') else io.StringIO();err=io.StringIO()
            with contextlib.ExitStack() as scopes:
                scopes.enter_context(patch.object(sys,'argv',argv));scopes.enter_context(contextlib.redirect_stdout(out));scopes.enter_context(contextlib.redirect_stderr(err))
                if fault.startswith('stdout_'):scopes.enter_context(patch.object(block,'print',output,create=True))
                elif fault.startswith('json_'):scopes.enter_context(patch.object(block.json,'dumps',serialize))
                elif fault=='pre_submit_interrupt':
                    def before_submit(*a,**kw):fired.append(True);raise error
                    scopes.enter_context(patch.object(store.PinnedJournal,'write_file',before_submit))
                elif fault=='pre_replace_interrupt':
                    def before_replace(*a,**kw):fired.append(True);raise error
                    scopes.enter_context(patch.object(store.PinnedJournal,'replace',before_replace))
                code=block.main()
            self.assertTrue(fired,'fault hook must execute');self.assertEqual(code,2)
            message=json.loads(err.getvalue());self.assertFalse(message['saved']);self.assertEqual(message['cause']['type'],type(error).__name__);self.assertEqual(message['cleanup_errors'],[])
            journal=ul.load(fixture.f.path)
            if fault.startswith('pre_'):
                self.assertEqual(message['outcome'],'not_submitted');self.assertEqual(previous,fixture.f.path.read_bytes());self.assertEqual(journal['revision'],before)
                self.assertNotIn(operation,journal.get('_block_commits',{}))
                if fault=='pre_submit_interrupt':self.assertIsNone(message['receipt'])
                else:self.assertEqual(message['receipt']['commit_id'],operation)
            else:
                self.assertEqual(message['outcome'],'confirmed')
                self.assertGreater(journal['revision'],before)
                receipt=journal['_block_commits'][operation]['receipt'];self.assertEqual(message['receipt'],receipt)
                recovered=block.recover(fixture.project,session='synthetic',block_id=block_id,workspace_root=fixture.project)
                self.assertEqual(recovered['state']['commits'][operation],receipt)
            # Exact retry goes through the real CLI and may not replay the committed event.
            for retry in range(2):
                old=fixture.f.path.read_bytes();old_revision=ul.load(fixture.f.path)['revision'];out=io.StringIO();err=io.StringIO()
                with patch.object(sys,'argv',argv),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):code=block.main()
                self.assertEqual(code,0,err.getvalue());self.assertEqual(err.getvalue(),'');reply=json.loads(out.getvalue());j=ul.load(fixture.f.path)
                self.assertEqual(reply['commit_id'],operation);self.assertEqual(reply['outcome'],'confirmed')
                if not fault.startswith('pre_') or retry:
                    self.assertEqual(fixture.f.path.read_bytes(),old);self.assertEqual(j['revision'],old_revision)
                else:self.assertGreater(j['revision'],old_revision)
            self.assertEqual(fixture.f.read(lesson_id=fixture.lesson)['learning']['attempt_count'],1 if action=='result' else 0)
        finally:fixture.doCleanups()

    def cases(self,fault):
        for action in ('begin','flush','result'):
            with self.subTest(action=action):self.run_case(action,fault)

    def test_stdout_keyboard_interrupt_after_real_commit(self):self.cases('stdout_interrupt')
    def test_stdout_broken_pipe_after_real_commit(self):self.cases('stdout_oserror')
    def test_serialization_keyboard_interrupt_after_real_commit(self):self.cases('json_interrupt')
    def test_serialization_oserror_after_real_commit(self):self.cases('json_oserror')
    def test_buffer_flush_keyboard_interrupt_after_real_commit(self):self.cases('flush_interrupt')
    def test_buffer_flush_oserror_after_real_commit(self):self.cases('flush_oserror')
    def test_keyboard_interrupt_before_submission(self):self.cases('pre_submit_interrupt')
    def test_keyboard_interrupt_before_native_replace(self):self.cases('pre_replace_interrupt')
