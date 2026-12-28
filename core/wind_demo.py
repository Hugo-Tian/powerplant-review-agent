"""Offline wind profile. Only simulated assets, people and routing decisions."""
import re

ZONES = {
    "north": ("北区", ["WT-16", "WT-17", "WT-18"]),
    "south": ("南区", ["WT-26", "WT-27", "WT-28"]),
}
# Role, equipment vocabulary, synthetic north/south specialists.
DISCIPLINES = {
    "mech": ("风机机械专工", ["齿轮箱", "轴承", "叶片", "主轴", "传动链", "制动器"], ["林川", "宋远"]),
    "electric": ("电气专工", ["变流器", "发电机", "箱变", "变压器", "集电线路", "电缆"], ["许宁", "程宇"]),
    "control": ("控制专工", ["变桨", "偏航", "主控", "PLC", "编码器", "风速仪"], ["周航", "陈青"]),
    "monitor": ("状态监测专工", ["振动", "测振", "油液", "温度传感器", "CMS", "SCADA"], ["沈岚", "陆涛"]),
}
SAMPLES = [
    {"title": "轴承连续报警", "unit_no": "WT-17", "level": "普通",
     "content": "齿轮箱高速轴轴承温度持续升高，近三日多次报警。"},
    {"title": "变桨反馈异常", "unit_no": "WT-27", "level": "普通",
     "content": "变桨系统位置反馈异常，编码器读数间歇中断。"},
    {"title": "跨专业故障", "unit_no": "WT-18", "level": "高",
     "content": "变流器故障，主控系统通讯异常。"},
    {"title": "例行巡检", "unit_no": "WT-26", "level": "普通",
     "content": "叶片例行巡检，检查正常，未见异常。"},
]
UNITS = {unit: name for name, units in ZONES.values() for unit in units}
ROSTER = [
    {"user_id": f"{key}-{discipline}", "name": names[index], "role": role,
     "zone": name, "responsible_units": units, "currently_pushed": False, "current_score": None}
    for index, (key, (name, units)) in enumerate(ZONES.items())
    for discipline, (role, _, names) in DISCIPLINES.items()
]
DEVICES = {role: terms for role, terms, _ in DISCIPLINES.values()}
DIRECT = ("冒烟", "着火", "起火", "失火", "紧急停机", "飞车", "叶片断裂", "失控")
TREND = ("温度持续升高", "温度持续上升", "振动持续升高", "振动持续增大")
REPEATED = ("多次报警", "多次出现异常报警", "连续报警", "反复报警", "多次告警")


def active_phrases(text, terms):
    """Keep exact spans, excluding simple local negatives, recovery and drill descriptions."""
    hits = []
    for clause in re.split(r"[，,。！？；;\n]", text):
        if "演练" in clause or "模拟测试" in clause:
            continue
        for term in terms:
            for match in re.finditer(term, clause):
                if re.search(r"(?:无|未见|未发现|未发生|没有|未|排除)$", clause[:match.start()]):
                    continue
                if re.match(r"(?:已)?(?:消除|解除|恢复正常)", clause[match.end():]):
                    continue
                hits.append(term)
    return list(dict.fromkeys(hits))


def review(order):
    from core.agent_dispatch import aggregate

    text, level = order["content"], order["level"]
    matches = {role: [t for t in terms if t.lower() in text.lower()] for role, terms in DEVICES.items()}
    owners = [role for role, terms in matches.items() if terms]
    direct = active_phrases(text, DIRECT)
    trend = active_phrases(text, TREND)
    repeated = active_phrases(text, REPEATED)
    # Only archive a complete, unambiguous normal inspection. Unrecognised
    # clauses (e.g. another defect after 检查正常) must still go to a reviewer.
    clauses = [s.strip() for s in re.split(r"[，,。！？；;\n]", text) if s.strip()]
    normal = {"检查正常", "未见异常", "未见冒烟", "未见报警", "无异常"}
    inspections = {term + "例行巡检" for terms in matches.values() for term in terms}
    routine = (level == "普通" and len(owners) == 1 and "检查正常" in clauses
               and any(s in inspections for s in clauses)
               and all(s in normal or s in inspections for s in clauses))
    if direct or level == "紧急" or not owners or len(owners) > 1:
        path = ["red"]
        reason = ("填报紧急，按机组名册覆盖" if level == "紧急" else "原文出现风险线索" if direct
                  else "涉及多个专业，联合核对职责" if owners else "设备未识别，需人工核实归属")
    elif routine:
        path, reason = ["green"], "例行巡检且有明确正常结论，留档备查"
    else:
        path, reason = ["yellow"], "单一设备专业，按岗位职责复核"

    compound = bool(trend and repeated)
    if compound and path == ["yellow"]:
        path.append("red")
        reason = "单专业初审发现持续上升与重复报警，升级联审"
    pending = bool(direct or compound) and level != "紧急"
    experts = [] if path == ["green"] else list(owners)
    if compound and "状态监测专工" not in experts:
        experts.append("状态监测专工")
    if path[-1] == "red":
        experts.append("值班长")
    roles = {}
    for role in DEVICES:
        selected = role in owners and not routine
        roles[role] = {"result": {"decisions": {
            "own_unit": {"decision": "must" if selected else "none"},
            "other_units": {"decision": "reference" if selected else "none"},
        }}}
    dispatch = aggregate(order, ROSTER, roles, level, pending_emergency=pending)
    return {
        **dispatch, "order": order, "zone": UNITS[order["unit_no"]], "level": level,
        "engine": "wind_rules_v1", "status": "ok", "lane_path": path, "reason": reason,
        "matches": {role: matches[role] for role in owners}, "experts": experts, "roles": roles,
        "evidence": list(dict.fromkeys(direct + trend + repeated)),
        "requires_human": pending or not owners,
        "suspected_emergency": {"flag": pending, "status": "pending" if pending else None},
    }
