"""Reusable NLP components without database access. TF-IDF fits at initialization."""
from __future__ import annotations
import json
import os
import re
import logging
from dataclasses import dataclass, field, asdict
from typing import Optional

from core.knowledge import LOCATION_SUFFIXES, direct_rule_synonyms, location_only

logger = logging.getLogger(__name__)

try:
    import jieba
    import jieba.analyse
    jieba.setLogLevel(logging.WARNING)
    # 将领域专有词加入 jieba 词典，提升分词准确率
    _DOMAIN_WORDS = [
        "汽轮机", "高压缸", "中压缸", "低压缸", "给水泵", "循环水泵",
        "凝汽器", "脱硝", "脱硫", "除尘器", "励磁系统", "调速系统",
        "振动超标", "温度高", "效率下降", "差压高", "控制故障",
        "胀差", "油温高", "通讯中断", "轴封", "汽封", "油膜",
        "东方汽轮机", "哈电集团", "南瑞继保", "上海电气", "特变电工",
    ]
    for _w in _DOMAIN_WORDS:
        jieba.add_word(_w)
    _JIEBA_AVAILABLE = True
except ImportError:
    _JIEBA_AVAILABLE = False
    logger.warning("jieba 未安装，TF-IDF 提取器将禁用")


# ============================================================
# 数据结构
# ============================================================

@dataclass
class ExtractedTag:
    code: str
    name: str
    category: str
    confidence: float
    source: str
    span: Optional[str] = None


@dataclass
class ExtractionResult:
    event_id: str
    tags: list[ExtractedTag] = field(default_factory=list)
    model_version: str = ""
    token_count: int = 0
    duration_ms: int = 0
    raw_llm_output: Optional[dict] = None
    error: Optional[str] = None


# ============================================================
# 1. 规则提取器
# ============================================================

DEVICE_TYPE_DICT: dict[str, str] = {
    "汽轮机": "TURBINE", "汽机": "TURBINE", "蒸汽轮机": "TURBINE",
    "高压缸": "TURBINE_HP", "中压缸": "TURBINE_MP", "低压缸": "TURBINE_LP",
    "发电机": "GENERATOR", "定子": "GENERATOR", "转子": "GENERATOR",
    "励磁": "EXCITER", "AVR": "EXCITER", "励磁系统": "EXCITER",
    "变压器": "TRANSFORMER", "主变": "TRANSFORMER", "厂变": "AUX_TRANSFORMER",
    "锅炉": "BOILER", "炉膛": "BOILER",
    "给水泵": "FWP", "小机": "FWP", "泵汽轮机": "FWP",
    "循环水泵": "CWP",
    "凝汽器": "CONDENSER", "真空": "CONDENSER",
    "空冷": "ACC", "冷却塔": "COOLING_TOWER",
    "脱硝": "SCR", "催化剂": "SCR",
    "脱硫": "FGD",
    "除尘器": "ESP",
    "DEH": "DEH_CTRL", "调速": "GOV_CTRL",
    "DCS": "DCS",
    # 热工测点、仪表与执行机构（热控专工负责）
    "测点": "INSTRUMENT", "变送器": "INSTRUMENT", "探头": "INSTRUMENT", "前置器": "INSTRUMENT",
    "执行机构": "INSTRUMENT", "定位器": "INSTRUMENT", "热控": "INSTRUMENT",
}

MANUFACTURER_DICT: dict[str, str] = {
    "东方汽轮机": "MFR_DFST", "东汽": "MFR_DFST",
    "哈电": "MFR_HARBIN", "哈汽": "MFR_HARBIN",
    "上海电气": "MFR_SEC", "上电": "MFR_SEC",
    "南瑞继保": "MFR_NARI", "南瑞": "MFR_NARI",
    "特变电工": "MFR_TBEA",
    "西安变压器": "MFR_XATR",
    "龙净环保": "MFR_LJEP",
    "郑州煤机": "MFR_ZZMC",
}

