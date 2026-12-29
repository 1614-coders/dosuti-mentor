import unittest
from goal_preparation import review_pages, validate_blocks, validate_review


class SemanticValidation(unittest.TestCase):
    def test_utf8_pages_are_lossless_and_bounded(self):
        rows = [dict(id=str(n),text='доказательство '*50) for n in range(25)]
        pages = list(review_pages(rows,4096))
        self.assertEqual([r for page in pages for r in page],rows)
        from evidence_search import wire
        self.assertTrue(all(len(wire({'rows':page,'page':n,'more':True}))<=4096 for n,page in enumerate(pages)))

    def test_complete_ordered_blocks_and_unresolved_gate(self):
        receipts = {'a':dict(core=[0,5],blocking=[]),'b':dict(core=[5,10],blocking=[])}
        blocks = [dict(title='One',explanation='Evidence',question='Why?',ranges=['a','b'])]
        validate_blocks(receipts,blocks,10)
        for invalid in (['b','a'],['a'],['a','b','b']):
            with self.assertRaises(ValueError):
                validate_blocks(receipts,[dict(blocks[0],ranges=invalid)],10)
        with self.assertRaises(ValueError):
            validate_blocks(dict(receipts,b=dict(core=[5,10],blocking=['unresolved command'])),blocks,10)

    def test_review_requires_valid_citations_and_matching_modalities(self):
        receipt = dict(token='a'*64,core=[0,5],counts={'speech':1,'frames':1,'ocr':0,'sources':0},
                       summary='A', claims=[dict(text='B',basis=['speech:0'],verification='asr_unverified')],
                       uncertainties=['word unverified'],blocking=[])
        validate_review(receipt,receipt['token'],[0,5],receipt['counts'])
        with self.assertRaises(ValueError):
            validate_review(dict(receipt,claims=[dict(text='B',basis=['ocr:0'],verification='source_checked')]),
                            receipt['token'],[0,5],receipt['counts'])


class SemanticPublication(unittest.TestCase):
    def test_exact_replay_conflict_and_recovery(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from goal_preparation import encoded, journal, load, save, sha
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp).resolve()
            first={'text':'first'}
            second={'text':'second'}
            with journal(directory,create=True) as (guard,fd):
                save(guard,fd,'receipt.json',first)
                save(guard,fd,'receipt.json',first)
                with self.assertRaisesRegex(ValueError,'revision'):
                    save(guard,fd,'receipt.json',second)
                with patch('goal_preparation.os.replace',side_effect=OSError('paused before publication')):
                    with self.assertRaises(OSError):
                        save(guard,fd,'receipt.json',second,expected=sha(encoded(first)))
                self.assertEqual(load(fd,'receipt.json'),first)
                self.assertFalse(list((directory/'.lecture-understanding').glob('*.tmp')))
            with journal(directory) as (guard,fd):
                save(guard,fd,'receipt.json',second,expected=sha(encoded(first)))
                self.assertEqual(load(fd,'receipt.json'),second)

    def test_companion_fingerprints_use_registered_snapshots(self):
        import tempfile
        from pathlib import Path
        from goal_preparation import Reads, sha, shared_sources
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp).resolve()
            raw=directory/'raw.txt'
            extracted=directory/'extracted.txt'
            raw.write_bytes(b'raw')
            extracted.write_bytes(b'extracted')
            data={'resources':{'items':[{'id':'one','origin':{'raw_file':str(raw),'sha256':sha(b'raw')},
                    'extracted_file':str(extracted),'text_sha256':sha(b'extracted')}]}}
            with Reads() as reads:
                self.assertEqual([x['kind'] for x in shared_sources(data,reads,directory,True)],
                                 ['resource','resource_text'])
            extracted.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'SHA256'), Reads() as reads:
                shared_sources(data,reads,directory,True)


class EarlyRangePublication(unittest.TestCase):
    def test_candidate_delivery_precedes_next_worker_and_final_revalidates(self):
        from contextlib import redirect_stdout, redirect_stderr
        import io
        from types import SimpleNamespace
        from unittest.mock import patch
        import lecture_ranges
        import test_lecture_ranges
        fixture=test_lecture_ranges.Fixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.duration=301.
        ordering=[]
        def worker(command,**kwargs):
            ordering.append('worker')
            fixture.simulate(command,**kwargs)
        def evidence(directory,data,fragment,core,reads,**kwargs):
            self.assertTrue(fragment['packet_sha256'])
            return dict(core=core,token=str(core[0])),[]
        def visual(*args):
            return {},[],[]
        fixture.args.goal_progress=lambda descriptor:ordering.append(descriptor['core'])
        # Real coordinator, registered publications, byte checks and Evidence.
        # Simulated recognizer and OCR isolate the scheduling boundary.
        real_prepare=lecture_ranges.course.prepare
        engine=SimpleNamespace(identity={},close=lambda:None)
        with patch.object(lecture_ranges.parakeet_profile,'enabled',return_value=True),              patch.object(lecture_ranges.parakeet_profile,'validate'),              patch.object(lecture_ranges.parakeet_profile,'session') as session,              patch.object(lecture_ranges.parakeet_profile,'fingerprint',return_value=fixture.model),              patch.object(lecture_ranges.parakeet_profile,'require_profile'),              patch('lecture_ranges.path_inputs',return_value=(fixture.lesson,fixture.cache)),              patch('lecture_ranges.probe_media',return_value={'video':{'end':301.}}),              patch('goal_preparation.range_evidence',side_effect=evidence),              patch('lecture_ocr.collect',side_effect=visual),              patch('lecture_ranges.verify',return_value=[]),              patch.object(lecture_ranges.course,'prepare') as prepare,              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            from contextlib import nullcontext
            session.side_effect=lambda *a:nullcontext(engine)
            def complete(args):
                # Using the fixture's accepted writer leaves real packet publication.
                values=vars(args)|dict(experimental_asr=None)
                with patch.object(lecture_ranges.course,'preparation_run',side_effect=worker),                      patch('model_readiness.checked_model',return_value={'fingerprint':fixture.model}):
                    course_prepare(SimpleNamespace(**values))
            course_prepare=real_prepare
            prepare.side_effect=complete
            # A fixture using stock ASR identity must use that exact job-key policy.
            engine.identity=lecture_ranges.speech_adapter.policy()
            result=lecture_ranges.run(fixture.args,cache=fixture.cache)
        self.assertEqual(ordering,['worker',[0,150.5],'worker',[150.5,301.]])
        self.assertTrue(result['technical_complete'])
        self.assertEqual([x['core'] for x in result['semantic_ranges']],[[0,150.5],[150.5,301.]])

    def test_adjacent_ocr_delivery_only_invalidates_the_final_absence_fence(self):
        import tempfile
        from pathlib import Path
        from goal_preparation import Fence, Reads
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp).resolve()
            for watch in (False,True):
                target=directory/f'missing-{watch}.json'
                with Fence() as fence, fence.collecting():
                    with Reads(watch_absence=watch) as reads:
                        with self.assertRaises(FileNotFoundError):
                            reads.read(target)
                        reads.absent.append(target)
                        (directory/f'next-ocr-{watch}.json').write_text('{}')
                    if watch:
                        with self.assertRaisesRegex(ValueError,'snapshot'):
                            fence.check()
                    else:
                        fence.check()
