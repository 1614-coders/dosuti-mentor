"""macOS project policy: synthetic roots and no real learner home."""
import hashlib,json,os,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import project_mentor as pm

class ProjectMentor(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(prefix='mentor-policy-',dir='/private/tmp');self.addCleanup(self.tmp.cleanup);self.base=Path(self.tmp.name).resolve();self.root=self.base/'project';self.root.mkdir()
 def probe(self,root=None,**kw):return pm.probe(root or self.root,workspace_root=root or self.root,**kw)
 def set_mode(self,mode='primary',root=None,**kw):
  root=root or self.root;before=pm.probe(root,workspace_root=root)
  return pm.set_mode(root,mode,expected_revision=before['revision'],expected_sha256=before['settings_sha256'],consent=True,workspace_root=root,expected_directory=before['directory'],**kw)
 def snapshot(self):return {str(p.relative_to(self.base)):p.read_bytes() for p in self.base.rglob('*') if p.is_file()}
 def test_unconfigured_read_no_files_and_choice_only_explicit(self):
  before=self.snapshot();r=self.probe();self.assertEqual(r['mode'],'unconfigured');self.assertEqual(r['action'],'noop');self.assertEqual(self.snapshot(),before);self.assertEqual(self.probe(explicit=True)['choices'],['Основной наставник — рекомендуется.','По запросу.','Не использовать в этом проекте.'])
 def test_all_modes_persist_and_change_preserves_uuid(self):
  ids=[]
  for mode in ['primary','on-demand','off','primary']:
   r=self.set_mode(mode);ids.append(r['project_id']);self.assertEqual(self.probe()['mode'],mode);self.assertFalse(r['integration_ready'])
  self.assertEqual(len(set(ids)),1);self.assertEqual(r['revision'],4)
 def test_missing_consent_refuses_without_file(self):
  with self.assertRaises(PermissionError):pm.set_mode(self.root,'off',expected_revision=0,expected_sha256=None,consent=False,workspace_root=self.root)
  self.assertEqual(list(self.root.iterdir()),[])
 def test_stale_revision_and_hash_refuse(self):
  before=self.probe();self.set_mode('off');raw=self.snapshot()
  with self.assertRaises(pm.Conflict):pm.set_mode(self.root,'primary',expected_revision=0,expected_sha256=before['settings_sha256'],consent=True,workspace_root=self.root,expected_directory=before['directory'])
  self.assertEqual(self.snapshot(),raw)
 def test_hash_catches_other_top_level_edit_without_revision_change(self):
  self.set_mode();old=self.probe();p=self.root/'.dosuti-mentor.json';d=json.loads(p.read_text());d['user']='new';p.write_text(json.dumps(d));before=p.read_bytes()
  with self.assertRaises(pm.Conflict):pm.set_mode(self.root,'off',expected_revision=old['revision'],expected_sha256=old['settings_sha256'],consent=True,workspace_root=self.root,expected_directory=old['directory'])
  self.assertEqual(p.read_bytes(),before)
 def test_nested_cwd_inherits_bounded_host_root(self):
  self.set_mode();nested=self.root/'a/b';nested.mkdir(parents=True);r=pm.probe(nested,workspace_root=self.root);self.assertEqual(r['root'],str(self.root));self.assertEqual(r['project_id'],self.probe()['project_id'])
 def test_non_git_without_host_boundary_requires_confirmed_root_for_write(self):
  self.assertEqual(pm.probe(self.root)['root_status'],'confirmation_required')
  with self.assertRaises(pm.Conflict):pm.set_mode(self.root,'off',expected_revision=0,expected_sha256=None,consent=True)
 def test_automatic_git_root_and_nested_repository_independent(self):
  subprocess.run(['git','init','-q',str(self.root)],check=True);nested=self.root/'src';nested.mkdir();self.set_mode()
  self.assertEqual(pm.probe(nested)['project_id'],self.probe()['project_id']);subprocess.run(['git','init','-q',str(nested)],check=True);self.assertEqual(pm.probe(nested)['mode'],'unconfigured')
 def test_rename_and_same_volume_move_keep_identity(self):
  old=self.set_mode()['project_id'];dest=self.base/'renamed';self.root.rename(dest);self.assertEqual(self.probe(dest)['project_id'],old);moved=self.base/'elsewhere/moved';moved.parent.mkdir();dest.rename(moved);self.assertEqual(self.probe(moved)['project_id'],old)
 def test_copy_fails_closed_until_explicit_independent_adoption(self):
  old=self.set_mode()['project_id'];copied=self.base/'copy';shutil.copytree(self.root,copied);p=copied/'.dosuti-mentor.json';before=p.read_bytes();r=self.probe(copied);self.assertEqual(r['identity_status'],'conflict');self.assertIsNone(r['effective_mode']);self.assertEqual(p.read_bytes(),before)
  with self.assertRaises(pm.Conflict):self.set_mode('off',root=copied)
  adopted=self.set_mode('off',root=copied,independent=True);self.assertNotEqual(adopted['project_id'],old);self.assertEqual(self.probe()['project_id'],old)
 def test_worktrees_do_not_inherit_same_uuid(self):
  subprocess.run(['git','init','-q',str(self.root)],check=True);subprocess.run(['git','-C',str(self.root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','--allow-empty','-qm','fixture'],check=True)
  old=self.set_mode()['project_id'];subprocess.run(['git','-C',str(self.root),'add','.dosuti-mentor.json'],check=True);subprocess.run(['git','-C',str(self.root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture marker explicitly tracked'],check=True)
  tree=self.base/'worktree';subprocess.run(['git','-C',str(self.root),'worktree','add','--detach',str(tree)],check=True,capture_output=True)
  self.assertEqual(pm.probe(tree)['identity_status'],'conflict');r=self.set_mode('on-demand',root=tree,independent=True);self.assertNotEqual(r['project_id'],old)
 def test_legacy_location_and_fields_not_migrated(self):
  p=self.root/'.lecture-tutor.json';d={'lecture_tutor_connections':{'schema':'course_connections_v1','revision':7,'project_enabled':False,'chats':{'old':None}},'runtime':'old-runtime','custom':{'x':1}};p.write_text(json.dumps(d));self.assertEqual(self.probe()['mode'],'unconfigured');self.set_mode('off');out=json.loads(p.read_text());self.assertEqual({k:v for k,v in out.items() if k!=pm.KEY},d);self.assertFalse((self.root/'.dosuti-mentor.json').exists())
 def test_existing_connection_writer_preserves_policy(self):
  import connection
  self.set_mode('off');policy=json.loads((self.root/'.dosuti-mentor.json').read_text())[pm.KEY]
  connection.dispatch(NS(project=self.root,action='disconnect',scope='project',expected_revision=0))
  d=json.loads((self.root/'.dosuti-mentor.json').read_text());self.assertEqual(d[pm.KEY],policy);self.set_mode('primary');self.assertEqual(json.loads((self.root/'.dosuti-mentor.json').read_text())[connection.KEY]['revision'],1)
 def test_off_does_not_read_course_or_profile(self):
  self.set_mode('off');(self.root/'course.json').write_text('BROKEN');(self.root/'progress.sqlite3').write_bytes(b'foreign progress');before=self.snapshot()
  for _ in range(3):self.assertEqual(self.probe()['mode'],'off')
  self.assertEqual(self.snapshot(),before)
 def test_malformed_policy_and_unknown_schema_preserve_bytes(self):
  for value in [[],None,42,{'dosuti_mentor_project':[]},{pm.KEY:{'schema':'future'}}]:
   p=self.root/'.dosuti-mentor.json';p.write_text(json.dumps(value));before=p.read_bytes()
   with self.subTest(value=value),self.assertRaises(ValueError):self.probe()
   self.assertEqual(p.read_bytes(),before)
 def test_symlink_settings_and_parent_refused(self):
  foreign=self.base/'foreign';foreign.write_text('{}');(self.root/'.dosuti-mentor.json').symlink_to(foreign)
  with self.assertRaises((ValueError,OSError)):self.probe()
  self.assertEqual(foreign.read_text(),'{}');alias=self.base/'alias';alias.symlink_to(self.root,target_is_directory=True)
  with self.assertRaises((ValueError,OSError)):pm.probe(alias,workspace_root=alias)
 def test_hardlinked_settings_refused(self):
  p=self.root/'.dosuti-mentor.json';p.write_text('{}');os.link(p,self.base/'foreign')
  with self.assertRaises(ValueError):self.probe()
 def test_conflicting_legacy_files_refused(self):
  (self.root/'.dosuti-mentor.json').write_text('{}');(self.root/'.lecture-tutor.json').write_text('{}')
  with self.assertRaises(ValueError):self.probe()
 def test_write_failure_leaves_old_bytes_and_unknown_stage(self):
  self.set_mode('off');p=self.root/'.dosuti-mentor.json';before=p.read_bytes()
  with patch.object(pm,'write_all',side_effect=OSError('write failed')):
   with self.assertRaises(OSError):self.set_mode('primary')
  self.assertEqual(p.read_bytes(),before)
 def test_prepublication_parent_swap_never_redirects(self):
  self.set_mode('off');p=self.root/'.dosuti-mentor.json';before=p.read_bytes();held=self.base/'held';foreign=self.base/'foreign';foreign.mkdir();(foreign/'.dosuti-mentor.json').write_text('{"foreign":true}')
  def hook(point):
   if point=='before_publish':self.root.rename(held);foreign.rename(self.root)
  with self.assertRaises(pm.Conflict):self.set_mode('primary',fault=hook)
  self.assertEqual((self.root/'.dosuti-mentor.json').read_text(),'{"foreign":true}');self.assertEqual((held/'.dosuti-mentor.json').read_bytes(),before)
 def test_postcommit_interrupt_exposes_verifiable_result(self):
  def hook(point):
   if point=='after_publish':raise KeyboardInterrupt('after')
  with self.assertRaises(pm.CommitInterrupted) as c:self.set_mode('off',fault=hook)
  self.assertIsInstance(c.exception.cause,KeyboardInterrupt);self.assertEqual(c.exception.outcome,'unverified');self.assertEqual(self.probe()['mode'],'off');self.assertEqual(c.exception.receipt['sha256'],self.probe()['settings_sha256'])
 def test_cli_round_trip_no_environment_version_or_auth(self):
  p=subprocess.run([sys.executable,'-B',pm.__file__,'--cwd',str(self.root),'--workspace-root',str(self.root),'--explicit'],capture_output=True,text=True,timeout=10);self.assertEqual(p.returncode,0,p.stderr);self.assertEqual(json.loads(p.stdout)['action'],'choose_mode')
 def test_independent_copy_binding_gate_requires_explicit_confirmation(self):
  self.set_mode();copy=self.base/'copy';shutil.copytree(self.root,copy);r=self.set_mode('off',root=copy,independent=True);self.assertEqual(r['binding_status'],'selection_required');r=self.set_mode('primary',root=copy);self.assertEqual(r['binding_status'],'selection_required');r=self.set_mode('on-demand',root=copy,confirm_bindings=True);self.assertEqual(r['binding_status'],'unchanged')
 def test_no_replace_creation_collision_preserves_foreign_file(self):
  p=self.root/'.dosuti-mentor.json'
  def hook(point):
   if point=='before_publish':p.write_text('{"foreign":true}')
  with self.assertRaises(pm.Conflict):self.set_mode('off',fault=hook)
  self.assertEqual(p.read_text(),'{"foreign":true}')
 def test_stage_collision_no_retry_or_deletion(self):
  self.set_mode('off');foreign=self.root/('.mentor-settings-'+'0'*32+'.tmp');foreign.write_bytes(b'foreign')
  with patch.object(pm.uuid,'uuid4',return_value=NS(hex='0'*32)):
   with self.assertRaises(FileExistsError):self.set_mode('primary')
  self.assertEqual(foreign.read_bytes(),b'foreign');self.assertEqual(self.probe()['mode'],'off')
 def test_policy_unknown_fields_and_bool_revision_refuse(self):
  self.set_mode();p=self.root/'.dosuti-mentor.json';base=json.loads(p.read_text())
  for field,value in [('revision',True),('schema','future'),('mode','unknown'),('project_id','not-a-uuid'),('extra',1)]:
   d=json.loads(json.dumps(base));d[pm.KEY][field]=value;p.write_text(json.dumps(d));before=p.read_bytes()
   with self.subTest(field=field),self.assertRaises(ValueError):self.probe()
   self.assertEqual(p.read_bytes(),before)
 def test_lock_symlink_refused(self):
  foreign=self.base/'foreign';foreign.write_bytes(b'foreign');(self.root/'.dosuti-mentor.lock').symlink_to(foreign)
  with self.assertRaises(OSError):self.set_mode('off')
  self.assertEqual(foreign.read_bytes(),b'foreign');self.assertFalse((self.root/'.dosuti-mentor.json').exists())
 def test_probe_imports_no_learning_or_bootstrap_modules(self):
  code='import project_mentor as p,sys,json; p.probe(sys.argv[1],workspace_root=sys.argv[1]); print(json.dumps(sorted(set(sys.modules)&{"course","bootstrap","learning_start","learner_preferences","adaptive_learning","unit_learning"})))'
  env=dict(os.environ,PYTHONPATH=str(Path(pm.__file__).parent));p=subprocess.run([sys.executable,'-B','-c',code,str(self.root)],env=env,capture_output=True,text=True,timeout=10);self.assertEqual(p.returncode,0,p.stderr);self.assertEqual(json.loads(p.stdout),[])
 def test_flush_error_keeps_old_settings(self):
  self.set_mode('off');before=(self.root/'.dosuti-mentor.json').read_bytes()
  with patch.object(pm.os,'fsync',side_effect=OSError('flush failed')):
   with self.assertRaises(OSError):self.set_mode('primary')
  self.assertEqual((self.root/'.dosuti-mentor.json').read_bytes(),before)
 def test_two_processes_same_revision_exact_one_winner(self):
  import selectors,time
  before=self.set_mode('off');worker='''import project_mentor as p,sys,json
from pathlib import Path
print('READY',flush=True)
if sys.stdin.readline().strip()!='GO':raise RuntimeError('barrier')
try:
 r=p.set_mode(Path(sys.argv[1]),sys.argv[2],workspace_root=Path(sys.argv[1]),expected_revision=int(sys.argv[3]),expected_sha256=sys.argv[4],consent=True,expected_directory=json.loads(sys.argv[5]));print(json.dumps({'id':r['project_id'],'mode':r['mode']}))
except p.Conflict as e:print(json.dumps({'error':'Conflict','reason':str(e)}));sys.exit(3)
'''
  children=[];sel=selectors.DefaultSelector();env=dict(os.environ,PYTHONPATH=str(Path(pm.__file__).parent),PYTHONDONTWRITEBYTECODE='1')
  try:
   for mode in ['primary','on-demand']:
    p=subprocess.Popen([sys.executable,'-B','-c',worker,str(self.root),mode,str(before['revision']),before['settings_sha256'],json.dumps(before['directory'])],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True);children.append(p);sel.register(p.stdout,selectors.EVENT_READ)
   arrived=0;deadline=time.monotonic()+10
   while arrived<2:
    events=sel.select(max(0,deadline-time.monotonic()));self.assertTrue(events,'bounded barrier timeout')
    for key,_ in events:self.assertEqual(key.fileobj.readline().strip(),'READY');sel.unregister(key.fileobj);arrived+=1
   self.assertEqual(arrived,2)
   for p in children:p.stdin.write('GO\n');p.stdin.flush()
   outputs=[]
   for p in children:
    out,err=p.communicate(timeout=10);self.assertEqual(err,'');outputs.append((p.returncode,json.loads(out)))
   self.assertEqual(sorted(x[0] for x in outputs),[0,3]);self.assertEqual([x[1]['error'] for x in outputs if x[0]==3],['Conflict']);after=self.probe();self.assertEqual(after['revision'],2);self.assertEqual(after['project_id'],before['project_id'])
  finally:
   sel.close()
   for p in children:
    if p.poll() is None:p.terminate()
    try:p.wait(timeout=3)
    except subprocess.TimeoutExpired:p.kill();p.wait(timeout=3)
    for stream in [p.stdin,p.stdout,p.stderr]:
     if stream is not None:stream.close()
 def test_cooperative_legacy_and_policy_writers_share_actual_lock(self):
  import connection
  self.set_mode('off');p=self.root/'.dosuti-mentor.lock';first=p.stat().st_ino
  connection.dispatch(NS(project=self.root,action='disconnect',scope='chat',chat='fixture-chat',expected_revision=0));self.assertEqual(p.stat().st_ino,first);self.set_mode('primary');data=json.loads((self.root/'.dosuti-mentor.json').read_text());self.assertIsNone(data[connection.KEY]['chats']['fixture-chat']);self.assertEqual(p.stat().st_ino,first)
 def test_read_respects_workspace_boundary_and_git_depth_limit(self):
  outside=self.base/'other';outside.mkdir()
  with self.assertRaises(pm.Conflict):pm.probe(outside,workspace_root=self.root)
 def test_duplicate_json_keys_not_silently_accepted(self):
  p=self.root/'.dosuti-mentor.json';p.write_text('{"custom":1,"custom":2}')
  with self.assertRaises(ValueError):self.probe()
  self.assertEqual(p.read_text(),'{"custom":1,"custom":2}')

 def test_unconfigured_root_swap_between_choice_and_write_refused(self):
  before=self.probe();held=self.base/'held';self.root.rename(held);self.root.mkdir()
  with self.assertRaises(pm.Conflict):pm.set_mode(self.root,'off',workspace_root=self.root,expected_revision=0,expected_sha256=None,expected_directory=before['directory'],consent=True)
  self.assertEqual(list(self.root.iterdir()),[]);self.assertEqual(list(held.iterdir()),[])

 def test_verification_primary_and_unlock_secondary_retained(self):
  import fcntl
  original=fcntl.flock
  def flock(fd,op):
   original(fd,op)
   if op==fcntl.LOCK_UN:raise OSError('secondary unlock diagnostic')
  def hook(point):
   if point=='verification':raise ValueError('primary verification error')
  with patch.object(fcntl,'flock',side_effect=flock):
   with self.assertRaises(pm.CommitInterrupted) as c:self.set_mode('off',fault=hook)
  self.assertEqual(str(c.exception.cause),'primary verification error');self.assertEqual([str(e) for e in c.exception.cleanup_errors],['secondary unlock diagnostic']);self.assertEqual(c.exception.outcome,'unverified');self.assertEqual(self.probe()['mode'],'off')
 def test_confirmed_receipt_survives_unlock_error(self):
  import fcntl
  original=fcntl.flock
  def flock(fd,op):
   original(fd,op)
   if op==fcntl.LOCK_UN:raise OSError('unlock diagnostic')
  with patch.object(fcntl,'flock',side_effect=flock):
   with self.assertRaises(pm.CommitInterrupted) as c:self.set_mode('off')
  self.assertEqual(c.exception.outcome,'confirmed');self.assertEqual(c.exception.receipt['sha256'],self.probe()['settings_sha256'])
 def test_real_shared_profile_courses_and_progress_unchanged_across_modes(self):
  from test_shared_learner import SharedLearner
  fixture=SharedLearner();fixture.setUp()
  try:
   fixture.complete();before={str(p.relative_to(fixture.home)):p.read_bytes() for p in fixture.home.rglob('*') if p.is_file()}
   for mode in ['primary','on-demand','off']:self.set_mode(mode)
   self.assertEqual(before,{str(p.relative_to(fixture.home)):p.read_bytes() for p in fixture.home.rglob('*') if p.is_file()})
  finally:fixture.doCleanups()

 def test_nonfinite_foreign_number_is_not_rewritten_as_invalid_json(self):
  p=self.root/'.dosuti-mentor.json';p.write_text('{"foreign_number":1e999}');before=p.read_bytes()
  with self.assertRaises(ValueError):self.set_mode('off')
  self.assertEqual(p.read_bytes(),before)