FAULT_TYPE_DICT: dict[str, str] = {
    "效率下降": "FAULT_EFFICIENCY", "效率异常": "FAULT_EFFICIENCY",
    "振动超标": "FAULT_VIBRATION", "振动异常": "FAULT_VIBRATION", "振动大": "FAULT_VIBRATION",
    "温度高": "FAULT_OVERTEMP", "油温高": "FAULT_OVERTEMP", "超温": "FAULT_OVERTEMP",
    "泄漏": "FAULT_LEAKAGE", "漏油": "FAULT_LEAKAGE", "漏水": "FAULT_LEAKAGE",
    "漏浆": "FAULT_LEAKAGE", "滴水": "FAULT_LEAKAGE", "漏汽": "FAULT_LEAKAGE",
    "漏气": "FAULT_LEAKAGE", "渗漏": "FAULT_LEAKAGE", "渗水": "FAULT_LEAKAGE",
    "漏煤": "FAULT_LEAKAGE", "内漏": "FAULT_LEAKAGE",
    "堵塞": "FAULT_BLOCKAGE", "堵管": "FAULT_BLOCKAGE",
    "差压高": "FAULT_DIFF_PRESSURE",
    "控制故障": "FAULT_CONTROL", "通讯中断": "FAULT_CONTROL", "卡件故障": "FAULT_CONTROL",
    "电气异常": "FAULT_ELECTRICAL", "电流不平衡": "FAULT_ELECTRICAL",
    "参数异常": "FAULT_PARAMETER", "测点不准": "FAULT_PARAMETER", "指示不准": "FAULT_PARAMETER",
    "显示不准": "FAULT_PARAMETER", "测点偏差大": "FAULT_PARAMETER", "流量偏差大": "FAULT_PARAMETER",
    "水位偏差大": "FAULT_PARAMETER", "PH值不准": "FAULT_PARAMETER", "PH计不准": "FAULT_PARAMETER",
    "pH值不准": "FAULT_PARAMETER", "pH计不准": "FAULT_PARAMETER",
    "胀差": "FAULT_DIFF_EXP", "胀差大": "FAULT_DIFF_EXP",
}

KEYWORD_DICT: dict[str, str] = {
    "轴封": "KW_SHAFT_SEAL", "汽封": "KW_STEAM_SEAL",
    "轴承": "KW_BEARING",
    "隔板": "KW_DIAPHRAGM",
    "热电偶": "KW_THERMOCOUPLE",
    "密封水": "KW_SEAL_WATER",
    "真空泵": "KW_VACUUM_PUMP",
    "油膜": "KW_OIL_FILM",
    "冷却水": "KW_COOLING_WATER",
    "无功": "KW_REACTIVE_POWER",
    "有功": "KW_ACTIVE_POWER",
}

KKS_PATTERN = re.compile(r"\b([A-Z]{1,4}[-_]?[A-Z0-9]{2,8}(?:[-_][A-Z0-9]{1,5})?)\b")
MODEL_PATTERN = re.compile(r"\b([A-Z]{1,6}[-]?\d{2,6}(?:[./\-]\d+){0,3})\b")


_MISSING_TRAVEL_SIGNAL = r"(?:无|没有|未收到|未返回)[开关]到位(?:反馈|信号)"
_ABNORMAL_FEEDBACK = r"反馈(?:量|值|频率|信号)?(?:频繁|反复|突然|持续)?(?:跳变|突降|突升|波动(?:过大|偏大|大))"
_INSTRUMENT_EVIDENCE = re.compile(
    r"(?i:ph)(?:计(?:测点)?(?:显示)?(?:不准|故障|损坏)|值(?:测点|指示|显示)?不准)"
    rf"|(?:调门|调节阀)(?:阀位|开度|位置)?{_ABNORMAL_FEEDBACK}"
    r"|[开关]到位(?:限位器|行程开关)(?:故障|损坏|失灵)"
    rf"|{_MISSING_TRAVEL_SIGNAL}"
)
_DIRECT_DEVICE_ALIASES = direct_rule_synonyms()
_AUX_TRANSFORMER_ALIASES = {word for word, code in _DIRECT_DEVICE_ALIASES.items() if code == "AUX_TRANSFORMER"}
_AUX_TRANSFORMER_PATTERN = re.compile(
    "|".join(map(re.escape, sorted(_AUX_TRANSFORMER_ALIASES, key=len, reverse=True))) or r"(?!)"
)

