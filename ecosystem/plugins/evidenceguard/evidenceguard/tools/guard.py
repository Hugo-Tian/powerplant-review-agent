"""EvidenceGuard 1.0.0. Audit one bounded set of tool calls. Apache-2.0."""
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
import re
import sys

_NUMBER = re.compile(r"[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?")
_UNITS = set("% ‰ ℃ °C Pa kPa MPa bar V mV kV W mW kW MW GW A mA kA Hz kHz MHz "
             "Wh kWh MWh g kg mg t mm cm m km m/s km/h L mL s ms min h 件 台 个 人 条 次 箱 元 吨 毫秒 秒 分钟 小时 天".split())
_ALIASES = {"％": "%", "°C": "℃", "摄氏度": "℃", "帕": "Pa", "兆帕": "MPa", "千帕": "kPa",
            "千瓦": "kW", "兆瓦": "MW", "瓦": "W", "毫瓦": "mW", "千伏": "kV", "伏": "V",
            "安培": "A", "毫安": "mA", "千安": "kA", "伏特": "V", "公斤": "kg", "千克": "kg",
            "克": "g", "吨": "t", "米": "m", "千米": "km", "厘米": "cm", "毫米": "mm",
            "毫秒": "ms", "分钟": "min", "小时": "h", "秒": "s", "千瓦时": "kWh", "兆瓦时": "MWh"}
_WORDS = "|".join(sorted(_ALIASES.keys() | _UNITS, key=lambda word: (-len(word), word)))
_UNIT = re.compile(r"[ \t]*(°[A-Za-z]+|[A-Za-z]+(?:/[A-Za-z]+)*(?:[²³]|[\^]\d+)?|" + _WORDS + ")")
MAX_BYTES = 262144


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _validate(payload):
    if not isinstance(payload, dict):
        raise ValueError("expected an object")
    outputs, claims = payload.get("outputs"), payload.get("evidence")
    if not isinstance(outputs, dict) or len(outputs) > 64:
        raise ValueError("outputs must map up to 64 unique call IDs to text")
    if not isinstance(claims, list) or not 1 <= len(claims) <= 100:
        raise ValueError("expected 1..100 evidence items")
    size = 0
    for key, text in outputs.items():
        if not _text(key) or len(key) > 128 or not _text(text):
            raise ValueError("invalid call ID or output")
        size += len(key) + len(text)
    for item in claims:
        if not isinstance(item, dict) or not _text(item.get("tool")) or not _text(item.get("fact")):
            raise ValueError("each item needs tool and fact")
        if "quote" in item and not _text(item["quote"]):
            raise ValueError("empty or invalid quote")
        if len(item["tool"]) > 128 or max(len(item["fact"]), len(item.get("quote", ""))) > 2048:
            raise ValueError("claim too long")
        size += len(item["tool"]) + len(item["fact"]) + len(item.get("quote", ""))
    if size > MAX_BYTES:
        raise ValueError("input too large")
    return outputs, claims


def _tokens(text):
    values = []
    for m in _NUMBER.finditer(text):
        unit_match = _UNIT.match(text, m.end())
        unit = _ALIASES.get(unit_match[1], unit_match[1]) if unit_match else ""
        end = unit_match.end() if unit_match else m.end()
        raw = m[0].replace(",", "").replace("−", "-")
        if len(raw) > 48 or len(values) >= 512:
            raise ValueError("numeric input limit exceeded")
        try:
            number = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError("invalid number") from exc
        if abs(number.as_tuple().exponent) > 100:
            raise ValueError("exponent out of range")
        values.append((number, unit, m.start(), end, text[m.start():end]))
    return values


def _equal(target, source):
    if target.is_signed() != source.is_signed():
        return False
    if target == source:
        return True
    if target.is_zero() or target.as_tuple().exponent >= 0:
        return False
    with localcontext() as ctx:
        ctx.prec = 260
        return source.quantize(target, rounding=ROUND_HALF_UP) == target


def _scope(text, tokens, quote):
    if quote is None:
        return tokens, None
    start = text.find(quote)
    if start < 0:
        return [], "quote_mismatch"
    # Only admit a complete token, including its sign, exponent and unit.
    boundaries = {x for _, _, a, b, _ in tokens for x in range(a+1, b)}
    for match in re.finditer(re.escape(quote), text):
        a, b = match.span()
        if a not in boundaries and b not in boundaries:
            return [v for v in tokens if a <= v[2] and v[3] <= b], None
    return [], "quote_boundary"


def _numbers(wanted, actual):
    missing, units = [], []
    for value, unit, _, _, literal in wanted:
        if unit and unit not in _UNITS:
            return "unsupported_unit", [literal]
        candidates = {u for n, u, *_ in actual if _equal(value, n)}
        if candidates and unit not in candidates and all(u and u not in _UNITS for u in candidates):
            return "unsupported_unit", [literal]
        if unit not in candidates:
            (units if candidates else missing).append(literal)
    if units:
        return "unit_mismatch", units + missing
    return ("missing_numbers", missing) if missing else ("ok", [])


