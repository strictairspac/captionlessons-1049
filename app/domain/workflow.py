from .engine import active_lessons, evaluate
from .mastery import bounded, check_score, key, ordered_skills


def assess(payload, records, policy, context):
    evidence_id = key(payload.get('evidence'), '校读票据')
    source = key(payload.get('source'), '原始校读单')
    learner = key(payload.get('learner'), '学员')
    if payload.get('rubric_revision') != policy['revision']:
        raise ValueError('校读量表已换版')
    if any(row['id'] == evidence_id or row.get('source') == source for row in records):
        raise ValueError('校读票据或原始校读单已使用')
    lesson_key = key(payload.get('lesson'), '练习')
    lesson = active_lessons(records).get(lesson_key)
    if lesson is None:
        raise ValueError('练习已经下架')
    revision = bounded(payload.get('lesson_revision'), '练习版号', 1, 1_000_000)
    if revision != lesson['revision']:
        raise ValueError('练习已换片，请针对当前版核读')
    if payload.get('asset') != lesson['asset']:
        raise ValueError('原始校读单的片名与练习登记不符')
    day = bounded(payload.get('day'), '校读日', 0, 10_000_000)
    score = check_score(payload.get('checks'), payload.get('errors'))
    evidence = {'id': evidence_id, 'kind': 'evidence', 'learner': learner, 'lesson': lesson_key,
                'asset': lesson['asset'], 'lesson_revision': revision, 'skill': lesson['skill'], 'day': day,
                'rubric_revision': policy['revision'], 'score': score, 'source': source, 'assessor': context['actor'],
                'checks': payload['checks'], 'errors': payload['errors'], 'status': 'approved'}
    result = evaluate({'day': day, 'available_minutes': 30}, [*records, evidence], policy, dict(context, actor=learner))
    return {'changes': [evidence], 'response': {'score': score, 'evidence': evidence_id,
                                               'learner': learner, 'progression': result['progression']}}


def withdraw(payload, records, context):
    if context['role'] != 'publisher':
        raise ValueError('撤销需要辅导复核权限')
    key_value = key(payload.get('evidence'), '校读票据')
    target = next((row for row in records if row.get('kind') == 'evidence' and row['id'] == key_value), None)
    if target is None or target['status'] != 'approved' or target['source'] != payload.get('source'):
        raise ValueError('可撤销票据不存在或原始校读单不符')
    reason = payload.get('reason')
    if not isinstance(reason, str) or not 4 <= len(reason.strip()) <= 160:
        raise ValueError('请写明撤销的实际缘由')
    change = dict(target, status='voided', voided_by=context['actor'], void_reason=reason.strip())
    return {'changes': [change], 'response': {'evidence': key_value, 'status': change['status']}}


def apply(command, payload, records, policy, context):
    ordered_skills(policy)
    if command == 'assess_clip':
        return assess(payload, records, policy, context)
    if command == 'void_evidence':
        return withdraw(payload, records, context)
    raise ValueError('未知字幕校练操作')