CONTEXTUAL_FAULT_PATTERNS: dict[str, re.Pattern[str]] = {
    "FAULT_ELECTRICAL": re.compile(
        r"(?:控制|电源|保护|开关|合闸|跳闸|二次)?回路(?:发生|出现)?断线"
        r"|(?:断路器|开关|空开)(?:[ \t]*[A-Z0-9-]{1,12})?(?:出现|发生|运行中)?"
        r"(?:经常|反复|频繁|异常|突然)?"
        r"(?:跳闸|合不上|无法合闸|合闸失败|(?:一合闸?|合上|合闸)后?"
        r"(?:就|即|立即)(?:跳闸|跳(?=[，,。；;！？!?\s]|$)))"
        r"|(?:电机|绕组|电缆|线路)(?:对地)?绝缘(?:不合格|偏低|低于(?:标准|要求)|低(?=[，,。；;！？!?\s]|$))",
        re.IGNORECASE,
    ),
    "FAULT_CONTROL": re.compile(
        _MISSING_TRAVEL_SIGNAL +
        r"|[开关]到位(?:限位器|反馈|信号)(?:故障|丢失|中断|不返回)"
        r"|保护信号(?:(?:无法|不能)复归|复归不掉)"
    ),
    "FAULT_PARAMETER": re.compile(
        _ABNORMAL_FEEDBACK +
        r"|油位(?:读数|指示|显示)?(?:偏低|过低|低低|低于(?:允许|运行|保护)?(?:下限|限值)|低(?![限频压]))(?:报警)?"
        r"|(?:测点|变送器)(?:[ \t]*\d{1,3})?(?:显示|出现)?"
        r"(?:损坏|坏点|坏(?=[，,。；;！？!?\s]|$))"
        r"|(?:温度|流量|压力|液位|水位|油位|料位)(?:[ \t]*\d{1,3})?(?:显示|出现)?坏点"
    ),
    "FAULT_VIBRATION": re.compile(
        r"(?:振动(?:幅度|值)?|振幅|轴振)"
        r"(?:偏大|过大|明显增大|超限|偏高|过高|大于(?:允许|运行|保护)?(?:限值|上限)|大(?!于))"
    ),
}
DIRECT_FAULT_CODES = frozenset({"FAULT_LEAKAGE", *CONTEXTUAL_FAULT_PATTERNS})
_NEGATED_FAULT_PREFIX = re.compile(
    r"(?:未(?:见|发现|观察到|发生|出现|检测到)|没有(?:发现|出现|发生)?|无)"
    r"(?:明显|新增|持续)?的?$"
)
_CLAUSE_BOUNDARY = re.compile(r"[，,。.;；！？!?：:\r\n]|但是|但|却")
_NON_FAULT_CONTEXT = re.compile(
    r"(?:未(?:见|发现|观察到|发生|出现|检测到)|没有(?:发现|出现|发生)|确认无|"
    r"模拟|演练|防止|避免|计划(?:开展|进行)?).{0,24}$"
)
_TEST_SUFFIX = re.compile(
    r"[ \t]*(?:试验|测试|演练|演示|(?:报警)?(?:设定值|定值|阈值)(?:核对|校验|检查|设置|整定|调整))"
)


def _is_reported_fault(text: str, match: re.Match[str], code: str) -> bool:
    start = match.start()
    if _NEGATED_FAULT_PREFIX.search(text[max(0, start - 12):start]):
        return False
    if code == "FAULT_VIBRATION" and match.group().endswith("大") and text.startswith("于", match.end()):
        return False
    if code in CONTEXTUAL_FAULT_PATTERNS:
        clause_prefix = _CLAUSE_BOUNDARY.split(text[max(0, start - 32):start])[-1]
        return not (_NON_FAULT_CONTEXT.search(clause_prefix) or _TEST_SUFFIX.match(text, match.end()))
    return True


def _has_reported_fault(text: str, term: str, code: str) -> bool:
    return any(_is_reported_fault(text, match, code) for match in re.finditer(re.escape(term), text))


def _component_used_as_location(word: str, code: str, text: str) -> bool:
    return _DIRECT_DEVICE_ALIASES.get(word) == code and location_only([word], text)


def _transformer_mentions(text: str) -> tuple[str | None, bool]:
    # An explicit station-service transformer name absorbs its shorter aliases and the generic suffix.
    matches = _AUX_TRANSFORMER_PATTERN.finditer(text)
    evidence = max((m.group() for m in matches if not text.startswith(LOCATION_SUFFIXES, m.end())),
                   key=len, default=None)
    return evidence, "变压器" in _AUX_TRANSFORMER_PATTERN.sub(" ", text)