def audit(payload, mode="report"):
    outputs, claims = _validate(payload)
    parsed = {k: _tokens(t) for k, t in outputs.items()}
    rows = []
    for i, item in enumerate(claims):
        key, quote = item["tool"], item.get("quote")
        row = {"index": i, "tool": key, "status": "unknown_source"}
        rows.append(row)
        if key not in outputs:
            continue
        scoped, error = _scope(outputs[key], parsed[key], quote)
        if mode == "source":
            row["status"] = error or "ok"
            continue
        wanted = _tokens(item["fact"])
        if len(wanted) > 32:
            raise ValueError("at most 32 numbers per claim")
        if error:
            row["status"] = error
        elif not wanted:
            row["status"] = "ok" if quote and mode != "numeric" else "insufficient_evidence"
        else:
            row["status"], missing = _numbers(wanted, scoped)
            if missing:
                row["missing"] = missing
        if mode != "numeric" and row["status"] in {"quote_mismatch", "missing_numbers", "unit_mismatch"}:
            # A candidate is a diagnostic hint, never a substitute for the cited source.
            hints = []
            for other, text in outputs.items():
                if other == key:
                    continue
                subset, problem = _scope(text, parsed[other], quote)
                if not problem and _numbers(wanted, subset)[0] == "ok":
                    hints.append(other)
            if hints:
                row.update(status="cross_call_mismatch", candidate_ids=sorted(hints))
        if mode == "cross":
            row["possible_cross_call"] = bool(row.get("candidate_ids"))
    counts = Counter(row["status"] for row in rows)
    result = {"needs_review": counts["ok"] < len(rows), "checks": rows}
    if mode == "cross":
        result["cross_call_indices"] = [row["index"] for row in rows if row.get("candidate_ids")]
    if mode == "report":
        result["summary"] = {"total": len(rows), "review": len(rows)-counts["ok"],
                             "by_status": dict(sorted(counts.items()))}
        result["review_indices"] = [row["index"] for row in rows if row["status"] != "ok"]
    return result


def _unique(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate key")
        obj[k] = v
    return obj


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("input too large")
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
        result = audit(data)
    except (ValueError, RecursionError) as exc:
        print(json.dumps({"error": str(exc), "needs_review": True}))
        return 2
    print(json.dumps(result))
    return int(result["needs_review"])


if __name__ == "__main__":
    raise SystemExit(main())

# The offline command above needs only the standard library. Plugin hosts provide openJiuwen.
try:
    from openjiuwen.core.foundation.tool.base import Tool, ToolCard
except ModuleNotFoundError as exc:
    if exc.name != "openjiuwen":
        raise
    Tool = object
    ToolCard = None


class _GuardTool(Tool):
    def __init__(self):
        if ToolCard is None:
            raise ImportError("The Tool adapter requires openjiuwen. For offline use, run guard.py with JSON on stdin.")
        schema = {"type": "object", "required": ["outputs", "evidence"],
                  "properties": {
                      "outputs": {"type": "object", "description": "Trusted call ID to returned text, one run only",
                                  "additionalProperties": {"type": "string"}},
                      "evidence": {"type": "array", "minItems": 1, "maxItems": 100,
                                   "items": {"type": "object", "required": ["tool", "fact"],
                                             "properties": {k: {"type": "string"} for k in ("tool", "fact", "quote")}}}}}
        super().__init__(ToolCard(id=self.key, name=self.key, description=self.help_text, input_params=schema))

    async def invoke(self, inputs, **kwargs):
        try:
            return audit(inputs, self.mode)
        except ValueError as exc:
            return {"needs_review": True, "error": str(exc)}

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


class VerifyEvidence(_GuardTool):
    key, mode = "verify_evidence", "verify"
    help_text = "按调用 ID 核对引文、数值和单位。通过仅表示可观察字段匹配，语义需人工复核。"


class CheckNumericConsistency(_GuardTool):
    key, mode = "check_numeric_consistency", "numeric"
    help_text = "仅在指定来源或引文内核对数字、正负号、百分号和单位，不做单位换算。"


class DetectCrossCallMismatch(_GuardTool):
    key, mode = "detect_cross_call_mismatch", "cross"
    help_text = "查找其他调用中匹配的候选证据，返回候选 ID。禁止自动替换原引用。"


class CheckSourceTraceability(_GuardTool):
    key, mode = "check_source_traceability", "source"
    help_text = "仅检查调用 ID 是否存在及可选引文是否逐字匹配，不判断结论。"


class GenerateAuditReport(_GuardTool):
    key, mode = "generate_audit_report", "report"
    help_text = "汇总一批证据的逐条检查、状态计数与待复核索引，不回显整个工具返回文本。"
