"""Local inference: raw work order + explicit user profile -> scored results.

No database, network calls or fitting during predict/rank. Existing NLP fusion
and matching formulas are preserved. Scores are not calibrated probabilities.
"""
from dataclasses import asdict, dataclass
from typing import Optional

from core.inference_types import UserProfile
from core.dispatch_risk import absence_conflict
from core.knowledge import location_only
from core.matching import MatchingEngine
from core.policy import NAMES as POLICY_DEVICE_NAMES, ROLE_RULES
from core.priority import PRIORITIES, normalize_order, normalize_priority, display_result


@dataclass
class WorkOrder:
    event_id: str
    title: str
    content: str
    level: str
    unit_no: Optional[str] = None
    device_type_name: Optional[str] = None
    manufacturer_name: Optional[str] = None
    model_code: Optional[str] = None
    kks_code: Optional[str] = None
    event_type: Optional[str] = None
    defect_status: str = "unknown"
    legacy_level: Optional[str] = None

    def __post_init__(self):
        values = normalize_order(asdict(self))
        self.level, self.defect_status = values["level"], values["defect_status"]
        self.legacy_level = values.get("legacy_level")


GRAY_ZONE = (0.4, 0.6)


def text_doubts(tags: list[dict], body: str, device_field: Optional[str]) -> list[str]:
    """Reasons the extracted device tags may not describe the order (checked on title + content only)."""
    from core.nlp import DEVICE_TYPE_DICT
    devices = [t for t in tags if t["category"] == "device_type"]
    if not devices:
        from core.knowledge import ambiguous_mentions
        hints = [f"「{m['matched']}」可能属于{m['system']}" for m in ambiguous_mentions(body)][:3]
        return ["未识别出设备：工单可能用了词典外的叫法，无法按岗位判断，规则分可能偏低"
                + (f"（知识库提示：{'；'.join(hints)}，需结合上下文判断）" if hints else "")]
    reasons = []
    if device_field:
        code = DEVICE_TYPE_DICT.get(device_field)
        words = [w for w, c in DEVICE_TYPE_DICT.items() if c == code] if code else [device_field]
        if not any(w in body for w in words):
            reasons.append(f"设备类型字段填的是「{device_field}」，但标题和正文都没有提到，字段可能填错")
    for t in devices:
        words = [w for w, c in DEVICE_TYPE_DICT.items() if c == t["code"]]
        if location_only(words, body):
            reasons.append(f"「{t['name']}」只出现在地点描述中（如汽机房、主变区域），可能不是该设备本身的问题")
    return reasons


def gray_score_needs_dispatch(score: float, tags: list[dict], order: WorkOrder,
                              profile: UserProfile, level: Optional[str], defect_status: str) -> bool:
    """Keep automatic review when known duties conflict with the matcher, or policy is ambiguous."""
    devices = {tag["code"] for tag in tags if tag["category"] == "device_type"}
    if (defect_status != "present" or not order.unit_no or level not in PRIORITIES
            or profile.role not in ROLE_RULES or len(devices) != 1
            or not devices <= POLICY_DEVICE_NAMES.keys()):
        return True
    core_devices, _ = ROLE_RULES[profile.role]
    owns_unit = order.unit_no in profile.responsible_units
    policy_push = bool(devices & core_devices) or (level == "紧急" and owns_unit)
    return bool(score >= MatchingEngine.PUSH_THRESHOLD) != policy_push


def triage(score: float, tags: list[dict], analysis, *, body: Optional[str] = None,
           device_field: Optional[str] = None, gray_dispatch: bool = True,
           confirmed_core_device: bool = False, device_doubts: Optional[list[str]] = None) -> dict:
    """Decide whether a result deserves focused human review, and say why.

    ``body`` (title + content) enables the text checks: no device recognised, device field
    not mentioned in the text, device word used only as a place name."""
    reasons = []
    lo, hi = GRAY_ZONE
    gray = lo <= score < hi and not confirmed_core_device
    if analysis is not None:
        if analysis.defect_review and (analysis.defect_review["status"] == "unknown" or (analysis.defect_review["status"] == "present" and not analysis.priority_review.get("suggested_priority"))):
            reasons.append("缺陷或处理优先级信息不足，待人工确认")
        if analysis.status == "error":
            reasons.append("大模型调用失败，本条只用了规则结果")
        if analysis.level_review:
            r = analysis.level_review
            reasons.append(f"大模型建议把等级从「{r['from_level']}」上调为「{r['to_level']}」")
        failed = [s for s in getattr(analysis, "states", None) or [] if s["severity"] == "failed"]
        if failed:
            reasons.append("原文描述功能已失去（失效）：" + "；".join(f"{s['object']}“{s['span']}”" for s in failed[:2]))
        llm_only = [t["name"] for t in tags if t.get("source") == "llm" and t["category"] == "device_type"]
        if llm_only:
            reasons.append(f"大模型识别出规则未覆盖的设备：{'、'.join(llm_only)}")
        # 词表外新词不触发重点审核：它是词表维护问题，在“学习与评估”页集中处理
    if device_doubts is not None:
        reasons.extend(device_doubts)
    elif body is not None:
        reasons.extend(text_doubts(tags, body, device_field))
    dispatch_review = bool(reasons or (gray and gray_dispatch))
    if gray:
        reasons.insert(0, f"匹配分 {score:.2f} 处于灰区（{lo}–{hi}），推或不推都有理由")
    return {"needs_review": bool(reasons), "needs_dispatch_review": dispatch_review, "reasons": reasons}


