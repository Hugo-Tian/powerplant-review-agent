"""Pydantic I/O models and shared constants for the FastAPI application."""
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.priority import normalize_order
from core.profile_builder import ACTION_WEIGHTS

UnitScore = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Identifier = Annotated[str, Field(min_length=1, max_length=200)]
ActionType = Literal[tuple(ACTION_WEIGHTS)]

PROFILE_TTL = timedelta(hours=1)
SIMILAR_GAP = 0.15  # 相似工单人工修正分与本条分数相差超过此值才提示重点审核
BEHAVIOR_WINDOW_DAYS = 30


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OrderInput(InputModel):
    event_id: Identifier
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(default="", max_length=20000)
    level: Literal["普通", "高", "紧急"] | None = None
    defect_status: Literal["present", "absent", "unknown"] = "unknown"
    legacy_level: str | None = None

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy(cls, value):
        return normalize_order(value) if isinstance(value, dict) else value

    unit_no: str | None = None
    device_type_name: str | None = None
    manufacturer_name: str | None = None
    model_code: str | None = None
    kks_code: str | None = None
    event_type: str | None = None


class ProfileInput(InputModel):
    user_id: Identifier
    role: str = ""
    responsible_units: list[str] = Field(default_factory=list)
    device_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    mfr_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    fault_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    keyword_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    personal_tags: list[str] = Field(default_factory=list)


class Weights(InputModel):
    device_type: UnitScore = 0.35
    behavior: UnitScore = 0.30
    role: UnitScore = 0.20
    manufacturer: UnitScore = 0.15

    @model_validator(mode="after")
    def normalized(self):
        if abs(sum(self.model_dump().values()) - 1) > 1e-6:
            raise ValueError("四项权重之和必须为 1")
        return self


class PredictRequest(InputModel):
    order: OrderInput
    profile: ProfileInput | None = Field(default=None, description="显式画像；首次出现的用户会自动登记，画像中的兴趣作为基础值")
    user_id: Identifier | None = Field(default=None, description="不传 profile 时，使用该用户由行为数据计算出的画像")
    weights: Weights | None = Field(default=None, description="不传则使用当前生效权重（默认或经人工批准的学习结果）")

    @model_validator(mode="after")
    def one_profile_source(self):
        if (self.profile is None) == (self.user_id is None):
            raise ValueError("profile 与 user_id 必须且只能提供一个")
        return self


class Prediction(BaseModel):
    prediction_id: str
    predicted_at: datetime
    event_id: str
    user_id: str
    score: UnitScore
    breakdown: dict[str, UnitScore]
    push_reasons: list[str]
    push_type: Literal["emergency", "personal", "device_group"]
    tags: list[dict]
    inference_mode: str
    effective_level: str | None = Field(default=None, description="处理优先级：普通/高/紧急；正常或待确认不属于优先级")
    defect_review: dict | None = None
    priority_review: dict | None = None
    display_result: str = "待确认"
    analysis: dict | None = Field(default=None, description="大模型工单理解结果：状态、等级复核、新词候选、被拦截的输出")
    triage: dict | None = Field(default=None, description="是否需要重点人工审核及原因（灰区分数、大模型与规则分歧、相似工单曾被修改等）")
    similar: list[dict] = Field(default_factory=list, description="相似历史工单（本地文本+标签相似度）及其人工审核结论")
    model_version: str
    confidence: float | None = Field(description="未校准，当前始终为 null；score 不是正确概率")
    confidence_note: str


class FeedbackInput(InputModel):
    action: Literal["confirm", "correct"]
    reviewer: Identifier = Field(description="本地演示中手工填写，非登录认证身份")
    comment: str = Field(default="", max_length=2000)
    corrected_score: UnitScore | None = None
    corrected_push_type: Literal["emergency", "personal", "device_group"] | None = None

    @model_validator(mode="after")
    def check_correction(self):
        changed = self.corrected_score is not None or self.corrected_push_type is not None
        if self.action == "confirm" and changed:
            raise ValueError("确认操作不能同时提交修正值")
        if self.action == "correct" and (not changed or not self.comment):
            raise ValueError("修改操作需要至少一个修正值和修改理由")
        return self


class FeedbackRecord(FeedbackInput):
    feedback_id: str
    prediction_id: str
    created_at: datetime


class FeedbackWeightUpdate(BaseModel):
    status: Literal["updated", "unchanged", "not_applicable"]
    role: str | None
    weights: Weights
    samples: int


class FeedbackResponse(FeedbackRecord):
    weight_update: FeedbackWeightUpdate


class EffectiveResult(BaseModel):
    score: UnitScore
    push_type: Literal["emergency", "personal", "device_group"]
    source: Literal["model", "human"]
    review_status: Literal["pending", "confirm", "correct"]


class HistoryEntry(BaseModel):
    order: OrderInput
    profile: ProfileInput
    weights: Weights
    result: Prediction
    feedback: list[FeedbackRecord] = Field(default_factory=list)


class OrderRecord(BaseModel):
    order: OrderInput
    latest_prediction: Prediction
    history: list[HistoryEntry]
    latest_feedback: FeedbackRecord | None
    effective_result: EffectiveResult
    agent_review: dict | None = Field(default=None, description="审核助手对最新预测的最近一次建议（摘要）")


