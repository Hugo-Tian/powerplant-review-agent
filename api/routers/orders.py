"""Order prediction, batch push, similarity, explanation, and human feedback routes."""
from datetime import datetime, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query

from api.context import AppContext, MemoIndex
from api.schemas import (
    FeedbackInput,
    FeedbackResponse,
    OrdersResponse,
    PredictRequest,
    Prediction,
    PushRunInput,
    PushRunResponse,
    PushRunUserSummary,
    Weights,
)
from core.inference import UserProfile, WorkOrder


def build_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/orders/{event_id}/similar", tags=["相似工单"],
                summary="按文本与标签相似度查找相似历史工单，附各自的人工审核结论")
    def similar(event_id: str, k: Annotated[int, Query(ge=1, le=20)] = 5, user_id: str | None = None):
        order = ctx.find_order(event_id)
        tags = ctx.store.latest_tags_by_event().get(event_id, set())
        return ctx.find_similar(order, tags, k, user_id=user_id)

    @router.post("/predictions/{prediction_id}/explain", tags=["相似工单"],
                 summary="让大模型基于评分明细和相似工单写一段推送解读（不改变分数，结果缓存）")
    def explain(prediction_id: str):
        saved = ctx.store.get_prediction(prediction_id)
        if saved is None:
            raise HTTPException(status_code=404, detail="推送结果不存在")
        request, result = saved["request"], saved["result"]
        similar_items = result.get("similar")
        if similar_items is None:
            similar_items = ctx.find_similar(
                request["order"], [t["code"] for t in result["tags"]], user_id=result["user_id"]
            )
        return ctx.explainer.explain(request["order"], request["profile"], result, similar_items)

    @router.post("/predict", response_model=Prediction, tags=["推理"],
                 summary="计算单条工单的个性化推送结果，并保存历史")
    def predict(body: PredictRequest):
        if body.profile is not None:
            profile = body.profile.model_dump(mode="json")
            ctx.store.upsert_user({k: v for k, v in profile.items() if k != "personal_tags"}, overwrite=False)
        else:
            profile = ctx.current_profile(body.user_id)["profile"]
        weights = body.weights.model_dump() if body.weights else ctx.current_weights(profile.get("role"))
        return ctx.run_prediction(body.order.model_dump(mode="json"), profile, weights)

    @router.post("/push/run", response_model=PushRunResponse, tags=["推理"],
                 summary="重算画像，并用最新画像对全部已保存工单重新评分；结果未变化的不新增历史")
    def push_run(body: PushRunInput = PushRunInput()):
        started = datetime.now(timezone.utc)
        targets = [ctx.require_user(body.user_id)] if body.user_id else ctx.store.list_users()
        orders = ctx.store.all_orders()
        index = MemoIndex(ctx.similarity_index())
        extracted = {}
        summaries = []
        for user in targets:
            uid = user["user_id"]
            profile = ctx.current_profile(uid, force=True)["profile"]
            weights = ctx.current_weights(profile.get("role"))
            latest = ctx.store.latest_results_for(uid)
            preloaded = (
                index,
                ctx.store.feedback_summary(None, user_id=uid),
                ctx.store.feedback_summary(None, exclude_user=uid),
            )
            saved = unchanged = above = 0
            batch = []
            for order in orders:
                result = ctx.predictor.predict(
                    WorkOrder(**order), UserProfile(**profile), weights=weights, extract_cache=extracted
                )
                above += result["score"] >= body.threshold
                last = latest.get(order["event_id"])
                if last and all(
                    last.get(k) == result.get(k) for k in ("score", "push_type", "breakdown", "push_reasons", "triage")
                ):
                    unchanged += 1
                    continue
                prediction = Prediction(
                    **ctx.enrich(order, result, preloaded),
                    prediction_id=str(uuid4()),
                    predicted_at=datetime.now(timezone.utc),
                )
                batch.append((dict(order=order, profile=profile, weights=weights), prediction.model_dump(mode="json")))
                ctx.remember_tags(order["event_id"], result["tags"])
                saved += 1
            ctx.store.save_many(batch)
            summaries.append(
                PushRunUserSummary(
                    user_id=user["user_id"],
                    scored=len(orders),
                    saved=saved,
                    unchanged=unchanged,
                    above_threshold=above,
                )
            )
        return PushRunResponse(
            users=summaries, orders=len(orders), started_at=started, finished_at=datetime.now(timezone.utc)
        )

    @router.get("/orders", response_model=OrdersResponse, tags=["工单"],
                summary="查看已预测工单及推送历史，按最近预测时间倒序")
    def orders(
        user_id: str | None = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ):
        return ctx.store.list(user_id, offset, limit)

    @router.post("/predictions/{prediction_id}/feedback", response_model=FeedbackResponse,
                 status_code=201, tags=["人工反馈"], summary="记录人工反馈并校准岗位四维权重")
    def feedback(prediction_id: str, body: FeedbackInput):
        try:
            return ctx.store.feedback(
                prediction_id, body.model_dump(mode="json"), weight_defaults=Weights().model_dump()
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="推送结果不存在") from None

    return router
