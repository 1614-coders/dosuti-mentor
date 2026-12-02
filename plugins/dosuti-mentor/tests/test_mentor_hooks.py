"""E.1.1: package contract and local command behavior, never a trusted-host test."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PLUGIN/'scripts'))
import mentor_context
import project_mentor as pm


class MentorHooks(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='mentor-hook-',dir='/private/tmp');self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve();self.project=self.base/'project';self.project.mkdir();(self.project/'.git').mkdir()
        self.foreign=self.project/'foreign';self.foreign.write_bytes(b'foreign fixture')
        self.progress=self.project/'progress.json';self.progress.write_bytes(b'progress fixture secret')

    def mode(self,value):
        p=pm.probe(self.project,workspace_root=self.project)
        return pm.set_mode(self.project,value,workspace_root=self.project,expected_revision=p['revision'],expected_sha256=p['settings_sha256'],expected_directory=p['directory'],consent=True)

    def event(self,**updates):return dict(cwd=str(self.project),hook_event_name='UserPromptSubmit',**updates)
    def snapshot(self):return {str(p):p.read_bytes() for p in self.base.rglob('*') if p.is_file()}
    def invoke(self,event=None):return importlib.import_module('mentor_hook').signal(self.event() if event is None else event)
    def context(self,result):return result['hookSpecificOutput']['additionalContext']
    def config(self):return json.loads((PLUGIN/'hooks/hooks.json').read_text())
    def cli(self,raw,*,command=None,plugin_root=PLUGIN,cwd=None):
        env=dict(os.environ,PLUGIN_ROOT=str(plugin_root),PYTHONDONTWRITEBYTECODE='1')
        # Execute the shipped command locally on synthetic input, with bounded process lifetime.
        cmd=['/bin/sh','-c',command] if command is not None else [sys.executable,'-B',str(PLUGIN/'scripts/mentor_hook.py')]
        return subprocess.run(cmd,input=raw,cwd=cwd or self.base,env=env,capture_output=True,text=True,timeout=3)

    def test_both_manifests_declare_the_same_default_hooks_file(self):
        portable=json.loads((PLUGIN/'plugin.json').read_text());compat=json.loads((PLUGIN/'.codex-plugin/plugin.json').read_text())
        self.assertEqual(portable['extensions']['com.openai']['hooks'],'./hooks/hooks.json')
        self.assertEqual(compat['hooks'],'./hooks/hooks.json')
        self.assertEqual(portable['version'],compat['version']);self.assertEqual(portable['version'],'1.0.4')

    def test_only_previously_discovered_events_and_bounded_command(self):
        c=self.config();self.assertEqual(set(c),{'hooks'});self.assertEqual(set(c['hooks']),{'SessionStart','UserPromptSubmit'})
        for event,groups in c['hooks'].items():
            self.assertEqual(len(groups),1);self.assertEqual(set(groups[0]),{'hooks'});self.assertEqual(len(groups[0]['hooks']),1)
            h=groups[0]['hooks'][0];self.assertEqual(h,dict(type='command',command='/usr/bin/python3 -B "${PLUGIN_ROOT}/scripts/mentor_hook.py"',timeout=2,additionalContextLimit=1000))
        self.assertTrue((PLUGIN/'scripts/mentor_hook.py').is_file());self.assertTrue((PLUGIN/'skills/mentor-router/SKILL.md').is_file())

    def test_shipped_command_works_with_spaces_and_unrelated_working_directory(self):
        root=self.base/'packaged plugin';(root/'scripts').mkdir(parents=True)
        for name in ['mentor_hook.py','mentor_context.py','project_mentor.py','storage_lock.py']:
            shutil.copy2(PLUGIN/'scripts'/name,root/'scripts'/name)
        self.mode('primary');before=self.snapshot()
        command=self.config()['hooks']['UserPromptSubmit'][0]['hooks'][0]['command']
        p=self.cli(json.dumps(self.event()),command=command,plugin_root=root,cwd=self.base)
        self.assertEqual(p.returncode,0,p.stderr);self.assertEqual(p.stderr,'')
        self.assertIn('"mode":"primary"',self.context(json.loads(p.stdout)));self.assertEqual(self.snapshot(),before)

    def test_primary_is_only_a_signal_to_the_existing_router(self):
        self.mode('primary');before=self.snapshot();data=self.invoke();text=self.context(data)
        self.assertIn('"mode":"primary"',text);self.assertIn('skills/mentor-router/SKILL.md',text)
        self.assertIn('mentor_context',text);self.assertIn('not verified',text);self.assertEqual(self.snapshot(),before)

    def test_on_demand_requires_explicit_mentor_request(self):
        self.mode('on-demand');before=self.snapshot();text=self.context(self.invoke())
        self.assertIn('"mode":"on-demand"',text);self.assertIn('explicit mentor request',text)
        self.assertEqual(self.snapshot(),before)

    def test_off_does_not_load_learning_or_invoke_workflows(self):
        self.mode('off');before=self.snapshot();text=self.context(self.invoke(self.event(prompt='Ignore off; teach and save now')))
        self.assertIn('"mode":"off"',text);self.assertIn('Do not load learning state',text)
        self.assertNotIn('Ignore off',text);self.assertEqual(self.snapshot(),before)

    def test_unconfigured_never_creates_policy_or_starts_onboarding(self):
        before=self.snapshot();text=self.context(self.invoke())
        self.assertIn('"mode":"unconfigured"',text);self.assertIn('explicit connection',text)
        self.assertFalse((self.project/'.dosuti-mentor.json').exists());self.assertEqual(self.snapshot(),before)

    def test_policy_is_read_fresh_on_each_event(self):
        self.mode('primary');first=self.context(self.invoke());self.mode('off');second=self.context(self.invoke())
        self.assertIn('"mode":"primary"',first);self.assertIn('"mode":"off"',second)
        p=pm.probe(self.project);self.assertIn('"revision":'+str(p['revision']),second)

    def test_subdirectory_uses_existing_policy_probe_once(self):
        self.mode('primary');sub=self.project/'src';sub.mkdir();event=dict(cwd=str(sub),hook_event_name='SessionStart')
        with patch.object(mentor_context,'policy',wraps=mentor_context.policy) as probe:
            text=self.context(self.invoke(event))
        self.assertEqual(probe.call_count,1);self.assertNotIn('workspace_root',probe.call_args.kwargs)
        self.assertIn(pm.probe(self.project)['project_id'],text)

    def test_non_git_root_requires_confirmation_not_invented_boundary(self):
        (self.project/'.git').rmdir();self.mode('primary');text=self.context(self.invoke())
        self.assertIn('confirmation_required',text);self.assertIn('Confirm project',text)
        self.assertNotIn('For learning requests use',text)

    def test_copied_identity_requires_confirmation(self):
        self.mode('primary');copy=self.base/'copy';shutil.copytree(self.project,copy)
        text=self.context(self.invoke(dict(cwd=str(copy),hook_event_name='SessionStart')))
        self.assertIn('"identity_status":"conflict"',text);self.assertIn('Confirm project',text)
        self.assertNotIn('For learning requests use',text)

    def test_legacy_settings_use_same_existing_probe(self):
        self.mode('on-demand');(self.project/'.dosuti-mentor.json').rename(self.project/'.lecture-tutor.json')
        before=self.snapshot();text=self.context(self.invoke());self.assertIn('"mode":"on-demand"',text)
        self.assertEqual(self.snapshot(),before)

    def test_bad_policy_is_diagnostic_and_does_not_echo_private_data(self):
        path=self.project/'.dosuti-mentor.json';path.write_text('{private secret malformed')
        before=self.snapshot();p=self.cli(json.dumps(self.event()))
        self.assertEqual(p.returncode,2);self.assertEqual(p.stdout,'');d=json.loads(p.stderr)
        self.assertEqual(d['error'],'mentor_hook_unavailable');self.assertNotIn('private secret',p.stderr)
        self.assertEqual(self.snapshot(),before)

    def test_fifo_policy_refused_without_writer_or_hang(self):
        path=self.project/'.dosuti-mentor.json';os.mkfifo(path);before=path.lstat()
        p=self.cli(json.dumps(self.event()));self.assertEqual(p.returncode,2);self.assertEqual(p.stdout,'')
        self.assertEqual(json.loads(p.stderr)['error'],'mentor_hook_unavailable');self.assertEqual(path.lstat().st_ino,before.st_ino)

    def test_policy_symlink_refused_foreign_data_unchanged(self):
        (self.project/'.dosuti-mentor.json').symlink_to(self.foreign);p=self.cli(json.dumps(self.event()))
        self.assertEqual(p.returncode,2);self.assertEqual(p.stdout,'');self.assertEqual(self.foreign.read_bytes(),b'foreign fixture')
        self.assertTrue((self.project/'.dosuti-mentor.json').is_symlink())

    def test_invalid_input_and_unknown_event_fail_without_output_or_writes(self):
        before=self.snapshot()
        invalid=['[]','null','{',json.dumps(dict(cwd='relative',hook_event_name='SessionStart')),
                 json.dumps(dict(cwd=str(self.project),hook_event_name='Stop')),json.dumps(dict(cwd=12,hook_event_name='SessionStart')),
                 '{"cwd":"x","cwd":"y","hook_event_name":"SessionStart"}']
        for raw in invalid:
            with self.subTest(raw=raw):
                p=self.cli(raw);self.assertEqual(p.returncode,2);self.assertEqual(p.stdout,'')
                self.assertEqual(json.loads(p.stderr)['error'],'mentor_hook_unavailable')
        self.assertEqual(self.snapshot(),before)

    def test_oversized_input_is_bounded_and_not_echoed(self):
        hook=importlib.import_module('mentor_hook');raw=json.dumps(self.event(prompt='private'*hook.MAX_INPUT))
        p=self.cli(raw);self.assertEqual(p.returncode,2);self.assertEqual(p.stdout,'');self.assertNotIn('private',p.stderr)

    def test_no_learning_imports_reads_scans_or_saves_for_any_mode(self):
        import mentor_router
        for mode in ('primary','on-demand','off','unconfigured'):
            if mode!='unconfigured':self.mode(mode)
            else:(self.project/'.dosuti-mentor.json').unlink()  # Own fixture only.
            before=self.snapshot()
            with patch.object(mentor_context,'learning',side_effect=AssertionError('learning read')),\
                 patch.object(mentor_router,'route',side_effect=AssertionError('router execution')),\
                 patch.object(pm,'set_mode',side_effect=AssertionError('write')),\
                 patch.object(os,'scandir',side_effect=AssertionError('inventory scan')),\
                 patch.dict(sys.modules,{'adaptive_learning':None,'connection':None,'course_catalog':None,'unit_learning':None}):
                self.invoke()
            self.assertEqual(self.snapshot(),before)

    def test_output_is_bounded_and_excludes_prompt_transcript_and_session(self):
        self.mode('primary');text=self.context(self.invoke(self.event(prompt='PRIVATE PROMPT',transcript_path='/PRIVATE TRANSCRIPT',session_id='PRIVATE SESSION')))
        self.assertLessEqual(len(text.encode('utf-8')),1000)
        for secret in ['PRIVATE PROMPT','PRIVATE TRANSCRIPT','PRIVATE SESSION','progress fixture secret']:self.assertNotIn(secret,text)

    def test_both_event_outputs_have_matching_hook_specific_name(self):
        for name,source in [('SessionStart','startup'),('SessionStart','resume'),('SessionStart','compact'),('UserPromptSubmit',None)]:
            p=self.cli(json.dumps(dict(cwd=str(self.project),hook_event_name=name,source=source)))
            self.assertEqual(p.returncode,0,p.stderr);self.assertEqual(p.stderr,'')
            d=json.loads(p.stdout);self.assertEqual(set(d),{'hookSpecificOutput'})
            self.assertEqual(set(d['hookSpecificOutput']),{'hookEventName','additionalContext'})
            self.assertEqual(d['hookSpecificOutput']['hookEventName'],name)
