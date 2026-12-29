import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np
import speech_adapter as s


def seg(a, b, text='Java SQL', lp=-.2):
    return NS(start=a, end=b, text=text, avg_logprob=lp,
              no_speech_prob=.01, compression_ratio=1.1)


class Speech(unittest.TestCase):
    def decode(self, rows, spans, origin=299, confidence=.9):
        self.model = Mock()
        self.model.detect_language.return_value = ('en', confidence, [])
        self.model.transcribe.side_effect = [(iter(group), None) for group in rows]
        pcm = np.arange(6*s.RATE, dtype=np.float32)
        with patch.object(s, 'detect', return_value=spans):
            return s.recognize(self.model, pcm, origin, 6, 'ru', 'SQL')

    def test_pause_no_compression(self):
        rows, info = self.decode([[seg(0, 1)], [seg(.25, 1)]],
                                 [dict(start=0,end=18000),dict(start=64000,end=90000)])
        self.assertEqual([r['start'] for r in rows], [299,303])
        self.assertEqual(self.model.transcribe.call_args.args[0][0], 60000)
        self.assertEqual(info['review_intervals'][0]['reason'], 'vad_excluded_unverified')
        self.assertFalse(info['meaning_verified'])
        self.assertIn('possible_repetition', rows[1]['asr_warnings'])
        self.assertEqual(len(rows), 2)

    def test_short_pause_across_30(self):
        self.assertEqual(s.plan(600000,[dict(start=0,end=478000),
                                        dict(start=483000,end=600000)]), [(0,600000)])

    def test_invalid_vad(self):
        for a,b in [(-1,5),(5,5),(0,11),(3.5,4),(1,3)]:
            with self.subTest(a=a,b=b), self.assertRaises(ValueError):
                s.plan(10,[dict(start=0,end=2),dict(start=a,end=b)])

    def test_overlap_clock(self):
        for origin,offset in [(297,2),(299,0)]:
            rows,_ = self.decode([[seg(offset,offset+1)]],[dict(start=0,end=96000)],origin)
            self.assertEqual((rows[0]['start'],rows[0]['end']), (299,300))

    def test_switch_and_fallback(self):
        for p,lang in [(.9,'en'),(.4,'ru')]:
            rows,_ = self.decode([[seg(0,2)]],[dict(start=0,end=96000)],confidence=p)
            opts = self.model.transcribe.call_args.kwargs
            self.assertEqual(opts['language'],lang)
            self.assertEqual(opts['initial_prompt'],'SQL')
            self.assertFalse(opts['vad_filter'])
            self.assertGreater(len(opts['temperature']),1)
            self.assertEqual(rows[0]['detected_language'],'en')

    def test_uncertainty_and_raw(self):
        rows,info = self.decode([[seg(-1,1,'один два три один два три',-2),
                                  seg(3,4),seg(7,8,'outside')]], [dict(start=0,end=96000)])
        self.assertEqual(rows[0]['asr_start'],298)
        self.assertEqual(rows[0]['start'],299)
        self.assertIn('check_possible_hallucination',rows[0]['asr_warnings'])
        self.assertIn('possible_repetition',rows[0]['asr_warnings'])
        self.assertIn('possible_speech_gap',rows[1]['asr_warnings'])
        self.assertEqual(info['excluded_hypotheses'][0]['text'],'outside')

    def test_silence_and_omissions(self):
        rows,info = self.decode([],[])
        self.model.transcribe.assert_not_called()
        self.assertEqual(info['review_intervals'][0]['reason'],'no_speech_unverified')
        rows,info = self.decode([[]],[dict(start=0,end=96000)])
        self.assertEqual(info['review_intervals'][0]['reason'],'speech_without_transcript')

    def test_cache(self):
        baseline = s.settings('a','ru','')
        for args in [('b','ru',''),('a','en',''),('a','ru','Java')]:
            self.assertNotEqual(baseline,s.settings(*args))
        with patch.dict(s.DECODE,beam_size=4):
            self.assertNotEqual(baseline,s.settings('a','ru',''))