class RuleExtractor:
    def extract(self, text: str, event_id: str) -> list[ExtractedTag]:
        tags: list[ExtractedTag] = []

        def _add(code, name, category, confidence, span):
            tags.append(ExtractedTag(
                code=code, name=name, category=category,
                confidence=confidence, source="rule", span=span
            ))

        instrument = next((m for m in _INSTRUMENT_EVIDENCE.finditer(text)
                           if _is_reported_fault(text, m, "FAULT_CONTROL")), None)
        aux_span, has_generic_transformer = _transformer_mentions(text)
        for kw, code in DEVICE_TYPE_DICT.items():
            if code == "INSTRUMENT" and instrument is not None:
                continue
            if code == "AUX_TRANSFORMER" and kw in _AUX_TRANSFORMER_ALIASES:
                if kw == aux_span:
                    _add(code, kw, "device_type", 0.95, kw)
                continue
            if kw == "变压器" and not has_generic_transformer:
                continue
            if kw in text and not _component_used_as_location(kw, code, text):
                _add(code, kw, "device_type", 0.95, kw)
        if instrument is not None:
            evidence = instrument.group()
            _add("INSTRUMENT", evidence, "device_type", 0.95, evidence)
        for kw, code in MANUFACTURER_DICT.items():
            if kw in text:
                _add(code, kw, "manufacturer", 0.97, kw)
        direct_faults = set()
        for kw, code in FAULT_TYPE_DICT.items():
            if code in DIRECT_FAULT_CODES:
                if code in direct_faults or not _has_reported_fault(text, kw, code):
                    continue
                direct_faults.add(code)
            elif kw not in text:
                continue
            _add(code, kw, "fault_type", 0.90, kw)
        for code, pattern in CONTEXTUAL_FAULT_PATTERNS.items():
            if code in direct_faults:
                continue
            match = next((m for m in pattern.finditer(text) if _is_reported_fault(text, m, code)), None)
            if match is not None:
                evidence = match.group()
                _add(code, evidence, "fault_type", 0.90, evidence)
        for kw, code in KEYWORD_DICT.items():
            if kw in text:
                _add(code, kw, "keyword", 0.85, kw)
        for m in KKS_PATTERN.finditer(text):
            val = m.group(1)
            if len(val) >= 4:
                _add(f"KKS_{val}", val, "kks", 0.80, val)
        for m in MODEL_PATTERN.finditer(text):
            val = m.group(1)
            if len(val) >= 6:
                _add(f"MODEL_{val}", val, "model", 0.75, val)

        return tags


# ============================================================
# 2. TF-IDF 关键词提取器（jieba 分词 + sklearn TF-IDF）
# ============================================================

# 电厂领域语料库，用于建立 IDF 基准（覆盖常见设备/故障/操作场景）
_TFIDF_CORPUS = [
    "汽轮机高压缸振动超标故障检修处理",
    "发电机定子绝缘异常温度过高报警",
    "锅炉给水泵效率下降轴封漏水处置",
    "励磁系统AVR控制故障通讯中断",
    "变压器主变差压高油温高检查",
    "循环水泵凝汽器真空泄漏堵塞处理",
    "调速系统DEH控制卡件故障参数异常",
    "轴承轴封油膜冷却水热电偶检查更换",
    "东方汽轮机哈电集团设备维修保养",
    "振动异常效率下降温度高泄漏故障排查",
    "高压缸中压缸低压缸胀差转子叶片裂纹",
    "无功有功功率调节密封水真空泵运行",
    "脱硝催化剂脱硫除尘器运行异常处理",
    "空冷冷却塔循环水系统检修作业",
    "DCS控制系统卡件通讯异常故障恢复",
]


