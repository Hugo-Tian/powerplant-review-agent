"""Shared preflight for dispatch review. Signals route orders, never authorise a push."""
import re

from core.priority import normalize_priority

RISK_TERMS = (
    "着火", "起火", "火情", "冒烟", "烟雾", "焦味", "爆管", "爆炸", "爆裂", "MFT", "跳闸", "跳机",
    "打闸", "停机", "停炉", "漏氢", "氢压", "保护动作", "人身", "触电", "紧急", "立即",
)

# Restrict co-occurrences to a short passage. Surface the matched text for the reviewer.
COMPOUND_CUES = (
    re.compile(r"(?:油压|润滑油)[^。！？]{0,40}(?:联启|投入)[^。！？]{0,16}(?:仍低|未恢复|回升不明显|仍在下降)"),
    re.compile(r"(?:多层|多个|多路)火检[^。！？]{0,10}(?:失去|丢失)[^。！？]{0,20}(?:投油助燃|燃烧仍不稳)"),
    re.compile(r"(?:(?:双路|两路|两组)[^。！？]{0,6}电源|冗余(?:网络|控制器|交换机))"
               r"[^。！？]{0,10}(?:相继|同时|全部|均|先后)(?:失去|故障|离线|中断|失效)"),
)


_CHANNEL_LOSS = re.compile(
    r"(?:两个|双)通道(?:相继|先后|同时|均|全部)(?:报)?故障"
    r"[^。！？；\n]{0,22}?(?:切至手动|切为手动|为手动方式|失去自动跟踪)"
)

# Keep the new cues separate so offline comparisons can replay the previous router.
REDUNDANCY_CUES = (
    _CHANNEL_LOSS,
    re.compile(r"(?:两|双)套主保护(?:均|全部|同时)(?:未投入|退出|失效)"),
)
_HYPOTHETICAL = re.compile(r"(?:未出现|未发生|不存在|计划|拟|若|如果|假设|模拟)(?:将|发生|出现)?[ \t]*\Z")
_RECOVERED = re.compile(r"^(?:方式)?(?:运行)?[，, \t]*(?:处理后|复查后)?(?:现已|已经|已)(?:全部|均)?恢复")


# A red lane selects an audit strategy. Only these narrower, unresolved combinations
# independently request a duty decision. Never change the grade or attribute them to the model.
_DUTY_PATTERNS = (
    re.compile(r"(?:多层|多个|多路)火检(?:信号)?(?:相继|同时|均)?(?:失去|丢失)"
               r"[^。！？；\n]{0,20}?燃烧仍不稳(?:定)?"),
    _CHANNEL_LOSS,
)
_NON_EVENT = re.compile(r"未发生|未出现|不存在|假设|如果|若|计划|演练|预案|模拟(?:发生|出现|场景)|拟将")
_NOT_ACTUAL = re.compile(r"未(?:曾|能)?切|未失去|无需|计划|拟切|并非|没有|已恢复")


def duty_evidence(order: dict) -> str | None:
    """Return a verbatim span for human review, keeping title and body separate."""
    for field in ("title", "content"):
        for sentence in re.split(r"[。！？；\n]", order.get(field) or ""):
            for pattern in _DUTY_PATTERNS:
                for match in pattern.finditer(sentence):
                    prefix = sentence[max(0, match.start() - 24):match.start()]
                    if _NON_EVENT.search(prefix) or _HYPOTHETICAL.search(prefix):
                        continue
                    if _NOT_ACTUAL.search(match.group()) or _RECOVERED.match(sentence[match.end():]):
                        continue
                    return match.group()
    return None


def risk_terms(order: dict) -> list[str]:
    text = str(order.get("title") or "") + "\n" + str(order.get("content") or "")
    hits = [m.group() for t in RISK_TERMS if (m := re.search(re.escape(t), text, re.IGNORECASE))]
    hits.extend(m.group() for pattern in COMPOUND_CUES if (m := pattern.search(text)))
    for pattern in REDUNDANCY_CUES:
        for match in pattern.finditer(text):
            if _HYPOTHETICAL.search(text[max(0, match.start() - 12):match.start()]):
                continue
            if _RECOVERED.search(text[match.end():match.end() + 28]):
                continue
            hits.append(match.group())
            break
    return hits


def emergency_signal(order: dict, prediction: dict) -> bool:
    return (normalize_priority(order.get("level")) == "紧急"
            or (order.get("defect_status") == "absent" and order.get("legacy_level") == "紧急")
            or normalize_priority(prediction.get("effective_level")) == "紧急"
            or (prediction.get("priority_review") or {}).get("suggested_priority") == "紧急"
            or any(s.get("severity") == "failed" for s in (prediction.get("analysis") or {}).get("states") or []))


def absence_conflict(order: dict, prediction: dict) -> bool:
    defect = (prediction.get("defect_review") or {}).get("status", order.get("defect_status"))
    return defect == "absent" and bool(risk_terms(order) or emergency_signal(order, prediction))
