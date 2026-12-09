from unittest import TestCase

from app.domain.contracts import BASE_QUERY, OTHER_POLICY, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


PUBLISHER = {'actor': 'coach', 'role': 'publisher', 'generation': 1, 'revision': 1}
LEARNER = dict(PUBLISHER, actor='demo-viewer', role='viewer')
ASSESSMENT = {'evidence': 'E-088', 'source': 'CHECK-088', 'learner': 'demo-viewer', 'lesson': 'CP-SPOT-1',
              'lesson_revision': 3, 'asset': '语速片·河岸', 'rubric_revision': 'QC-2', 'day': 50,
              'checks': 24, 'errors': 2}


class CaptionTests(TestCase):
    def assess(self, **changes):
        return apply('assess_clip', dict(ASSESSMENT, **changes), RECORDS, POLICY, PUBLISHER)['changes'][0]

    def test_speaker_practice_unlocks_pacing_after_distinct_assets(self):
        self.assertEqual(evaluate(BASE_QUERY, RECORDS, POLICY, LEARNER)['items'][0]['id'], 'CP-SPOT-1')
        result = evaluate(BASE_QUERY, [*RECORDS, self.assess()], POLICY, LEARNER)
        self.assertEqual([item['id'] for item in result['items']], ['CP-PACE-1', 'CP-SOUND-1'])
        self.assertEqual(result['minutes_remaining'], 0)

    def test_two_assessments_of_same_asset_count_once(self):
        repeated = dict(RECORDS[-1], id='E-093', source='CHECK-093')
        result = evaluate(BASE_QUERY, [*RECORDS, repeated], POLICY, LEARNER)
        self.assertEqual(result['progression']['speaker']['count'], 1)
        self.assertEqual(result['progression']['pacing']['blocked_by'], ['speaker'])

    def test_another_learner_cannot_use_the_assessment(self):
        result = evaluate(BASE_QUERY, [*RECORDS, self.assess()], POLICY, dict(LEARNER, actor='new-viewer'))
        self.assertEqual(result['progression']['speaker']['count'], 0)

    def test_lesson_revision_removes_only_old_asset_completion(self):
        records = [dict(row, revision=4) if row['id'] == 'CP-SPOT-1' else row for row in RECORDS]
        result = evaluate(BASE_QUERY, [*records, self.assess()], POLICY, LEARNER)
        self.assertEqual(result['progression']['speaker']['count'], 1)

    def test_rubric_switch_cannot_reuse_old_scores(self):
        result = evaluate(BASE_QUERY, [*RECORDS, self.assess()], OTHER_POLICY, LEARNER)
        self.assertEqual(result['progression']['speaker']['count'], 0)

    def test_vacated_evidence_recloses_access_immediately(self):
        rows = [*RECORDS, self.assess()]
        notice = {'evidence': 'E-088', 'source': 'CHECK-088', 'reason': '放映片名登记错误'}
        replacement = apply('void_evidence', notice, rows, POLICY, PUBLISHER)['changes'][0]
        result = evaluate(BASE_QUERY, [*RECORDS, replacement], POLICY, LEARNER)
        self.assertEqual(result['items'][0]['id'], 'CP-SPOT-1')

    def test_wrong_source_or_lesson_revision_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '已使用'):
            self.assess(source='CHECK-082')
        with self.assertRaisesRegex(ValueError, '已换片'):
            self.assess(lesson_revision=2)

    def test_failed_score_and_future_review_do_not_unlock_skill(self):
        for evidence in (self.assess(errors=5), self.assess(day=51)):
            result = evaluate(BASE_QUERY, [*RECORDS, evidence], POLICY, LEARNER)
            self.assertFalse(result['progression']['speaker']['qualified'])

    def test_cycle_fails_preflight_instead_of_recursing_indefinitely(self):
        loop = dict(POLICY, skills=dict(POLICY['skills'], speaker=['density']))
        with self.assertRaisesRegex(ValueError, '成环'):
            evaluate(BASE_QUERY, RECORDS, loop, LEARNER)

    def test_scope_reports_unknown_label_without_guessing(self):
        result = evaluate(dict(BASE_QUERY, text='不存在'), RECORDS, POLICY, LEARNER)
        self.assertEqual(result['items'], [])
        with self.assertRaisesRegex(ValueError, '可用分钟'):
            evaluate(dict(BASE_QUERY, available_minutes=True), RECORDS, POLICY, LEARNER)
