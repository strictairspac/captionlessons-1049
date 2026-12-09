from .mastery import bounded, classify, keyword


def active_lessons(records):
    return {row['id']: row for row in records if row.get('kind') == 'lesson' and row.get('published')}


def match_lesson(lesson, term, policy):
    if not term:
        return 1
    skill = lesson['skill']
    if policy['aliases'].get(term) == skill or term == skill:
        return 3
    if term in keyword(lesson['title']) or term in {keyword(tag) for tag in lesson.get('tags', [])}:
        return 2
    return 0


def evaluate(query, records, policy, context):
    day = bounded(query.get('day'), '学习日', 0, 10_000_000)
    minutes = bounded(query.get('available_minutes'), '可用分钟', 1, 120)
    term = keyword(query.get('text', ''))
    lessons = active_lessons(records)
    progression, demonstrated = classify(context['actor'], day, records, lessons, policy)
    ranked, blocked = [], set()
    for lesson in lessons.values():
        skill = lesson['skill']
        match = match_lesson(lesson, term, policy)
        state = progression[skill]
        if not match or state['qualified'] or lesson['asset'] in demonstrated[skill]:
            continue
        if state['blocked_by']:
            blocked.update(state['blocked_by'])
            continue
        difficulty = policy['difficulty'][skill]
        ranked.append((-match, -difficulty, lesson['minutes'], lesson['id'], lesson))
    ranked.sort()
    result, used_skills = [], set()
    for _, difficulty, duration, _, lesson in ranked:
        skill = lesson['skill']
        if skill in used_skills or duration > minutes:
            continue
        used_skills.add(skill)
        minutes -= duration
        result.append({'id': lesson['id'], 'title': lesson['title'], 'skill': skill, 'asset': lesson['asset'],
                       'revision': lesson['revision'], 'minutes': duration, 'difficulty': -difficulty,
                       'goal': progression[skill]})
    return {'items': result, 'blocked_prerequisites': sorted(blocked), 'minutes_remaining': minutes,
            'progression': progression, 'rubric_revision': policy['revision']}
