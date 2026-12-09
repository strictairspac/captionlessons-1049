from collections import defaultdict
import re
import unicodedata


KEY = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,79}\Z')


def key(value, label):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f'{label}编号无效')
    return value


def bounded(value, label, first, last):
    if type(value) is not int or not first <= value <= last:
        raise ValueError(f'{label}应在 {first} 至 {last} 之间')
    return value


def keyword(value):
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError('练习标签须为最多 80 字符的文本')
    return ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())


def ordered_skills(policy):
    graph = policy.get('skills')
    if not isinstance(graph, dict) or not 1 <= len(graph) <= 40:
        raise ValueError('技能表应包含 1 至 40 个技能')
    route, visiting, done = [], set(), set()

    def walk(skill):
        if skill in visiting:
            raise ValueError('技能前置关系成环')
        if skill in done:
            return
        predecessors = graph.get(skill)
        if not isinstance(predecessors, list) or any(not isinstance(parent, str) for parent in predecessors):
            raise ValueError('前置技能缺失或格式错误')
        visiting.add(skill)
        for parent in predecessors:
            walk(parent)
        visiting.remove(skill)
        done.add(skill)
        route.append(skill)

    for skill in graph:
        walk(skill)
    bounded(policy.get('minimum_score'), '技能合格分', 1, 100)
    bounded(policy.get('items_per_skill'), '技能样本数', 1, 20)
    bounded(policy.get('evidence_days'), '证据有效日数', 1, 365)
    if set(policy.get('difficulty', {})) != set(graph):
        raise ValueError('各技能都必须登记难度')
    for value in policy['difficulty'].values():
        bounded(value, '难度', 1, 10)
    return route


def evidence_counts(actor, day, records, lessons, policy):
    counts = defaultdict(set)
    for evidence in records:
        if (evidence.get('kind') != 'evidence' or evidence['status'] != 'approved' or
                evidence['learner'] != actor or evidence['rubric_revision'] != policy['revision'] or
                not day - policy['evidence_days'] <= evidence['day'] <= day or
                evidence['score'] < policy['minimum_score']):
            continue
        lesson = lessons.get(evidence['lesson'])
        if (lesson is None or lesson['revision'] != evidence['lesson_revision'] or
                lesson['asset'] != evidence['asset'] or lesson['skill'] != evidence['skill']):
            continue
        counts[evidence['skill']].add(evidence['asset'])
    return counts


def classify(actor, day, records, lessons, policy):
    order = ordered_skills(policy)
    samples = evidence_counts(actor, day, records, lessons, policy)
    credentials = set()
    data = {}
    for skill in order:
        missing = sorted(set(policy['skills'][skill]) - credentials)
        adequate = len(samples[skill]) >= policy['items_per_skill']
        if adequate and not missing:
            credentials.add(skill)
        data[skill] = {'count': len(samples[skill]), 'needed': policy['items_per_skill'], 'blocked_by': missing,
                       'qualified': skill in credentials}
    return data, samples


def check_score(checks, errors):
    counts = bounded(checks, '抽查行数', 6, 200)
    wrong = bounded(errors, '错行数', 0, counts)
    return (100 * (counts - wrong) + counts // 2) // counts