class OrdersResponse(BaseModel):
    items: list[OrderRecord]
    total: int
    offset: int
    limit: int
    storage: Literal["sqlite"] = "sqlite"


class UserInput(InputModel):
    name: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=200)
    responsible_units: list[str] = Field(default_factory=list)
    device_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    mfr_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    fault_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)
    keyword_interests: dict[Identifier, UnitScore] = Field(default_factory=dict)


class UserCreate(UserInput):
    user_id: Identifier


class UserRecord(UserCreate):
    created_at: datetime
    updated_at: datetime


class TagRef(InputModel):
    code: Identifier
    category: Literal["device_type", "manufacturer", "fault_type", "keyword"] | None = None


class BehaviorInput(InputModel):
    user_id: Identifier
    action_type: ActionType
    event_id: Identifier | None = Field(default=None, description="关联工单；未传 tags 时自动取该工单最近一次预测的标签")
    query_content: str | None = Field(default=None, max_length=2000)
    stay_sec: float | None = Field(default=None, ge=0, le=86400)
    tags: list[TagRef] | None = None
    occurred_at: datetime | None = Field(default=None, description="默认为当前时间")


class BehaviorRecord(BaseModel):
    behavior_id: str
    user_id: str
    action_type: str
    event_id: str | None
    query_content: str | None
    stay_sec: float | None
    tags: list[TagRef]
    occurred_at: datetime
    created_at: datetime


class ProfileResponse(BaseModel):
    profile: ProfileInput
    behavior_count: int = Field(description=f"参与计算的近 {BEHAVIOR_WINDOW_DAYS} 天行为条数")
    computed_at: datetime
    cached: bool


class PushRunInput(InputModel):
    user_id: Identifier | None = Field(default=None, description="为空则为全部用户计算")
    threshold: UnitScore = Field(default=0.0, description="仅用于统计高于阈值的工单数，不过滤保存")


class PushRunUserSummary(BaseModel):
    user_id: str
    scored: int
    saved: int
    unchanged: int
    above_threshold: int


class PushRunResponse(BaseModel):
    users: list[PushRunUserSummary]
    orders: int
    started_at: datetime
    finished_at: datetime


class WeightsApply(InputModel):
    weights: Weights
    reviewer: Identifier
    note: str = Field(default="", max_length=500)
    role: str | None = Field(default=None, max_length=200, description="指定岗位则只对该岗位生效；不填为全局权重")


class ProfileAdjustment(InputModel):
    user_id: Identifier
    bucket: Literal["device_interests", "mfr_interests", "fault_interests", "keyword_interests"]
    code: Identifier
    suggested: UnitScore


class ProfileAdjustmentsApply(InputModel):
    items: list[ProfileAdjustment] = Field(min_length=1, max_length=100)
    reviewer: Identifier


class TermReview(InputModel):
    category: Literal["device_type", "manufacturer", "fault_type", "keyword"]
    status: Literal["accepted", "rejected", "pending"]
    reviewer: Identifier
    code: Identifier | None = Field(default=None, description="接受时必填：映射到的标签代码，可用已有代码（作为同义词）或新代码")


class AgentBatchInput(InputModel):
    user_id: Identifier
    limit: int = Field(default=5, ge=1, le=30, description="最多调查多少条待确认的重点审核工单")


class EmergencyConfirmInput(InputModel):
    additional_user_ids: list[Identifier] = Field(default_factory=list, max_length=200,
                                                  description="确认紧急时勾选补发的在册专工，已预警人员自动去重")
    run_id: str | None = Field(default=None, min_length=1, max_length=100, description="当前显示的待确认审核记录 ID")
    confirmed: bool = Field(description="true：确认是紧急事件，按规程推送本机组各专业；false：不是紧急")
    reviewer: str = Field(min_length=1, max_length=200)
    comment: str = Field(default="", max_length=500)


class ShiftReviewInput(InputModel):
    event_ids: list[Identifier] | None = Field(default=None, max_length=60, description="本班次的工单；不填则取最近录入的 limit 条")
    limit: int = Field(default=20, ge=2, le=60)


class DispatchBatchInput(InputModel):
    limit: int = Field(default=5, ge=1, le=30, description="最多按岗位调查多少条工单")


class DispatchReviewInput(InputModel):
    understanding: dict | None = Field(default=None, description="可选的 v5 工单理解结果；所有非空引文必须逐字出现在已保存工单原文中")


class MultiAgentReviewInput(InputModel):
    mode: Literal["multi_tiered", "multi_full", "primary_verified"] = Field(
        default="multi_tiered",
        description="multi_tiered 按风险分流，multi_full 使用岗位专家，primary_verified 使用整单主审和独立安全校验。",
    )
    understanding: dict | None = Field(default=None, description="可选的 v5 工单理解结果")


class TermCandidate(BaseModel):
    term: str
    category: str
    hits: int = Field(description="出现在多少条不同工单中")
    example_span: str
    last_event_id: str
    first_seen: datetime
    last_seen: datetime
    status: Literal["pending", "accepted", "rejected"]


class AsyncTaskRecord(BaseModel):
    task_id: str
    kind: str
    target: str
    status: Literal["pending", "running", "completed", "failed"]
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: Any = None
    error: str | None = None
