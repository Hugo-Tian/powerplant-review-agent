"""Agent review, urgency, role dispatch, consultation, shift supervisor, and async task routes."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from api.auth import require_roles
from api.review_stream import stream_review
from core.review_events import current_sink
from api.context import AppContext
from api.schemas import (
    AgentBatchInput,
    AsyncTaskRecord,
    DispatchBatchInput,
    DispatchReviewInput,
    EmergencyConfirmInput,
    MultiAgentReviewInput,
    ShiftReviewInput,
)
from core.agent import ReviewAgent, ReviewToolbox
from core.similar import order_text


def build_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    def run_agent(prediction_id: str) -> dict:
        saved = ctx.store.get_prediction(prediction_id)
        if saved is None:
            raise HTTPException(status_code=404, detail="推送结果不存在")
        analyzer = ctx.analyzer
        if not analyzer.enabled:
            return {"status": "disabled", "steps": [], "note": "未配置大模型，审核助手不可用。"}
        result = saved["result"]
        toolbox = ReviewToolbox(
            ctx.store,
            user_id=result["user_id"],
            prediction=result,
            request=saved["request"],
            find_similar=lambda o, t, k: ctx.find_similar(o, t, k, user_id=result["user_id"]),
            current_profile=ctx.current_profile,
        )
        if ctx.agent_engine == "openjiuwen_team":
            from core.agent_team import TeamReviewAgent
            out = TeamReviewAgent(analyzer.config).run(toolbox)
        elif ctx.agent_engine == "openjiuwen":
            from core.agent_openjiuwen import JiuwenReviewAgent
            out = JiuwenReviewAgent(analyzer.config).run(toolbox)
        else:
            out = ReviewAgent(analyzer.client, analyzer.config.model).run(toolbox) | {"engine": "builtin"}
        return ctx.store.save_agent_run(prediction_id, result["user_id"], result["event_id"], out)

    def run_urgency(event_id: str) -> dict:
        order = ctx.find_order(event_id)
        if (off := ctx.agent_unavailable("紧急程度判断")):
            return off
        from core.agent_urgency import UrgencyAgent, UrgencyToolbox
        prediction = next(iter(ctx.store.latest_for_event(event_id).values()), None)
        tags = [t["code"] for t in (prediction or {}).get("tags", [])]
        box = UrgencyToolbox(
            order=order,
            prediction=prediction,
            unit_orders=ctx.store.all_orders,
            tags_by_event=ctx.store.latest_tags_by_event,
            similar=lambda k: ctx.similarity_index().query(order_text(order), tags, exclude=event_id, k=k),
        )
        return ctx.store.save_urgency_run(event_id, UrgencyAgent(ctx.analyzer.config).run(box))

    def include_pending(run: dict) -> dict:
        pending = ctx.store.pending_reviews(run["event_id"])
        if pending and pending[0]["run_id"] != run["run_id"]:
            return {**run, "pending_review": pending[0], "requires_human": True}
        return run

    def run_dispatch(event_id: str, *, understanding: dict | None = None) -> dict:
        from core.agent_orchestrator import dispatch_prediction
        order = ctx.find_order(event_id)
        latest, users = ctx.dispatch_users(event_id)
        prediction = ctx.apply_understanding(order, dispatch_prediction(latest.values(), order), understanding)
        defect = ((prediction or {}).get("defect_review") or {}).get("status", order.get("defect_status"))
        if defect != "absent" and (off := ctx.agent_unavailable("工单审核")):
            return off
        from core.agent_dispatch import OrderReviewAgent
        tags = [t["code"] for t in (prediction or {}).get("tags", [])]
        out = OrderReviewAgent(ctx.analyzer.config).run(
            order,
            prediction,
            users,
            similar=lambda k: ctx.similarity_index().query(order_text(order), tags, exclude=event_id, k=k),
            feedback_rows=ctx.store.feedback_rows,
            unit_orders=ctx.store.all_orders,
            tags_by_event=ctx.store.latest_tags_by_event,
        )
        return include_pending(ctx.store.save_dispatch_run(event_id, out))

    def run_consult(event_id: str) -> dict:
        order = ctx.find_order(event_id)
        if (off := ctx.agent_unavailable("多专业会诊")):
            return off
        from core.agent_consult import ConsultAgent
        prediction = next(iter(ctx.store.latest_for_event(event_id).values()), None)
        out = ConsultAgent(ctx.analyzer.config).run(order, prediction)
        return ctx.store.save_consult_run(event_id, out)

    def run_shift(body: ShiftReviewInput) -> dict:
        if (off := ctx.agent_unavailable("值班长")):
            return off
        orders = ctx.store.all_orders()
        if body.event_ids:
            by_id = {o["event_id"]: o for o in orders}
            missing = [e for e in body.event_ids if e not in by_id]
            if missing:
                raise HTTPException(status_code=404, detail=f"工单不存在：{'、'.join(missing)}")
            shift = [by_id[e] for e in body.event_ids]
        else:
            shift = orders[-body.limit:]
        from core.agent_shift import ShiftSupervisorAgent, ShiftToolbox
        latest = ctx.store.latest_results()
        tags, levels = {}, {}
        for (_, e), r in latest.items():
            tags.setdefault(e, r["tags"])
            levels.setdefault(e, r.get("effective_level"))
        all_tags = ctx.store.latest_tags_by_event()

        def history(unit, code, exclude):
            return [
                o
                for o in orders
                if o.get("unit_no") == unit and o["event_id"] not in exclude and code in all_tags.get(o["event_id"], set())
            ]

        box = ShiftToolbox(orders=shift, tags=tags, review_levels=levels, history=history)
        return ctx.store.save_shift_run(ShiftSupervisorAgent(ctx.analyzer.config).run(box))

    # ── 单条推送审核助手 ──────────────────────────────────────────────────
    @router.post("/predictions/{prediction_id}/agent-review", tags=["审核助手"],
                 summary="让审核助手自主调查这条推送并给出建议（不修改分数，过程留痕）")
    def agent_review(prediction_id: str):
        return run_agent(prediction_id)

    @router.get("/predictions/{prediction_id}/agent-review", tags=["审核助手"], summary="读取最近一次调查记录")
    def get_agent_review(prediction_id: str):
        run = ctx.store.latest_agent_run(prediction_id)
        if run is None:
            raise HTTPException(status_code=404, detail="这条推送还没有调查记录")
        return run

    @router.post("/agent/review-focus", tags=["审核助手"],
                 summary="让审核助手依次预审该用户待确认的重点审核工单（跳过已调查过的）")
    def agent_review_focus(body: AgentBatchInput):
        ctx.require_user(body.user_id)
        if not ctx.analyzer.enabled:
            return {"status": "disabled", "reviewed": []}
        rows = ctx.store.list(body.user_id, 0, 10000)["items"]
        todo = [
            r
            for r in rows
            if r["effective_result"]["review_status"] == "pending"
            and (r["latest_prediction"].get("triage") or {}).get("needs_review")
            and not r.get("agent_review")
        ]
        out = []
        for r in todo[: body.limit]:
            run = run_agent(r["latest_prediction"]["prediction_id"])
            out.append(
                {
                    k: run.get(k)
                    for k in ("status", "recommendation", "recommendation_label", "suggested_score",
                              "confidence", "tool_calls", "duration_ms")
                }
                | {
                    "event_id": r["order"]["event_id"],
                    "title": r["order"]["title"],
                    "model_score": r["latest_prediction"]["score"],
                }
            )
        return {"status": "ok", "reviewed": out, "remaining": max(0, len(todo) - len(out))}

    # ── 紧急程度 ──────────────────────────────────────────────────────────
    @router.post("/orders/{event_id}/urgency", tags=["审核助手"],
                 summary="紧急程度智能体判断这条工单的实际等级（只能维持或上调，上调须引用原文；不修改分数）")
    def urgency_review(event_id: str):
        return run_urgency(event_id)

    @router.get("/orders/{event_id}/urgency", tags=["审核助手"], summary="读取最近一次紧急程度判断")
    def get_urgency(event_id: str):
        run = ctx.store.latest_urgency_run(event_id)
        if run is None:
            raise HTTPException(status_code=404, detail="这条工单还没有紧急程度判断")
        return run

    @router.post("/urgency/scan", tags=["审核助手"],
                 summary="对还没判断过紧急程度的工单依次判断（演示中手动触发；正式部署时在新工单进入时自动触发）")
    def urgency_scan(body: DispatchBatchInput = DispatchBatchInput()):
        done = ctx.store.urgency_events()
        todo = [o["event_id"] for o in ctx.store.all_orders() if o["event_id"] not in done]
        out = []
        for e in todo[: body.limit]:
            run = run_urgency(e)
            out.append(
                {k: run.get(k) for k in ("status", "level", "filed_level", "raised", "duration_ms")} | {"event_id": e}
            )
        return {"status": "ok", "reviewed": out, "remaining": max(0, len(todo) - len(out))}

    # ── 整单审核与岗位派发 ────────────────────────────────────────────────
    @router.post("/orders/{event_id}/dispatch-review", tags=["审核助手"],
                 summary="由一个智能体复核整张工单的紧急程度及全部在册岗位的接收范围")
    def dispatch_review(event_id: str, body: DispatchReviewInput | None = None):
        return run_dispatch(event_id, understanding=body.understanding if body else None)

    def run_multi_agent(event_id: str, *, mode: str = "multi_tiered", understanding: dict | None = None,
                        events: list | None = None) -> dict:
        from core.agent_orchestrator import MultiAgentDispatchOrchestrator, classify_lane, dispatch_prediction, rule_only
        order = ctx.find_order(event_id)
        latest, users = ctx.dispatch_users(event_id)
        prediction = ctx.apply_understanding(order, dispatch_prediction(latest.values(), order), understanding)
        defect = ((prediction or {}).get("defect_review") or {}).get("status", order.get("defect_status"))
        lane_info = classify_lane(order, prediction, users)
        lane = lane_info["lane"]
        publish = current_sink()
        if publish:
            publish("lane", **lane_info)
        needs_llm = not rule_only(mode, lane, defect)
        if needs_llm and (off := ctx.agent_unavailable("多智能体协作审核")):
            return off
        tags = [t["code"] for t in (prediction or {}).get("tags", [])]
        early_id = None

        def persist_alert(handoff):
            nonlocal early_id
            early_id = ctx.store.save_dispatch_run(event_id, handoff)["run_id"]
            if publish:
                publish("escalation", lane="red", reasons=handoff["orchestration"]["lane_reasons"])

        out = MultiAgentDispatchOrchestrator(ctx.analyzer.config, mode=mode).run(
            order,
            prediction,
            users,
            similar=lambda k: ctx.similarity_index().query(order_text(order), tags, exclude=event_id, k=k),
            feedback_rows=ctx.store.feedback_rows,
            unit_orders=ctx.store.all_orders,
            tags_by_event=ctx.store.latest_tags_by_event,
            on_escalation=persist_alert,
        )
        if events is not None:
            out["review_events"] = list(events)
            analyses = [p["analysis"] for p in latest.values() if p.get("analysis")]
            # Retain the actual initial pass, not the last member's cache hit.
            initial = next((a for a in analyses if not a.get("cached")), analyses[0] if analyses else {})
            out["intake"] = {k: initial[k] for k in ("status", "model", "usage", "duration_ms", "cached") if k in initial}
        saved = ctx.store.save_dispatch_run(event_id, out, replace_pending_id=early_id)
        return include_pending(saved or ctx.store.latest_dispatch_run(event_id))

    @router.post("/orders/{event_id}/multi-agent-review", tags=["审核助手"],
                 summary="工单协作审核，可选择分层、全量岗位专家或整单主审加独立校验")
    def multi_agent_review(event_id: str, body: MultiAgentReviewInput | None = None, stream: bool = False):
        cfg = body or MultiAgentReviewInput()
        if stream:
            return stream_review(lambda events: run_multi_agent(
                event_id, mode=cfg.mode, understanding=cfg.understanding, events=events))
        return run_multi_agent(event_id, mode=cfg.mode, understanding=cfg.understanding)

    @router.post("/orders/{event_id}/emergency-confirm", tags=["审核助手"],
                 dependencies=[Depends(require_roles("duty", "admin"))],
                 summary="值班人员确认或否定“疑似紧急”：确认后按规程推送本机组各专业（只由代码重算，不调用大模型）")
    def emergency_confirm(event_id: str, body: EmergencyConfirmInput):
        pending = ctx.store.pending_reviews(event_id)
        if not pending:
            if ctx.store.latest_dispatch_run(event_id) is None:
                raise HTTPException(status_code=404, detail="这条工单还没有审核记录")
            raise HTTPException(status_code=409, detail="这条工单没有待确认的疑似紧急")
        run = pending[0]
        if body.run_id is not None and body.run_id != run["run_id"]:
            raise HTTPException(status_code=409, detail="待确认记录已更新，请刷新后核对")
        from core.agent_dispatch import confirm_emergency
        _, users = ctx.dispatch_users(event_id)
        additional = set(body.additional_user_ids)
        if additional and (not body.confirmed or not body.run_id or additional - {u["user_id"] for u in users}):
            raise HTTPException(status_code=422, detail="补发需确认当前紧急记录，并选择在册专工")
        out = confirm_emergency(
            run, ctx.find_order(event_id), users, confirmed=body.confirmed, reviewer=body.reviewer, comment=body.comment
        )
        out["suspected_emergency"]["additional_user_ids"] = sorted(additional)
        saved = ctx.store.save_dispatch_run(event_id, out, resolve_run_id=run["run_id"])
        if saved is None:
            raise HTTPException(status_code=409, detail="这条工单已处理或更新，请刷新后核对")
        return saved

    @router.get("/orders/{event_id}/dispatch-review", tags=["审核助手"], summary="读取最近一次工单审核")
    def get_dispatch_review(event_id: str):
        run = ctx.store.latest_dispatch_run(event_id)
        if run is None:
            raise HTTPException(status_code=404, detail="这条工单还没有审核记录")
        return include_pending(run)

    @router.post("/dispatch/review-focus", tags=["审核助手"],
                 summary="对标为重点且尚无审核记录的工单，逐单复核风险与接收范围")
    def dispatch_review_focus(body: DispatchBatchInput = DispatchBatchInput()):
        offline, todo = ctx.dispatch_queues()
        if not ctx.analyzer.enabled:
            todo = offline
        out = []
        for e in todo[: body.limit]:
            run = run_dispatch(e)
            out.append(
                {k: run.get(k) for k in ("status", "push_count", "duration_ms", "tool_calls")}
                | {"event_id": e, "missed": len(run.get("missed") or []), "extra": len(run.get("extra") or [])}
            )
        return {"status": "ok", "reviewed": out, "remaining": max(0, len(todo) - len(out))}

    @router.get("/dispatch/overview", tags=["审核助手"],
                summary="查询待确认风险、紧急快速通道、漏推或多推发现和待审核工单数")
    def dispatch_overview():
        orders = {o["event_id"]: o for o in ctx.store.all_orders()}
        user_list = ctx.store.list_users()
        names = {u["user_id"]: u.get("name") or u["user_id"] for u in user_list}
        roles = {u["user_id"]: u["role"] for u in user_list}
        units_map = {u["user_id"]: u.get("responsible_units") or [] for u in user_list}
        person = lambda uid: {"user_id": uid, "name": names.get(uid, uid), "role": roles.get(uid), "responsible_units": units_map.get(uid, [])}  # noqa: E731
        head = lambda run: {  # noqa: E731
            "event_id": run["event_id"],
            "title": orders.get(run["event_id"], {}).get("title", run["event_id"]),
            "unit_no": orders.get(run["event_id"], {}).get("unit_no"),
            "filed_level": run.get("filed_level"),
            "level": run.get("level"),
            "created_at": run.get("created_at"),
        }
        active = ctx.store.pending_reviews()
        active_ids = {run["event_id"] for run in active}
        runs = ctx.store.latest_dispatch_runs()
        suspected, decided, fast, findings = [], [], [], []
        order_dispatches = {}
        for run in active + [r for r in runs if r["event_id"] not in active_ids
                             and (r.get("suspected_emergency") or {}).get("status") != "pending"]:
            sus, urg = run.get("suspected_emergency") or {}, run.get("urgency") or {}
            eid = run["event_id"]
            if eid not in order_dispatches:
                orch = run.get("orchestration") or {}
                people_rows = run.get("people") or []
                order_dispatches[eid] = {
                    "run_id": run.get("run_id"),
                    "mode": orch.get("mode") or ("single" if run.get("engine") == "openjiuwen_order" else run.get("engine")),
                    "lane": orch.get("lane"),
                    "escalated_from": orch.get("escalated_from"),
                    "joint_status": orch.get("joint_status"),
                    "delivery": run.get("delivery"),
                    "level": run.get("level"),
                    "filed_level": run.get("filed_level"),
                    "urgency_level": urg.get("level"),
                    "push_count": run.get("push_count", 0),
                    "needs_human_count": len(run.get("needs_human") or []),
                    "pending_emergency": sus.get("status") == "pending",
                    "emergency_status": sus.get("status"),
                    "critic_triggered": bool(orch.get("critic_triggered")),
                    "recipients": [
                        {
                            "user_id": p["user_id"],
                            "name": p.get("name") or names.get(p["user_id"], p["user_id"]),
                            "role": p.get("role") or roles.get(p["user_id"]),
                            "responsible_units": units_map.get(p["user_id"], []),
                            "decision": p.get("decision"),
                            "decision_label": p.get("decision_label"),
                            "should_push": bool(p.get("push") or p.get("should_push") or p.get("decision") in ("must", "reference")),
                            "pending_emergency": bool(p.get("pending_emergency")),
                            "by_policy": bool(p.get("by_policy")),
                        }
                        for p in people_rows
                    ],
                }
            if sus.get("status") == "pending":
                suspected.append(
                    head(run)
                    | {
                        "run_id": run["run_id"],
                        "review_level": run.get("review_level"),
                        "urgency_level": urg.get("level"),
                        "urgency_span": urg.get("level_span"),
                        "urgency_reason": urg.get("reason"),
                        "by_roles": sus.get("by_roles") or [],
                        "by_states": sus.get("by_states") or [],
                        "duty_evidence": sus.get("duty_evidence"),
                        "local_priority_suggestion": sus.get("local_priority_suggestion"),
                        "would_notify": [person(u) for u in sus.get("would_notify") or []],
                        "notified": [person(u) for u in (run.get("delivery") or {}).get("recipient_ids", [])],
                        "additional_candidates": [person(u) for u in names if roles.get(u)
                                                  and u not in (run.get("delivery") or {}).get("recipient_ids", [])],
                    }
                )
            elif sus.get("status") in ("confirmed", "rejected"):
                decided.append(
                    head(run) | {"status": sus["status"], "reviewer": sus.get("reviewer"), "comment": sus.get("comment")}
                )
            if (run.get("fast_path") or {}).get("triggered"):
                fast.append(
                    head(run)
                    | {
                        "people": [person(u) for u in run["fast_path"]["people"]],
                        "source": "duty_confirmed" if sus.get("status") == "confirmed" else "level_review",
                    }
                )
            if run.get("missed") or run.get("extra"):
                findings.append(
                    head(run)
                    | {
                        "missed": [person(p["user_id"]) for p in run["missed"]],
                        "extra": [person(p["user_id"]) for p in run["extra"]],
                    }
                )
        offline, todo = ctx.dispatch_queues()
        return {
            "emergency_inbox": {eid: {**entry, "title": orders.get(eid, {}).get("title", eid),
                                     "content": orders.get(eid, {}).get("content", "")}
                                for eid, entry in ctx.store.emergency_inbox().items()},
            "suspected": suspected,
            "decided": decided[:20],
            "fast_path": fast[:20],
            "findings": findings[:30],
            "order_dispatches": order_dispatches,
            "todo": len(todo),
            "offline_todo": len(offline),
            "dispatched": len(runs),
        }

    # ── 多专业会诊 & 值班长 ──────────────────────────────────────────────
    @router.post("/orders/{event_id}/consult", tags=["审核助手"],
                 summary="多专业会诊：接单 → 机务 / 电气 / 热控专家独立诊断 →（有分歧时）交叉质询 → 原因排序 → 安全措施 → 派工建议")
    def consult_order(event_id: str):
        return run_consult(event_id)

    @router.get("/orders/{event_id}/consult", tags=["审核助手"], summary="读取最近一次多专业会诊")
    def get_consult(event_id: str):
        run = ctx.store.latest_consult_run(event_id)
        if run is None:
            raise HTTPException(status_code=404, detail="这条工单还没有会诊")
        return run

    @router.post("/shift/review", tags=["审核助手"],
                 summary="值班长智能体：把一个班次的工单放在一起看，找出同机组同设备接连出问题、重复录入等（只给建议）")
    def shift_review(body: ShiftReviewInput = ShiftReviewInput()):
        return run_shift(body)

    @router.get("/shift/latest", tags=["审核助手"], summary="读取最近一次值班长报告")
    def shift_latest():
        run = ctx.store.latest_shift_run()
        if run is None:
            raise HTTPException(status_code=404, detail="还没有值班长报告")
        return run

    @router.get("/agent/stats", tags=["审核助手"], summary="审核助手调查次数与建议分布")
    def agent_stats(user_id: str | None = None):
        return ctx.store.agent_run_stats(user_id)

    # ── 异步任务（避免长耗时 Agent 阻塞 HTTP 请求） ──────────────────────
    @router.post("/tasks/dispatch-review/{event_id}", response_model=AsyncTaskRecord, status_code=202,
                 tags=["异步任务"], summary="异步提交整单审核与岗位派发任务，立即返回 task_id")
    def submit_dispatch_task(event_id: str, body: DispatchReviewInput | None = None):
        order = ctx.find_order(event_id)
        understanding = body.understanding if body else None
        if understanding is not None:
            latest = ctx.store.latest_for_event(event_id)
            ctx.apply_understanding(order, next(iter(latest.values()), None), understanding)
        return ctx.tasks.submit("dispatch_review", event_id, lambda: run_dispatch(event_id, understanding=understanding))

    @router.post("/tasks/multi-agent-review/{event_id}", response_model=AsyncTaskRecord, status_code=202,
                 tags=["异步任务"], summary="异步提交分层多智能体协作审核任务，立即返回 task_id")
    def submit_multi_agent_task(event_id: str, body: MultiAgentReviewInput | None = None):
        order = ctx.find_order(event_id)
        cfg = body or MultiAgentReviewInput()
        if cfg.understanding is not None:
            latest = ctx.store.latest_for_event(event_id)
            ctx.apply_understanding(order, next(iter(latest.values()), None), cfg.understanding)
        return ctx.tasks.submit(
            "multi_agent_review",
            event_id,
            lambda: run_multi_agent(event_id, mode=cfg.mode, understanding=cfg.understanding),
        )

    @router.post("/tasks/consult/{event_id}", response_model=AsyncTaskRecord, status_code=202,
                 tags=["异步任务"], summary="异步提交多专业会诊任务，立即返回 task_id")
    def submit_consult_task(event_id: str):
        ctx.find_order(event_id)
        return ctx.tasks.submit("consult", event_id, lambda: run_consult(event_id))

    @router.post("/tasks/shift-review", response_model=AsyncTaskRecord, status_code=202,
                 tags=["异步任务"], summary="异步提交值班长交接班巡检任务，立即返回 task_id")
    def submit_shift_task(body: ShiftReviewInput = ShiftReviewInput()):
        target = ",".join(body.event_ids[:3]) if body.event_ids else f"latest:{body.limit}"
        return ctx.tasks.submit("shift_review", target, lambda: run_shift(body))

    @router.get("/tasks/{task_id}", response_model=AsyncTaskRecord, tags=["异步任务"],
                summary="查询单个异步任务的运行状态与结果")
    def get_task(task_id: str):
        record = ctx.tasks.get(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail="异步任务不存在")
        return record

    @router.get("/tasks", response_model=list[AsyncTaskRecord], tags=["异步任务"],
                summary="查看最近提交的异步任务列表")
    def list_tasks(limit: Annotated[int, Query(ge=1, le=200)] = 50):
        return ctx.tasks.list_recent(limit=limit)

    return router
