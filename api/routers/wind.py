"""Dedicated namespace and database for the wind migration demo."""
import re
from threading import Lock
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, model_validator

from api.auth import require_roles
from api.schemas import EmergencyConfirmInput, InputModel
from core.sqlite_store import SQLiteOrderStore
from core.wind_demo import DEVICES, ROSTER, SAMPLES, UNITS, review


class WindOrder(InputModel):
    unit_no: str
    content: str = Field(min_length=1, max_length=800)
    level: Literal["普通", "高", "紧急"] = "普通"

    @model_validator(mode="after")
    def check_unit(self):
        if self.unit_no not in UNITS:
            raise ValueError("请选择风场名册内的风机")
        for number in re.findall(r"(?:WT-\s*(\d+)|(\d+)\s*号风机)", self.content, re.I):
            if "WT-" + (number[0] or number[1]) != self.unit_no:
                raise ValueError("原文风机编号与所选编号不一致，请核对")
        return self


def build_router(ctx):
    router = APIRouter(prefix="/wind", tags=["风电迁移演示"])
    lock = Lock()

    def database():
        # Lazy setup. A thermal-only session must not create an extra database.
        with lock:
            source = ctx.store.path
            path = source.with_name(source.name + ".wind.sqlite3")
            if not hasattr(ctx.app.state, "wind_store") or ctx.app.state.wind_store.path != path:
                ctx.app.state.wind_store = SQLiteOrderStore(path)
            return ctx.app.state.wind_store

    @router.get("")
    def board():
        store = database()
        recent = store.latest_dispatch_runs(limit=50)
        seen = {r["event_id"] for r in recent}
        older = [r for r in store.pending_reviews() if r["event_id"] not in seen]
        return {"roster": ROSTER, "units": UNITS, "devices": DEVICES,
                "samples": SAMPLES, "runs": recent + older}

    @router.post("/reviews")
    def dispatch(body: WindOrder):
        event_id = "WIND-" + uuid4().hex
        order = dict(body.model_dump(), event_id=event_id)
        return database().save_dispatch_run(event_id, review(order))

    @router.post("/reviews/{event_id}/confirm", dependencies=[Depends(require_roles("duty", "admin"))])
    def confirm(event_id: str, body: EmergencyConfirmInput):
        from core.agent_dispatch import confirm_emergency

        store = database()
        run = store.latest_dispatch_run(event_id)
        if not run:
            raise HTTPException(404, "未找到风电工单")
        if run["run_id"] != body.run_id or run["suspected_emergency"]["status"] != "pending":
            raise HTTPException(409, "预警已处理或版本过期，请刷新")
        extra = set(body.additional_user_ids)
        if extra and (not body.confirmed or extra - {p["user_id"] for p in ROSTER}):
            raise HTTPException(422, "仅确认紧急时可补发给风电在册专工")
        result = confirm_emergency(run, run["order"], ROSTER, confirmed=body.confirmed,
                                   reviewer=body.reviewer, comment=body.comment)
        result["suspected_emergency"]["additional_user_ids"] = sorted(extra)
        result["requires_human"] = not result["matches"]
        saved = store.save_dispatch_run(event_id, result, resolve_run_id=body.run_id)
        if saved is None:
            raise HTTPException(409, "预警已由其他值班人员处理，请刷新")
        return saved

    return router
