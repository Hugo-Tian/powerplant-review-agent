"""User management, behavior collection, profile rebuild, and roster routes."""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from api.context import AppContext, utc_iso
from api.schemas import (
    BehaviorInput,
    BehaviorRecord,
    ProfileResponse,
    UserCreate,
    UserInput,
    UserRecord,
)


def build_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/roster", tags=["用户与画像"],
                summary="虚构电厂人员名单：专工、检修人员（技能、等级、班次、在手任务）、值班人员与排班")
    def get_roster():
        from core.consult import roster
        return roster()

    @router.get("/users", response_model=list[UserRecord], tags=["用户与画像"], summary="用户列表")
    def users():
        return ctx.store.list_users()

    @router.post("/users", response_model=UserRecord, tags=["用户与画像"],
                 summary="登记用户；已存在则原样返回，不覆盖")
    def create_user(body: UserCreate):
        return ctx.store.upsert_user(body.model_dump(mode="json"), overwrite=False)

    @router.put("/users/{user_id}", response_model=UserRecord, tags=["用户与画像"],
                summary="创建或更新用户岗位、负责机组和基础兴趣（画像缓存随之失效）")
    def put_user(user_id: str, body: UserInput):
        return ctx.store.upsert_user(dict(body.model_dump(mode="json"), user_id=user_id))

    @router.get("/users/{user_id}", response_model=UserRecord, tags=["用户与画像"])
    def get_user(user_id: str):
        return ctx.require_user(user_id)

    @router.post("/behaviors", response_model=BehaviorRecord, status_code=201, tags=["行为采集"],
                 summary="上报一次用户行为（查询/查看详情/下载/点赞等），画像缓存随之失效")
    def behaviors(body: BehaviorInput):
        data = body.model_dump(mode="json", exclude_none=True)
        data["occurred_at"] = utc_iso(body.occurred_at)
        try:
            return ctx.store.add_behavior(data)
        except KeyError:
            raise HTTPException(status_code=404, detail="用户不存在") from None

    @router.get("/users/{user_id}/behaviors", response_model=list[BehaviorRecord], tags=["行为采集"],
                summary="查询用户近 N 天行为，按时间倒序")
    def user_behaviors(
        user_id: str,
        days: Annotated[int, Query(ge=1, le=365)] = 30,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ):
        ctx.require_user(user_id)
        return ctx.store.list_behaviors(user_id, days=days, limit=limit)

    @router.get("/users/{user_id}/profile", response_model=ProfileResponse, tags=["用户与画像"],
                summary="获取画像：1 小时内且无新行为时返回缓存，否则重新计算")
    def profile(user_id: str):
        return ctx.current_profile(user_id)

    @router.post("/users/{user_id}/profile/rebuild", response_model=ProfileResponse, tags=["用户与画像"],
                 summary="立即按行为数据重算画像")
    def rebuild(user_id: str):
        return ctx.current_profile(user_id, force=True)

    return router
