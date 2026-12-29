import unittest
from copy import deepcopy
import goal_preparation as gp

class Wording(unittest.TestCase):
    def setUp(self):
        self.e=dict(audio=[dict(sha256='b'*64,coverage=[0,50])],speech_times=[(10,14)])
        self.v=dict(token='a'*64,core=[0,50],counts=dict(speech=1,audio=1),summary='Roles',
            claims=[dict(text='Roles',basis=['speech:0'],verification='asr_unverified')],
            uncertainties=['wording only'],blocking=['negation'],
            confirmations={'speech:0':dict(origin='user_reply',interval=[9,16],audio_sha256='b'*64,
                clip_sha256='c'*64,wording='не разграничиваются',meaning='unresolved',reason='Slide only states RBAC')})

    def verify(self,v):
        gp.validate_review(v,v['token'],v['core'],v['counts'],evidence=self.e)

    def test_wording_is_not_meaning(self):
        self.verify(self.v)
        with self.assertRaises(ValueError):self.verify(dict(self.v,blocking=[]))

    def test_stale_or_unrelated(self):
        for change in [dict(origin='model'),dict(interval=[0,5]),dict(interval=[9,51]),dict(audio_sha256='d'*64),dict(wording=''),dict(meaning='resolved')]:
            v=deepcopy(self.v)
            v['confirmations']['speech:0'].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.verify(v)

    def test_minor_uncertainty(self):
        self.v['confirmations']['speech:0'].update(meaning='non_material',reason='Only punctuation differs',issue='punctuation')
        self.verify(dict(self.v,blocking=[]))
        self.v['confirmations']['speech:0']['issue']='negation'
        with self.assertRaises(ValueError):self.verify(dict(self.v,blocking=[]))

    def test_separate_technical_claim(self):
        v=deepcopy(self.v)
        v['confirmations']['speech:0'].update(meaning='source_checked',claim=0)
        v['blocking']=[]
        with self.assertRaises(ValueError):self.verify(v)
        v['counts']['frames']=1
        v['claims'][0].update(verification='source_checked',basis=['speech:0','frames:0'])
        self.verify(v)
