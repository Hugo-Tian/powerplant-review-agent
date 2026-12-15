"""Work-order defect classification and scheduling priority, protocol v2."""
PRIORITIES = ['普通', '高', '紧急']
LEGACY = {'一般': '普通', '建议': '普通', '重要': '高', '低': '普通'}

def normalize_priority(value):
    return LEGACY.get(value, value) if value is not None else None

def normalize_order(order):
    out = dict(order)
    old = out.get('level')
    if old in LEGACY:
        out['legacy_level'] = out.get('legacy_level') or old
    out['level'] = normalize_priority(old)
    out.setdefault('defect_status', 'unknown')
    if old == '正常':
        out.update(level=None, defect_status='absent')
    elif old == '待确认':
        out.update(level=None, defect_status='unknown')
    if out['defect_status'] == 'absent':
        if old == '紧急':
            out['legacy_level'] = old  # Keep the conflict for review without activating emergency push.
        out['level'] = None
    return out

def normalize_tree(value):
    """Read adapter only: immutable historical JSON remains stored verbatim."""
    if isinstance(value, list): return [normalize_tree(v) for v in value]
    if not isinstance(value, dict): return value
    out = {k: normalize_tree(v) for k, v in value.items()}
    if 'event_id' in out and 'title' in out and 'content' in out and 'level' in out:
        out = normalize_order(out)
    for key in ('level', 'effective_level', 'filed_level', 'review_level', 'from_level', 'to_level', 'suggested_level', 'escalate_level'):
        if key in out: out[key] = normalize_priority(out[key])
    return out

def validate_reviews(raw, text):
    d = raw.get('defect_review'); p = raw.get('priority_review')
    d = d if isinstance(d, dict) else {}; p = p if isinstance(p, dict) else {}
    status = d.get('status', 'unknown'); evidence = str(d.get('evidence') or '')
    if status not in ('present', 'absent', 'unknown') or (status != 'unknown' and (not evidence or evidence not in text)):
        status = 'unknown'
    defect = {'status': status, 'reason': str(d.get('reason') or '')[:300], 'evidence': evidence if evidence in text else ''}
    priority = p.get('suggested_priority'); quote = str(p.get('evidence') or '')
    if status != 'present' or priority not in PRIORITIES or not quote or quote not in text:
        priority = None
    return defect, {'suggested_priority': priority, 'reason': str(p.get('reason') or '')[:300], 'evidence': quote if quote in text else ''}

def display_result(defect, priority):
    if defect.get('status') == 'absent': return '正常'
    if defect.get('status') == 'present': return priority.get('suggested_priority') or '待确认'
    return '待确认'
