"""One SQLite publication/acknowledgement contract, real owned Mac fixtures."""
import contextlib,errno,io,json,os,stat,sys,unittest
from pathlib import Path
from unittest.mock import patch
import test_legacy_image as image_fixtures
import test_learning_block_lecture as lecture_fixtures
import legacy_image as image
from learning_block_store import CommitInterrupted,interruption_details

class PublicationContract(unittest.TestCase):
    def setUp(self):
        self.f=image_fixtures.ImageContract();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.write('seed','original')
    def target_fault(self,target):
        original_sync,original_fsync,original_replace=image.full_sync,image.os.fsync,image.ImageTransaction.replace
        reached=[];renames=[]
        def is_target(fd):
            info=os.fstat(fd)
            return stat.S_ISREG(info.st_mode) and self.f.path.exists() and image.identity(info)==image.identity(self.f.path.stat())
        def sync(fd):
            if target=='file' and is_target(fd):reached.append('file');raise OSError(errno.EIO,'target full sync')
            return original_sync(fd)
        def fsync(fd):
            if target=='file_osfsync' and is_target(fd):reached.append('file_osfsync');raise OSError(errno.EIO,'target os fsync')
            if target=='directory' and stat.S_ISDIR(os.fstat(fd).st_mode):reached.append('directory');raise OSError(errno.EIO,'target directory sync')
            return original_fsync(fd)
        def replace(tx,name):renames.append(True);return original_replace(tx,name)
        return sync,fsync,replace,reached,renames
    def test_postpublication_faults_retry_and_recovery_never_replay_sql(self):
        for target in ('file','file_osfsync','directory'):
            with self.subTest(target=target):
                intent='commit-'+target;sync,fsync,replace,reached,renames=self.target_fault(target)
                with patch.object(image,'full_sync',sync),patch.object(image.os,'fsync',fsync),patch.object(image.ImageTransaction,'replace',replace):
                    with self.assertRaises(CommitInterrupted) as first:self.f.write(intent,target)
                self.assertEqual(first.exception.outcome,'unknown')
                self.assertEqual(first.exception.observation,'observed')
                self.assertEqual(first.exception.durability,'unconfirmed')
                receipt=first.exception.receipt;raw=self.f.path.read_bytes()
                for attempt in range(2):
                    with patch.object(image,'full_sync',sync),patch.object(image.os,'fsync',fsync),patch.object(image.ImageTransaction,'replace',side_effect=AssertionError('no reapply')):
                        with self.assertRaises(CommitInterrupted) as retry:self.f.write(intent,target)
                        with self.assertRaises(CommitInterrupted) as recovery:image.recover(self.f.root,'default',intent,{'value':target})
                    for failure in (retry.exception,recovery.exception):
                        self.assertEqual(failure.outcome,'unknown');self.assertEqual(failure.receipt,receipt)
                        self.assertEqual(failure.observation,'observed');self.assertEqual(failure.durability,'unconfirmed')
                    self.assertEqual(self.f.path.read_bytes(),raw)
                self.assertGreaterEqual(len(reached),5);self.assertEqual(renames,[True])
                self.assertEqual(image.recover(self.f.root,'default',intent,{'value':target}),receipt)
                self.assertEqual(self.f.write(intent,target),receipt)
                self.assertEqual(self.f.rows().count(target),1)
    def test_generic_exact_retry_confirms_sync_under_stale_revision(self):
        receipt=self.f.write('stable','answer',expected=1)
        self.f.write('later','later')
        sync,fsync,replace,reached,renames=self.target_fault('directory')
        with patch.object(image.os,'fsync',fsync):
            with self.assertRaises(CommitInterrupted):self.f.write('stable','answer',expected=1)
        self.assertTrue(reached);self.assertEqual(renames,[])
        self.assertEqual(self.f.write('stable','answer',expected=1),receipt)
        self.assertEqual(self.f.rows(),['original','answer','later'])
    def test_pending_memory_commit_is_not_a_publication_receipt(self):
        before=self.f.path.read_bytes()
        with patch.object(image.ImageTransaction,'before_publish',side_effect=KeyboardInterrupt('before rename')):
            with self.assertRaises(CommitInterrupted) as failure:self.f.write('pending','not published')
        self.assertEqual(failure.exception.observation,'not_observed')
        self.assertEqual(failure.exception.durability,'unconfirmed')
        self.assertNotEqual(failure.exception.outcome,'confirmed')
        self.assertEqual(self.f.path.read_bytes(),before)
    def test_success_ack_has_observed_and_confirmed_facts(self):
        with image.writer(self.f.root,'default','facts',{}) as tx:tx.connection.execute('INSERT INTO answers VALUES(?)',('facts',))
        self.assertEqual((tx.state.outcome,tx.state.observation,tx.state.durability),('confirmed','observed','confirmed'))
    def test_cli_error_transport_exposes_unconfirmed_durability(self):
        sync,fsync,replace,reached,renames=self.target_fault('directory')
        with patch.object(image.os,'fsync',fsync):
            with self.assertRaises(CommitInterrupted) as caught:self.f.write('message','answer')
        result=interruption_details(caught.exception)
        self.assertFalse(result['saved']);self.assertEqual(result['outcome'],'unknown')
        self.assertEqual(result['observation'],'observed');self.assertEqual(result['durability'],'unconfirmed')
        self.assertEqual(result['cause']['errno'],errno.EIO);self.assertTrue(result['receipt'])
    def test_legacy_mutation_routes_share_dependency_gate(self):
        from test_learning_block_lecture import course,learning_tools,block
        for route in ('progress','bind','initialization','resume','begin','flush','result'):
            with self.subTest(route=route):
                f=lecture_fixtures.LectureBlocks();f.setUp()
                try:
                    if route=='begin':
                        from learning_block_lecture import LegacyJournal
                        with patch.object(LegacyJournal,'commit',side_effect=KeyboardInterrupt('pending')):
                            with self.assertRaises(CommitInterrupted):f.begin()
                        action=f.begin
                    else:
                        begun=f.begin()
                        if route=='flush':action=lambda:f.submit(begun)
                        elif route=='result':
                            flushed=f.submit(begun)
                            action=lambda:f.submit(flushed,'result',dict(answer='Two',stage='solved_independently',details='Actual answer',hints=0,help=[]),'result')
                        elif route=='progress':action=lambda:course.progress(f.f.args(profile='default',topic='new',stage='explained',details='Actual explanation',homework_revision=None))
                        elif route=='bind':action=lambda:course.bind(f.f.args(profile='default',chat='new-chat'))
                        elif route=='resume':action=lambda:learning_tools.resume(f.f.args(profile='default',state_file=f.cursor_input,expected_revision=learning_tools.cursor(f.args)['revision']))
                        else:
                            def action():
                                with course.db(f.args):pass
                    real=image.full_sync;reached=[];rename=[]
                    def fail(fd):
                        marker=f.cursor.parent/image.INTENT
                        if marker.exists() and image.identity(marker.stat())==image.identity(os.fstat(fd)):
                            reached.append(True);raise OSError(errno.EIO,'shared dependency gate')
                        return real(fd)
                    before=(f.cursor.parent/image.NAME).read_bytes()
                    with patch.object(image,'full_sync',fail),patch.object(image.ImageTransaction,'replace',lambda *a:rename.append(True)),contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises((OSError,CommitInterrupted)):action()
                    self.assertTrue(reached);self.assertEqual(rename,[])
                    self.assertEqual((f.cursor.parent/image.NAME).read_bytes(),before)
                finally:f.doCleanups()
    def test_legacy_recovery_rechecks_durability_without_packets_or_sql_replay(self):
        from test_learning_block_lecture import block
        f=lecture_fixtures.LectureBlocks();f.setUp()
        try:
            receipt=f.submit(f.begin());raw=(f.cursor.parent/image.NAME).read_bytes();real=image.os.fsync;reached=[]
            def fail(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):reached.append(True);raise OSError(errno.EIO,'recovery durability')
                return real(fd)
            for attempt in range(2):
                with patch.object(image.os,'fsync',fail),patch.object(image.ImageTransaction,'replace',side_effect=AssertionError('no recovery SQL publication')):
                    with self.assertRaises(CommitInterrupted) as caught:block.recover(f.project,session='synthetic',block_id='video-block',workspace_root=f.project,lecture=True)
                self.assertEqual(caught.exception.outcome,'unknown')
                self.assertEqual(caught.exception.observation,'observed')
                self.assertEqual(caught.exception.durability,'unconfirmed')
                self.assertEqual(caught.exception.receipt,{k:receipt[k] for k in ('commit_id','payload_hash','block_id','revision_start','revision_end','scope_hash','outcome','revision')})
                self.assertEqual(interruption_details(caught.exception)['receipt'],caught.exception.receipt)
                self.assertFalse(interruption_details(caught.exception)['saved'])
                self.assertEqual((f.cursor.parent/image.NAME).read_bytes(),raw)
            self.assertEqual(len(reached),2)
            recovered=block.recover(f.project,session='synthetic',block_id='video-block',workspace_root=f.project,lecture=True)
            self.assertEqual(recovered['state']['commits'][receipt['commit_id']]['commit_id'],receipt['commit_id'])
            self.assertEqual((f.cursor.parent/image.NAME).read_bytes(),raw)
        finally:f.doCleanups()

    def test_outer_cleanup_keeps_unknown_commit_facts_and_primary(self):
        sync,fsync,replace,reached,renames=self.target_fault('directory')
        actual_close=image.os.close;owned=[];closed=[]
        def close(fd):
            actual_close(fd)
            if owned and fd==owned[0]:
                closed.append(fd);raise OSError(errno.EIO,'authority parent close failed')
        with patch.object(image.os,'fsync',fsync),patch.object(image.os,'close',close):
            with self.assertRaises(CommitInterrupted) as caught:
                with image.authority_lock(self.f.root,self.f.folder,'.owned.lock') as parent:
                    owned.append(parent);self.f.write('outer-failure','saved')
        failure=caught.exception
        self.assertEqual(failure.outcome,'unknown')
        self.assertEqual(failure.observation,'observed')
        self.assertEqual(failure.durability,'unconfirmed')
        self.assertEqual(failure.cause.errno,errno.EIO)
        self.assertEqual(str(failure.cause),'[Errno 5] target directory sync')
        self.assertEqual([str(e) for e in failure.cleanup_errors],['[Errno 5] authority parent close failed'])
        self.assertTrue(failure.receipt);self.assertEqual(closed,owned)
        self.assertEqual(image.recover(self.f.root,'default','outer-failure',{'value':'saved'}),failure.receipt)
    def test_exact_acknowledgement_rejects_replaced_lock_identity(self):
        before=self.f.path.read_bytes();actual=image.ImageTransaction.confirm_current;reached=[]
        def swap(tx):
            reached.append(True)
            marker=self.f.folder/'.legacy-progress.lock'
            marker.unlink();marker.write_bytes(b'foreign lock replacement')
            return actual(tx)
        with patch.object(image.ImageTransaction,'confirm_current',swap):
            with self.assertRaises(CommitInterrupted) as caught:self.f.write('seed','original')
        self.assertEqual(reached,[True]);self.assertEqual(caught.exception.outcome,'unknown')
        self.assertIn('lock',str(caught.exception.cause).lower())
        self.assertEqual(self.f.path.read_bytes(),before)
        self.assertEqual((self.f.folder/'.legacy-progress.lock').read_bytes(),b'foreign lock replacement')

    def test_ordinary_first_image_retries_all_intent_sync_boundaries(self):
        from test_learning_block_lecture import course,learning_tools
        for target in ('intent_file','intent_osfsync','intent_directory'):
            with self.subTest(target=target):
                f=lecture_fixtures.LectureBlocks();f.setUp()
                try:
                    args,folder,checkpoint,raw=f.checkpoint_only_profile()
                    from types import SimpleNamespace
                    module,sync,fsync,rename,trace,failures=f.evidence_sync_hooks(SimpleNamespace(cursor=folder/'cursor.json'),target)
                    with patch.object(image,'full_sync',sync),patch.object(image.os,'fsync',fsync),patch.object(image.ImageTransaction,'replace',rename):
                        with self.assertRaises((OSError,CommitInterrupted)):f.begin()
                        for attempt in range(2):
                            with self.assertRaises((OSError,CommitInterrupted)),contextlib.redirect_stdout(io.StringIO()):
                                course.progress(f.f.args(profile=args.profile,topic='ordinary',stage='explained',details='Wait for sync',homework_revision=None))
                    self.assertEqual(failures,[target]*3);self.assertNotIn('rename:attempt',trace)
                    self.assertFalse((folder/image.NAME).exists());self.assertEqual((folder/'cursor.json').read_bytes(),raw)
                    with contextlib.redirect_stdout(io.StringIO()):
                        course.progress(f.f.args(profile=args.profile,topic='ordinary',stage='explained',details='Wait for sync',homework_revision=None))
                    self.assertEqual(learning_tools.cursor(args),checkpoint)
                    receipt=f.begin();self.assertEqual(receipt['outcome'],'confirmed')
                finally:f.doCleanups()

    def test_interruption_after_duplicate_lookup_is_observed_not_not_submitted(self):
        receipt=self.f.write('duplicate','saved')
        with self.assertRaises(CommitInterrupted) as caught:
            with image.writer(self.f.root,'default','duplicate',{'value':'saved'}) as tx:
                self.assertTrue(tx.recovered);raise KeyboardInterrupt('after lookup')
        failure=caught.exception
        self.assertEqual((failure.outcome,failure.observation,failure.durability),('unknown','observed','unconfirmed'))
        self.assertEqual(failure.receipt,receipt);self.assertIsInstance(failure.cause,KeyboardInterrupt)
    def test_legacy_replay_verification_failure_retains_observed_receipt(self):
        from learning_block_lecture import LegacyJournal
        f=lecture_fixtures.LectureBlocks();f.setUp()
        try:
            receipt=f.begin();before=(f.cursor.parent/image.NAME).read_bytes()
            actual=LegacyJournal.verify_db;reached=[]
            def verify(store):
                actual(store);reached.append(True)
                if len(reached)==2:raise ValueError('duplicate boundary verification')
            with patch.object(LegacyJournal,'verify_db',verify):
                with self.assertRaises(CommitInterrupted) as caught:f.begin()
            self.assertEqual(len(reached),2)
            failure=caught.exception
            self.assertEqual((failure.outcome,failure.observation,failure.durability),('unknown','observed','unconfirmed'))
            self.assertEqual(failure.receipt['commit_id'],receipt['commit_id'])
            self.assertEqual((f.cursor.parent/image.NAME).read_bytes(),before)
        finally:f.doCleanups()

    def test_pre_activation_resume_is_independent_of_intent_sync(self):
        from test_learning_block_lecture import course,learning_tools
        for absent in (False,True):
            with self.subTest(sqlite_absent=absent):
                f=lecture_fixtures.LectureBlocks();f.setUp()
                try:
                    if absent:args,folder,checkpoint,raw=f.checkpoint_only_profile()
                    else:args=f.args;folder=f.cursor.parent
                    db=folder/image.NAME;before=db.read_bytes() if db.exists() else None
                    original=image.full_sync;reached=[]
                    def fail(fd):
                        marker=folder/image.INTENT
                        if marker.exists() and image.identity(marker.stat())==image.identity(os.fstat(fd)):
                            reached.append(True);raise OSError(errno.EIO,'intent remains unsynced')
                        return original(fd)
                    with patch.object(image,'full_sync',fail):
                        with self.assertRaises((OSError,CommitInterrupted)):f.begin()
                    marker=(folder/image.INTENT).read_bytes();calls=len(reached)
                    current=learning_tools.cursor(args);self.assertTrue(current['valid'])
                    value=json.loads(f.cursor_input.read_text());value['time']=10;value['recap']='Independent legacy resume'
                    f.cursor_input.write_text(json.dumps(value))
                    resume=f.f.args(profile=args.profile,state_file=f.cursor_input,expected_revision=current['revision'])
                    with patch.object(image,'full_sync',fail),patch.object(image.ImageTransaction,'replace',side_effect=AssertionError('no SQLite publish')):
                        saved=learning_tools.resume(resume)
                        checkpoint_bytes=(folder/'cursor.json').read_bytes()
                        with self.assertRaises(ValueError):learning_tools.resume(resume)
                    self.assertEqual(len(reached),calls)
                    self.assertEqual(saved['state']['recap'],'Independent legacy resume')
                    self.assertEqual(saved['revision'],current['revision']+1)
                    self.assertEqual((folder/'cursor.json').read_bytes(),checkpoint_bytes)
                    self.assertEqual((folder/image.INTENT).read_bytes(),marker)
                    self.assertEqual(db.read_bytes() if db.exists() else None,before)
                    f.begin()
                    self.assertEqual(learning_tools.cursor(args)['state']['recap'],'Independent legacy resume')
                finally:f.doCleanups()