def is_confirmed_core_device(tags: list[dict], body: str, order: WorkOrder, profile: UserProfile,
                             level: Optional[str], status: str, device_doubts: list[str]) -> bool:
    """Use the duty table when rules identify one unambiguous core device in the original text."""
    if (status != "present" or level not in PRIORITIES or not order.unit_no
            or not profile.responsible_units or device_doubts):
        return False
    devices = [t for t in tags if t["category"] == "device_type"]
    if len(devices) != 1:
        return False
    device = devices[0]
    core, _ = ROLE_RULES.get(profile.role, (set(), set()))
    span = device.get("span")
    return bool(device.get("rule") and span and span in body and device["code"] in core)


class PushPredictor:
    """Reuse one instance. Supply pre-extracted tags to skip text extraction.

    Local text mode uses the original rule + TF-IDF fusion with built-in corpus.
    It deliberately does not refit from changing database data or call an LLM.
    """

    def __init__(self, *, text_enabled: bool = True, analyzer=None, r4_extractor=None, priority_analyzer=None):
        """``analyzer``: optional core.llm.OrderAnalyzer. When enabled its tags are
        fused with rule + TF-IDF tags and its level review may raise severity."""
        self.matching = MatchingEngine()
        self.text_enabled = text_enabled
        self.analyzer = analyzer
        self.r4_extractor = r4_extractor
        self.priority_analyzer = priority_analyzer
        if text_enabled:
            from core.nlp import RuleExtractor, TFIDFExtractor, TagFusionEngine
            self.rules = RuleExtractor()
            self.tfidf = TFIDFExtractor()
            self.fusion = TagFusionEngine()
            if not self.tfidf._enabled:
                raise RuntimeError("Text inference requires jieba and scikit-learn; install requirements.txt")

    def predict(self, order: WorkOrder, profile: UserProfile, *, tags=None, weights=None,
                extract_cache: Optional[dict] = None) -> dict:
        """``extract_cache``: dict shared by one batch (e.g. /push/run) so each order's text is
        extracted once, not once per user; extraction does not depend on the user."""
        if not order.event_id or not (order.title.strip() or order.content.strip()):
            raise ValueError("event_id and non-empty title or content are required")
        analysis = None
        body = order.title + ("\n" + order.content if order.content else "")
        level = order.level
        if tags is None:
            if not self.text_enabled:
                raise ValueError("Pass extracted tags or enable text inference")
            text = self.order_text(order)
            key = (order.event_id, text, body, order.level, order.defect_status)
            if extract_cache is not None and key in extract_cache:
                analysis, cached = extract_cache[key]
                tags = [dict(t) for t in cached]
            else:
                analysis = self.analyze(order, text)
                llm_tags = analysis.tags if analysis and analysis.status == "ok" else []
                rule_tags = self.rules.extract(text, order.event_id)
                tags = [asdict(t) for t in self.fusion.fuse(
                    rule_tags, llm_tags, tfidf_tags=self.tfidf.extract(text, order.event_id))]
                llm_keys = {(t.code, t.category) for t in llm_tags}
                rule_keys = {(t.code, t.category, t.span) for t in rule_tags if t.category == "device_type"}
                for t in tags:  # fusion marks any multi-source tag "merged"; record LLM involvement explicitly
                    t["llm"] = (t["code"], t["category"]) in llm_keys
                    if t["category"] == "device_type":
                        t["rule"] = (t["code"], t["category"], t["span"]) in rule_keys
                if extract_cache is not None:
                    extract_cache[key] = (analysis, [dict(t) for t in tags])
            mode = "rule_tfidf_llm" if analysis and analysis.status == "ok" else "rule_tfidf_builtin"
            if analysis and analysis.status == "ok":
                if self.priority_analyzer:
                    mode = "rule_tfidf_priority_14b"
                elif self.r4_extractor:
                    mode = "rule_tfidf_r4"
            if analysis and analysis.level_review:
                level = analysis.level_review["to_level"]
        else:
            tags = [dict(t) for t in tags]
            mode = "provided_tags"
        defect = (analysis.defect_review if analysis and analysis.defect_review else
                  {'status': order.defect_status, 'reason': '填报状态；未进行模型缺陷核实', 'evidence': ''})
        priority = (analysis.priority_review if analysis and analysis.priority_review else
                    {'suggested_priority': level if defect['status'] == 'present' else None, 'reason': '填报优先级', 'evidence': ''})
        if analysis and analysis.defect_review:
            # New protocol: missing/unknown classification must not become an emergency by fallback.
            level = priority['suggested_priority']
        if defect['status'] == 'absent': level = None
        device_doubts = [] if mode == "provided_tags" else text_doubts(tags, body, order.device_type_name)
        confirmed_core = mode != "provided_tags" and is_confirmed_core_device(
            tags, body, order, profile, level, defect["status"], device_doubts)
        result = self.matching.score(order.event_id, profile, tags, order.unit_no, level, weights,
                                     confirmed_core_device=confirmed_core)
        if defect['status'] == 'absent':
            result.score = 0.0
            result.push_type = 'personal'
            result.push_reasons = ['明确无缺陷，保留检查记录，不作维修推送']
        if analysis and analysis.level_review:
            review = analysis.level_review
            result.push_reasons.insert(0, f"AI 复核：等级由「{review['from_level']}」上调为"
                                          f"「{review['to_level']}」，依据原文“{review['evidence']}”")
        review_queue = triage(result.score, tags, analysis, device_doubts=device_doubts,
                              confirmed_core_device=confirmed_core,
                              gray_dispatch=gray_score_needs_dispatch(
                                  result.score, tags, order, profile, level, defect['status']))
        public_analysis = analysis.to_public() if analysis else None
        if defect['status'] == 'absent':
            conflict = absence_conflict(asdict(order), {"defect_review": defect, "priority_review": priority,
                                                       "analysis": public_analysis})
            review_queue["needs_dispatch_review"] = conflict
            if conflict:
                review_queue["needs_review"] = True
                review_queue["reasons"].append("无缺陷标记与风险线索冲突，需值班核实")
                result.push_reasons = ["缺陷状态与风险线索冲突，暂缓派发并核实"]
        displayed_priority = priority
        if mode == "rule_tfidf_priority_14b":
            suggestion = priority["suggested_priority"]
            displayed_priority = {"suggested_priority": level}
            if suggestion != level:
                reason = (f"未填写优先级，本地模型建议「{suggestion}」，请值班人员确认后再定档"
                          if level is None else
                          f"填报等级为「{level}」，本地模型建议「{suggestion}」，请值班人员复核")
                review_queue["reasons"].append(reason)
                review_queue["needs_review"] = True
                if suggestion == "紧急":
                    review_queue["needs_dispatch_review"] = True
        return {**asdict(result), "tags": tags, "inference_mode": mode,
                "effective_level": level, "defect_review": defect, "priority_review": priority,
                "display_result": "待确认" if defect["status"] == "absent" and review_queue["needs_dispatch_review"]
                                  else display_result(defect, displayed_priority),
                "triage": review_queue,
                "analysis": public_analysis,
                "model_version": "weighted-matching-v3",
                "confidence": None,
                "confidence_note": "未进行概率校准；score 是匹配分，标签 confidence 是启发式提取权重。"}

    @staticmethod
    def order_text(order: WorkOrder) -> str:
        extra = [order.device_type_name, order.manufacturer_name,
                 order.model_code, order.kks_code, order.event_type]
        text = order.title
        if any(extra):
            text += "\n" + " ".join(value for value in extra if value)
        return text + "\n" + order.content

    def analyze(self, order: WorkOrder, text: str | None = None):
        """Run the LLM step once per order text (cached by the analyzer)."""
        if self.priority_analyzer or self.r4_extractor:
            body = order.title + ("\n" + order.content if order.content else "")
            if self.priority_analyzer:
                return None if order.defect_status == "absent" else self.priority_analyzer.analyze(body)
            return self.r4_extractor.analyze(body, order.level)
        if self.analyzer is None:
            return None
        return self.analyzer.analyze(text or self.order_text(order), order.level)

    def rank(self, orders: list[WorkOrder], profile: UserProfile, *,
             threshold: float = 0.0, limit: Optional[int] = None, weights=None) -> list[dict]:
        if not 0 <= threshold <= 1:
            raise ValueError("threshold must be between 0 and 1")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError("limit must be a non-negative integer")
        results = [self.predict(order, profile, weights=weights) for order in orders]
        results = [r for r in results if r["score"] >= threshold]
        results.sort(key=lambda r: r["score"], reverse=True)
        if limit is not None:
            results = results[:limit]
        return [dict(result, rank=i) for i, result in enumerate(results, 1)]
