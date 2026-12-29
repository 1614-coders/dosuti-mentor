import unittest
from unittest.mock import patch

from screen_evidence import DamagedVideo, recover_frames
from parakeet_profile import require_profile, run_settings, transcript
from screen_ocr import observations, vision_lines
from preparation_thermal import ThermalPause, check, ffmpeg_threads


class TechnicalProfileTests(unittest.TestCase):
    def test_strict_subranges_and_explicit_gap(self):
        def extract(video, folder, start, duration, every, ffmpeg, *, first, **kwargs):
            if start <= 105 < start + duration:
                raise DamagedVideo('corrupt frame')
            return [dict(approx_seconds=start, decoded_offset=0, file=f'{first:05}.jpg')]

        with patch('screen_evidence.extract_frames', side_effect=extract):
            rows, gaps = recover_frames('video', 'frames', 100, 16, 1, 'ffmpeg')
        self.assertTrue(rows)
        self.assertEqual(len(gaps), 1)
        self.assertLessEqual(gaps[0]['start'], 105)
        self.assertGreater(gaps[0]['end'], 105)
        self.assertFalse(any(gaps[0]['start'] <= row['approx_seconds'] < gaps[0]['end'] for row in rows))
        self.assertEqual(len({row['file'] for row in rows}), len(rows))
        self.assertTrue(all(row['decoded_offset'] == row['approx_seconds']-100 for row in rows))

    def test_parakeet_absolute_unverified_and_preserved_repetition(self):
        result = dict(text=' repeat repeat', tokenTimings=[
            dict(token=' repeat', startTime=0.1, endTime=0.4),
            dict(token=' repeat', startTime=0.5, endTime=0.9),
        ])
        rows, assessment = transcript(result, 300, 1)
        self.assertEqual(rows[0]['text'], 'repeat repeat')
        self.assertAlmostEqual(rows[0]['start'], 300.1)
        self.assertAlmostEqual(rows[0]['end'], 300.9)
        self.assertIn('asr_unverified', rows[0]['asr_warnings'])
        self.assertFalse(assessment['meaning_verified'])

    def test_pause_and_throttle(self):
        with patch('preparation_thermal.state', return_value=0):
            self.assertEqual(ffmpeg_threads(), 2)
        with patch('preparation_thermal.state', return_value=1):
            self.assertEqual(ffmpeg_threads(), 1)
        for serious in (2, 3):
            with patch('preparation_thermal.state', return_value=serious), self.assertRaises(ThermalPause):
                check()

    def test_native_overshoot_is_clipped_and_storage_remains_strict(self):
        value = [dict(text='counter',confidence=.94,
                      box=dict(x=-.001,y=.97,width=.2,height=.031))]
        with self.assertRaises(ValueError):
            observations(value)
        corrected,count = vision_lines(value)
        self.assertEqual(count,1)
        self.assertEqual(corrected[0]['text'],'counter')
        self.assertEqual(corrected[0]['confidence'],.94)
        self.assertEqual(corrected[0]['box']['x'],0)
        self.assertEqual(corrected[0]['box']['y']+corrected[0]['box']['height'],1)
        with self.assertRaises(ValueError):
            vision_lines([dict(value[0],box=dict(value[0]['box'], x=-.02))])

    def test_profile_identity_refuses_mixed_active_packets(self):
        exp = dict(backend='parakeet_tdt_v3', revision='one')
        self.assertEqual(run_settings(dict(model='a'*64,asr=exp)), dict(model='a'*64,asr=exp))
        data = dict(processing_jobs={'a':dict(settings={'asr':exp})},
                    prepared_fragments=[dict(job_base='a')])
        require_profile(data,exp)
        for profile in (None,dict(exp,revision='two')):
            with self.assertRaisesRegex(ValueError,'another ASR profile'):
                require_profile(data,profile)
        data['prepared_fragments'].append(dict(folder='legacy'))
        with self.assertRaisesRegex(ValueError,'another ASR profile'):
            require_profile(data,exp)

    def test_thermal_pause_stops_owned_process(self):
        import sys
        from preparation_control import run
        from preparation_thermal import ACTIVE
        token = ACTIVE.set(True)
        try:
            with patch('preparation_thermal.state', side_effect=[0,2]) as read_state:
                with self.assertRaises(ThermalPause):
                    run([sys.executable,'-c','import time; time.sleep(20)'], timeout=3)
                self.assertEqual(read_state.call_count,2)
        finally:
            ACTIVE.reset(token)
