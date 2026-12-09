PROFILE = {
    'title': '无声段落课·字幕校练路线',
    'summary': '无声段落课的 5 位辅导员带兼职字幕员练习听障字幕。学员在交片空档挑练习，辅导员从校读票据核对节拍、说话人和非对白音效的掌握程度。',
    'direction': '无障碍字幕练习的进度感知推荐与纠错',
    'object': '字幕学员的短片校练证据与技能资格',
    'outcome': '逐条解释前置资格和用时的下一次字幕训练路线',
    'workflow': [
        '09:30 以促读练习标签申请一组在 20 分钟内完成的短片。',
        '09:35 从说话者轮次短片续练，同课重复校读只保留一份计分证据。',
        '10:10 辅导员核对当班切片、课程修订和实际抽检错项。',
        '10:20 第二份合格碰轨练习生效，开放同场景的阅读速度练习。',
        '15:10 辅导员撤销错绑切片的校读票据，课程入口马上恢复到前置练习。',
        '15:20 学员重查路线，按新面板的限时顺序完成下一个片段。',
    ],
}

POLICY = {
    'revision': 'QC-2', 'evidence_days': 30, 'items_per_skill': 2, 'minimum_score': 86,
    'skills': {'speaker': [], 'sound': [], 'pacing': ['speaker'], 'density': ['pacing', 'sound']},
    'difficulty': {'speaker': 1, 'sound': 1, 'pacing': 2, 'density': 3},
    'aliases': {'speaker': 'speaker', '说话人': 'speaker', '音效': 'sound', 'reading': 'pacing', '促读': 'pacing'},
}
OTHER_POLICY = {**POLICY, 'revision': 'QC-3', 'minimum_score': 90}

RECORDS = [
    {'id': 'CP-SPOT-1', 'kind': 'lesson', 'title': '说话者轮次标记', 'tags': ['speaker', '促读'],
     'skill': 'speaker', 'asset': '语速片·河岸', 'minutes': 7, 'revision': 3, 'published': True},
    {'id': 'CP-SPOT-2', 'kind': 'lesson', 'title': '遮挡场景说话者标记', 'tags': ['speaker', '促读'],
     'skill': 'speaker', 'asset': '语速片·菜市', 'minutes': 9, 'revision': 1, 'published': True},
    {'id': 'CP-SOUND-1', 'kind': 'lesson', 'title': '背景音效取舍练习', 'tags': ['sound', '促读'],
     'skill': 'sound', 'asset': '背景片·校园', 'minutes': 8, 'revision': 1, 'published': True},
    {'id': 'CP-PACE-1', 'kind': 'lesson', 'title': '朗读速度与断句', 'tags': ['pacing', '促读'],
     'skill': 'pacing', 'asset': '短访谈·午场', 'minutes': 12, 'revision': 2, 'published': True},
    {'id': 'CP-DENSE-1', 'kind': 'lesson', 'title': '多人同场合并字幕', 'tags': ['density', '促读'],
     'skill': 'density', 'asset': '对话片·发车', 'minutes': 15, 'revision': 1, 'published': True},
    {'id': 'E-082', 'kind': 'evidence', 'learner': 'demo-viewer', 'lesson': 'CP-SPOT-2',
     'asset': '语速片·菜市', 'lesson_revision': 1, 'skill': 'speaker', 'day': 47,
     'rubric_revision': 'QC-2', 'score': 91, 'source': 'CHECK-082', 'assessor': 'trainer-early',
     'status': 'approved'},
]

BASE_QUERY = {'text': '促读', 'day': 50, 'available_minutes': 20}
DEMOS = [(BASE_QUERY, 'CP-SPOT-1'),
         ({'text': '音效', 'day': 50, 'available_minutes': 9}, 'CP-SOUND-1'),
         ({'text': '促读', 'day': 50, 'available_minutes': 3}, None),
         ({'text': 'pacing', 'day': 50, 'available_minutes': 15}, None)]
COMMANDS = {
    'assess_clip': '复核练习修订、字幕检查单及抽检数，发布一张技能证据。',
    'void_evidence': '撤销错绑练习的校读票据，立即重算前置技能。',
}
PUBLISHER_COMMANDS = {'void_evidence'}
