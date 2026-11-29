"""Weight learning, profile adjustment, vocabulary/terms, metrics, and LLM status routes."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from api.auth import require_roles
from api.context import AppContext
from api.schemas import (
    ProfileAdjustmentsApply,
    TermCandidate,
    TermReview,
    Weights,
    WeightsApply,
)
from core.learning import before_after, feedback_metrics, fit_weights, profile_suggestions, rebase
from core.llm import VOCAB, add_term, remove_term, review_feedback
from core.priority14b import MODEL as PRIORITY_MODEL


def build_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/learning/weights", tags=["反馈学习"], summary="当前生效的四维权重及修改历史")
    def get_weights(role: str | None = None):
        role_w, role_updated = ctx.store.get_setting(ctx.weights_key(role)) if role else (None, None)
        global_w, global_updated = ctx.store.get_setting("weights")
        source = "role" if role_w else "learned" if global_w else "default"
        return {
            "weights": ctx.current_weights(role),
            "source": source,
            "role": role,
            "updated_at": role_updated or global_updated,
            "global": global_w or Weights().model_dump(),
            "default": Weights().model_dump(),
            "history": ctx.store.setting_history(ctx.weights_key(role)) if role else ctx.store.setting_history("weights"),
        }

    @router.post("/learning/weights/suggest", tags=["反馈学习"],
                 summary="用人工审核结果拟合四维权重（只返回建议，不生效）；指定岗位则只用该岗位的审核记录")
    def suggest_weights(role: str | None = None):
        samples = rebase(ctx.store.reviewed_samples(), ctx.store.latest_results())
        if role:
            samples = [x for x in samples if x["profile"].get("role") == role]
        return dict(fit_weights(samples, ctx.current_weights(role)), role=role)

    @router.put("/learning/weights", tags=["反馈学习"],
                dependencies=[Depends(require_roles("duty", "admin"))],
                summary="人工批准并应用一组权重；之后的预测与重新推送使用它")
    def apply_weights(body: WeightsApply):
        ctx.store.set_setting(ctx.weights_key(body.role), body.weights.model_dump(), body.reviewer, body.note)
        return get_weights(body.role)

    @router.delete("/learning/weights", tags=["反馈学习"],
                   dependencies=[Depends(require_roles("duty", "admin"))],
                   summary="恢复默认权重；指定 role 时让该岗位改回使用全局权重")
    def reset_weights(reviewer: Annotated[str, Query(min_length=1, max_length=200)], role: str | None = None):
        ctx.store.set_setting(ctx.weights_key(role), None, reviewer, "岗位改回使用全局权重" if role else "恢复默认权重")
        return get_weights(role)

    @router.post("/learning/profile-suggestions", tags=["反馈学习"],
                 summary="根据反复出现的人工修改，建议调整用户基础兴趣；启用大模型时附带修改理由复盘")
    def suggest_profiles(user_id: str | None = None):
        samples = ctx.store.reviewed_samples(user_id)
        suggestions = profile_suggestions(samples)
        corrections = [
            dict(
                feedback_id=s["feedback"]["feedback_id"],
                role=s["profile"].get("role", ""),
                title=s["order"]["title"],
                model_score=s["result"]["score"],
                corrected_score=s["feedback"]["corrected_score"],
                comment=s["feedback"]["comment"],
            )
            for s in samples
            if s["feedback"]["action"] == "correct"
        ]
        return {
            "suggestions": suggestions,
            "corrections": len(corrections),
            "review": review_feedback(ctx.analyzer, corrections, suggestions),
        }

    @router.post("/learning/profile-suggestions/apply", tags=["反馈学习"],
                 dependencies=[Depends(require_roles("duty", "admin"))],
                 summary="人工批准后，把选中的建议写入用户基础兴趣（画像缓存随之失效）")
    def apply_profiles(body: ProfileAdjustmentsApply):
        changed = []
        for item in body.items:
            user = ctx.require_user(item.user_id)
            interests = dict(user[item.bucket])
            before = interests.get(item.code, 0.0)
            if item.suggested == 0:
                interests.pop(item.code, None)
            else:
                interests[item.code] = item.suggested
            user[item.bucket] = interests
            ctx.store.upsert_user(user)
            changed.append(
                dict(user_id=item.user_id, bucket=item.bucket, code=item.code, before=before, after=item.suggested)
            )
        ctx.store.set_setting("last_profile_adjustment", changed, body.reviewer, f"调整 {len(changed)} 项兴趣")
        return {"changed": changed}

    @router.get("/metrics/feedback", tags=["反馈学习"], summary="模型分数与人工判断的一致程度（只统计有人工反馈的推送）")
    def metrics(user_id: str | None = None, push_threshold: Annotated[float, Query(ge=0, le=1)] = 0.5):
        samples = ctx.store.reviewed_samples(user_id)
        return dict(
            feedback_metrics(samples, push_threshold),
            before_after=before_after(samples, ctx.store.latest_results(), push_threshold),
        )

    @router.patch("/terms/candidates/{term}", response_model=list[TermCandidate], tags=["大模型"],
                  dependencies=[Depends(require_roles("duty", "admin"))],
                  summary="审核词表外新词；接受后立即加入规则词典，并参与之后的提取")
    def review_term(term: str, body: TermReview):
        if body.status == "accepted":
            if not body.code:
                raise HTTPException(status_code=422, detail="接受新词时必须指定标签代码")
            existing = VOCAB[body.category]
            if body.code not in existing and not body.code.replace("_", "").isalnum():
                raise HTTPException(status_code=422, detail="标签代码只能包含字母、数字和下划线")
        try:
            ctx.store.review_term(term, body.category, body.status, body.reviewer, body.code.upper() if body.code else None)
        except KeyError:
            raise HTTPException(status_code=404, detail="候选新词不存在") from None
        if body.status == "accepted":
            add_term(term, body.category, body.code.upper())
        else:
            remove_term(term, body.category)
        return ctx.store.list_term_candidates()

    @router.get("/vocabulary", tags=["大模型"], summary="当前标签词表（类别 → 代码 → 同义词）")
    def vocabulary():
        return VOCAB

    @router.get("/llm/status", tags=["大模型"], summary="大模型是否启用、服务商、模型、本地判级状态和缓存条数（不返回密钥）")
    def llm_status():
        local_priority = ctx.predictor.priority_analyzer
        r4 = ctx.predictor.r4_extractor
        return dict(
            ctx.analyzer.config.public(),
            enabled=ctx.analyzer.enabled,
            cached_results=ctx.store.llm_cache_count(),
            agent_engine=ctx.agent_engine,
            priority_model=getattr(local_priority, "model", PRIORITY_MODEL) if local_priority else None,
            priority_mode="review_only" if local_priority else None,
            r4_model=getattr(r4, "model", None) if r4 else None,
            auth=ctx.app.state.auth_config.public(),
        )

    @router.get("/llm/local-health", tags=["大模型"], summary="探测本地微调模型服务（14B 判级 / R4 抽取）连通性")
    def llm_local_health():
        local_priority = ctx.predictor.priority_analyzer
        r4 = ctx.predictor.r4_extractor
        return {
            "priority_14b": local_priority.health_check() if local_priority and hasattr(local_priority, "health_check") else {"configured": False},
            "r4_extractor": r4.health_check() if r4 and hasattr(r4, "health_check") else {"configured": False},
        }

    @router.get("/terms/candidates", response_model=list[TermCandidate], tags=["大模型"],
                summary="大模型发现的词表外新词，供人工决定是否加入词典（不参与评分）")
    def term_candidates(status: Literal["pending", "accepted", "rejected"] | None = None):
        return ctx.store.list_term_candidates(status)

    return router
