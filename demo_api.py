"""Standalone local demo API. Run: python -m uvicorn demo_api:app --port 8000."""
from contextlib import asynccontextmanager
import importlib.util
import os
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from api.auth import AuthConfig
from api.context import AppContext, MemoIndex as _MemoIndex, utc_iso  # noqa: F401
from api.routers import agents as agents_router
from api.routers import learning as learning_router
from api.routers import orders as orders_router
from api.routers import users as users_router
from api.routers import wind as wind_router
from api.schemas import (  # noqa: F401 - re-exported for backward compatibility
    ActionType,
    AgentBatchInput,
    AsyncTaskRecord,
    BEHAVIOR_WINDOW_DAYS,
    BehaviorInput,
    BehaviorRecord,
    DispatchBatchInput,
    DispatchReviewInput,
    EffectiveResult,
    EmergencyConfirmInput,
    FeedbackInput,
    FeedbackRecord,
    FeedbackResponse,
    FeedbackWeightUpdate,
    HistoryEntry,
    Identifier,
    InputModel,
    OrderInput,
    OrderRecord,
    OrdersResponse,
    PROFILE_TTL,
    PredictRequest,
    Prediction,
    ProfileAdjustment,
    ProfileAdjustmentsApply,
    ProfileInput,
    ProfileResponse,
    PushRunInput,
    PushRunResponse,
    PushRunUserSummary,
    SIMILAR_GAP,
    ShiftReviewInput,
    TagRef,
    TermCandidate,
    TermReview,
    UnitScore,
    UserCreate,
    UserInput,
    UserRecord,
    Weights,
    WeightsApply,
)
from api.tasks import TaskManager
from core.inference import PushPredictor
from core.knowledge import rule_synonyms
from core.llm import LLMConfig, OrderAnalyzer, PushExplainer, add_term
from core.priority14b import Priority14BAnalyzer
from core.r4_extractor import R4Extractor
from core.sqlite_store import SQLiteOrderStore


def resolve_agent_engine(requested: str | None, *, injected_client: bool = False) -> str:
    """'openjiuwen_team' | 'openjiuwen' | 'builtin'. Auto (empty) prefers openJiuwen when the package is installed.

    'openjiuwen_team' is the three-agent HandoffTeam (理解 → 调查 → 复核); 'openjiuwen' is the single
    ReActAgent. Tests inject a mock httpx client that only the built-in engine can use, so auto mode
    falls back to builtin in that case."""
    req = (requested if requested is not None else os.getenv("AGENT_ENGINE", "")).strip().lower()
    req = {"team": "openjiuwen_team"}.get(req, req)
    has_jw = importlib.util.find_spec("openjiuwen") is not None
    if req == "builtin" or (not req and injected_client):
        return "builtin"
    if req in ("openjiuwen", "openjiuwen_team") and not has_jw:
        raise RuntimeError(f"AGENT_ENGINE={req} 但未安装 openjiuwen（需要 Python 3.11-3.13，运行 setup_openjiuwen.bat）")
    if req in ("openjiuwen", "openjiuwen_team"):
        return req
    return "openjiuwen" if has_jw else "builtin"


def create_app(
    db_path: str | Path | None = None,
    *,
    llm_config: LLMConfig | None = None,
    llm_client=None,
    agent_engine: str | None = None,
    r4_extractor=None,
    priority_analyzer=None,
    auth_config: AuthConfig | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = SQLiteOrderStore(
            db_path or os.getenv("DEMO_DB_PATH", str(Path(__file__).resolve().parent / "data/demo.sqlite3"))
        )
        app.state.analyzer = OrderAnalyzer(
            llm_config or LLMConfig.from_env(),
            client=llm_client,
            cache_get=app.state.store.llm_cache_get,
            cache_set=app.state.store.llm_cache_set,
        )
        extractor = r4_extractor or R4Extractor.from_env()
        local_priority = priority_analyzer or Priority14BAnalyzer.from_env()
        app.state.predictor = PushPredictor(
            analyzer=app.state.analyzer,
            r4_extractor=extractor,
            priority_analyzer=local_priority,
        )
        app.state.explainer = PushExplainer(app.state.analyzer)
        app.state.similarity = (None, None)
        app.state.agent_engine = resolve_agent_engine(agent_engine, injected_client=llm_client is not None)
        app.state.auth_config = auth_config or AuthConfig.from_env()
        app.state.tasks = TaskManager()
        for name, code in rule_synonyms():  # 设备—部件知识库中无歧义的叫法（作者审定）
            add_term(name, "device_type", code)
        for t in app.state.store.custom_terms():
            add_term(t["term"], t["category"], t["code"])
        try:
            yield
        finally:
            app.state.tasks.shutdown()

    app = FastAPI(
        title="电厂工单智能推送 · 本地演示 API",
        description="规则 + TF-IDF + 用户画像加权评分。使用本地 SQLite 保存工单、推送、反馈、用户行为与画像。"
        "匹配分不代表预测正确概率，confidence 返回 null。",
        version="1.2.0",
        lifespan=lifespan,
    )
    ctx = AppContext(app)
    router = APIRouter()
    router.include_router(orders_router.build_router(ctx))
    router.include_router(users_router.build_router(ctx))
    router.include_router(learning_router.build_router(ctx))
    router.include_router(agents_router.build_router(ctx))
    router.include_router(wind_router.build_router(ctx))

    app.include_router(router)
    app.include_router(router, prefix="/api", include_in_schema=False)

    dist = Path(__file__).resolve().parent / "frontend-vue" / "dist"
    if (dist / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="vue-assets")

        @app.get("/", include_in_schema=False)
        def frontend():
            return FileResponse(dist / "index.html")

    return app


app = create_app()