class TFIDFExtractor:
    """
    基于 jieba 分词 + TF-IDF 的语义关键词提取器。
    先用 jieba 对事件文本做中文分词，再用 TF-IDF 算法对词语打分，
    最后将高权重词与领域词典匹配，输出结构化标签。
    """

    def __init__(self) -> None:
        self._enabled = False
        if not _JIEBA_AVAILABLE:
            return
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer

            def _jieba_tokenizer(text: str) -> list[str]:
                return [w for w in jieba.cut(text) if len(w) >= 2]

            self._vectorizer = TfidfVectorizer(
                tokenizer=_jieba_tokenizer,
                token_pattern=None,
                min_df=1,
                sublinear_tf=True,   # 对 TF 取对数，抑制高频词优势
            )
            self._vectorizer.fit(_TFIDF_CORPUS)
            self._enabled = True
            logger.info("TF-IDF 提取器初始化成功")
        except ImportError:
            logger.warning("scikit-learn 未安装，TF-IDF 提取器将禁用")
        except Exception as exc:
            logger.warning(f"TF-IDF 提取器初始化失败: {exc}")

    def refit(self, corpus: list[str]) -> None:
        """用 DB 语料库重新拟合 TF-IDF 向量器，将内置语料与 DB 语料合并后拟合。"""
        if not self._enabled or not corpus:
            return
        try:
            combined = _TFIDF_CORPUS + corpus
            self._vectorizer.fit(combined)
            logger.info(f"TF-IDF 向量器已用 {len(corpus)} 条DB语料重新拟合（共 {len(combined)} 条）")
        except Exception as exc:
            logger.warning(f"TF-IDF refit 失败: {exc}")

    def extract(self, text: str, event_id: str, top_n: int = 10) -> list[ExtractedTag]:
        """按 TF-IDF 权重降序取前 top_n（默认10）个关键词，与论文算法3-2保持一致。"""
        if not self._enabled:
            return []
        try:
            tfidf_vec = self._vectorizer.transform([text])
            feature_names = self._vectorizer.get_feature_names_out()
            scores = tfidf_vec.toarray()[0]

            max_score = scores.max()
            if max_score == 0:
                return []

            # 按 TF-IDF 权重降序取前 top_n 个词（论文算法3-2第11行）
            top_indices = scores.argsort()[::-1][:top_n]
            high_score: dict[str, float] = {
                feature_names[i]: float(scores[i])
                for i in top_indices
                if scores[i] > 0
            }

            # 同时加入 jieba 全分词结果（可能含领域词未出现在语料库中）
            all_words: set[str] = {w for w in jieba.cut(text) if len(w) >= 2}
            candidates = set(high_score.keys()) | all_words

            tags: list[ExtractedTag] = []
            seen_codes: set[str] = set()
            aux_span, has_generic_transformer = _transformer_mentions(text)

            all_dicts = [
                (DEVICE_TYPE_DICT, "device_type"),
                (MANUFACTURER_DICT, "manufacturer"),
                (FAULT_TYPE_DICT, "fault_type"),
                (KEYWORD_DICT, "keyword"),
            ]
            for word in candidates:
                for d, category in all_dicts:
                    if word in d:
                        code = d[word]
                        if code in seen_codes:
                            continue
                        if category == "device_type":
                            if code == "AUX_TRANSFORMER" and word in _AUX_TRANSFORMER_ALIASES and word != aux_span:
                                continue
                            if word == "变压器" and not has_generic_transformer:
                                continue
                            if _component_used_as_location(word, code, text):
                                continue
                        if category == "fault_type" and code in DIRECT_FAULT_CODES and not _has_reported_fault(text, word, code):
                            continue
                        seen_codes.add(code)
                        raw_score = high_score.get(word, 0.05)
                        # 置信度映射到 [0.50, 0.85] 区间
                        confidence = min(0.50 + raw_score / max_score * 0.35, 0.85)
                        tags.append(ExtractedTag(
                            code=code, name=word, category=category,
                            confidence=confidence, source="tfidf", span=word,
                        ))
                        break   # 一词只匹配一类

            return tags
        except Exception as exc:
            logger.warning(f"[{event_id}] TF-IDF 提取异常: {exc}")
            return []


# ============================================================
# 3. LLM 提取器（Claude API）  ← 论文第3.3.2节深层语义提取
# ============================================================

SYSTEM_PROMPT = """\
你是一个电厂设备事件信息标签提取专家。
从给定的事件文本中，精确提取以下类别的标签，并以 JSON 格式返回。

标签类别：
- device_type: 设备类型（汽轮机/发电机/励磁系统/变压器/锅炉/给水泵等）
- manufacturer: 设备厂家（东方汽轮机/哈电集团/南瑞继保等）
- model: 设备型号（如 N660-24.2/566/566）
- fault_type: 故障/异常类型（振动异常/温度高/泄漏/效率下降等）
- component: 具体部件（高压缸/轴承/轴封/隔板/热电偶等）
- symptom: 现象描述（效率从X下降至Y/温度超X℃等）
- action: 处置措施（降负荷/联系厂家/安排检修/切换备用等）
- keyword: 重要技术关键词
- kks: KKS设备编码

返回格式（仅返回 JSON，不要任何其他文字）：
{
  "tags": [
    {"code": "TAG_CODE", "name": "中文名称", "category": "类别", "confidence": 0.95, "span": "触发文本片段"}
  ]
}

注意：
1. confidence 为 0~1 的浮点数，代表提取置信度
2. code 统一使用大写下划线格式
3. 只提取事件文本中明确出现的信息，不要推断
"""


