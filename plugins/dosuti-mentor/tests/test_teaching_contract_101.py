"""Instruction/package contracts, not a claim about live-model teaching quality."""
import json
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]


class TeachingContract101(unittest.TestCase):
    def test_entrypoints_use_saved_state_and_shared_course_contract(self):
        for name in ('start-learning','teach-unit'):
            text=(ROOT/'skills'/name/'SKILL.md').read_text()
            self.assertIn('systematic-course.md',text)
        text=(ROOT/'references/systematic-course.md').read_text()
        for clause in ('continuation','saved_units','lesson_id','revision','truncated','corrupt/unavailable'):
            self.assertIn(clause,text)

    def test_direct_question_does_not_require_course_or_onboarding(self):
        text=(ROOT/'references/systematic-course.md').read_text()
        self.assertIn('Прямой вопрос вроде «Объясни Java Map» — ответ по существу, без обязательного курса',text)
        self.assertIn('анкеты, диагностики или записи',text)
        self.assertIn('Систематический запрос',text)

    def test_dialogue_is_gradual_allows_pause_and_does_not_claim_mastery(self):
        text=(ROOT/'references/systematic-course.md').read_text()
        for clause in ('Не выводи все семь частей одним сообщением','Один основной вопрос или одна задача',
            'Подробность явного запроса','Пауза доступна в любой момент','не означают освоение',
            'Пропуск не является','Не используй медицинские ярлыки'):
            self.assertIn(clause,text)

    def test_manifest_versions_match_local_candidate(self):
        manifests=[json.loads((ROOT/name).read_text()) for name in ('plugin.json','.codex-plugin/plugin.json')]
        self.assertEqual([m['version'] for m in manifests],['1.0.2','1.0.2'])