class LLMExtractor:
    def __init__(
        self,
        api_url: str = "https://api.anthropic.com/v1/messages",
        model: str = "claude-haiku-4-5-20251001",
        max_tokens: int = 1000,
        timeout: float = 30.0,
    ):
        self.api_url = api_url
        self.model = model
        self.max_tokens = max_tokens
        self.timeout = timeout
        # [BUG-4 修复] 从环境变量读取 API Key
        self.api_key = os.getenv("ANTHROPIC_API_KEY", "")

    async def extract(self, text: str) -> tuple[list[ExtractedTag], dict]:
        if not self.api_key:
            raise ValueError("ANTHROPIC_API_KEY 环境变量未设置，LLM 提取将跳过")

        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": SYSTEM_PROMPT,
            "messages": [
                {"role": "user", "content": f"请提取以下事件文本的标签：\n\n{text}"}
            ],
        }

        import httpx

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                self.api_url,
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": self.api_key,           # [BUG-4 修复] 加入认证头
                    "anthropic-version": "2023-06-01",   # [BUG-4 修复] 必须字段
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        raw_text = data["content"][0]["text"].strip()
        raw_text = re.sub(r"^```json\s*|\s*```$", "", raw_text, flags=re.MULTILINE)

        parsed = json.loads(raw_text)
        tags = [
            ExtractedTag(
                code=t["code"],
                name=t["name"],
                category=t["category"],
                confidence=float(t.get("confidence", 0.9)),
                source="llm",
                span=t.get("span"),
            )
            for t in parsed.get("tags", [])
        ]
        return tags, data


# ============================================================
# 4. 标签融合引擎（三路融合：规则 + TF-IDF + LLM）
# ============================================================

class TagFusionEngine:
    """
    将规则提取、TF-IDF 提取、LLM 提取三路结果融合。
    相同标签叠加置信度，不同来源的权重：规则=0.4，TF-IDF=0.5，LLM=0.6。
    一般标签的保留阈值为 0.5。带有直接证据的故障标签和经确认的设备词保留原融合权重并传给下游。
    """

    def fuse(
        self,
        rule_tags: list[ExtractedTag],
        llm_tags: list[ExtractedTag],
        tfidf_tags: Optional[list[ExtractedTag]] = None,
        rule_weight: float = 0.4,
        tfidf_weight: float = 0.5,
        llm_weight: float = 0.6,
    ) -> list[ExtractedTag]:
        merged: dict[tuple, ExtractedTag] = {}
        direct_faults = {
            tag.code for tag in rule_tags
            if tag.category == "fault_type" and tag.code in DIRECT_FAULT_CODES
        }
        direct_devices = {
            tag.code for tag in rule_tags if tag.category == "device_type"
            and (_DIRECT_DEVICE_ALIASES.get(tag.span or "") == tag.code
                 or (tag.code == "INSTRUMENT" and _INSTRUMENT_EVIDENCE.fullmatch(tag.span or "")))
        }

        def _merge_in(tags: list[ExtractedTag], weight: float, src: str) -> None:
            for tag in tags:
                key = (tag.code, tag.category)
                if key not in merged:
                    entry = ExtractedTag(**asdict(tag))
                    entry.confidence = tag.confidence * weight
                    entry.source = src
                    merged[key] = entry
                else:
                    merged[key].confidence = min(
                        merged[key].confidence + tag.confidence * weight, 1.0
                    )
                    merged[key].source = "merged"

        _merge_in(rule_tags, rule_weight, "rule")
        _merge_in(tfidf_tags or [], tfidf_weight, "tfidf")
        _merge_in(llm_tags, llm_weight, "llm")

        return sorted(
            [
                tag for tag in merged.values()
                if tag.confidence >= 0.5
                or (tag.category == "fault_type" and tag.code in direct_faults)
                or (tag.category == "device_type" and tag.code in direct_devices)
            ],
            key=lambda t: t.confidence,
            reverse=True,
        )


# ============================================================
# 5. 数据库持久化
# ============================================================

