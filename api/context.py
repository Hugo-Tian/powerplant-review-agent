"""Shared runtime context helpers bound to a FastAPI app instance."""
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import FastAPI, HTTPException

from api.schemas import BEHAVIOR_WINDOW_DAYS, PROFILE_TTL, SIMILAR_GAP, Prediction, Weights
from core.inference import UserProfile, WorkOrder
from core.dispatch_risk import absence_conflict, duty_evidence
from core.profile_builder import build_profile
from core.similar import SimilarityIndex, order_text


class MemoIndex:
    """Similar orders depend on the order (text, tags), not on who is scored: query once per order."""

    def __init__(self, index: SimilarityIndex):
        self.index, self.cache = index, {}

    def query(self, text, tags, *, exclude=None, k=5):
        key = (exclude, frozenset(tags), k)
        if key not in self.cache:
            self.cache[key] = self.index.query(text, tags, exclude=exclude, k=k)
        return self.cache[key]

    def set_tags(self, event_id, tags):
        self.index.set_tags(event_id, tags)


def utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class AppContext:
    """Facade over app.state shared by all APIRouter modules."""

    def __init__(self, app: FastAPI):
        self.app = app

    @property
    def store(self):
        return self.app.state.store

    @property
    def analyzer(self):
        return self.app.state.analyzer

    @property
    def predictor(self):
        return self.app.state.predictor

    @property
    def explainer(self):
        return self.app.state.explainer

    @property
    def agent_engine(self) -> str:
        return self.app.state.agent_engine

    @property
    def tasks(self):
        return self.app.state.tasks

    def require_user(self, user_id: str) -> dict:
        user = self.store.get_user(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        return user

    def current_profile(self, user_id: str, *, force: bool = False) -> dict:
        user = self.require_user(user_id)
        cached = None if force else self.store.cached_profile(user_id)
        if cached and datetime.now(timezone.utc) - datetime.fromisoformat(cached["computed_at"]) < PROFILE_TTL:
            return dict(cached, cached=True)
        behaviors = self.store.list_behaviors(user_id, days=BEHAVIOR_WINDOW_DAYS)
        profile = asdict(build_profile(user, behaviors))
        return dict(self.store.save_profile(profile, len(behaviors)), cached=False)

    def similarity_index(self) -> SimilarityIndex:
        version = self.store.orders_version()
        cached_version, index = self.app.state.similarity
        if index is None or cached_version != version:
            index = SimilarityIndex(self.store.all_orders(), self.store.latest_tags_by_event())
            self.app.state.similarity = (version, index)
        return index

    def remember_tags(self, event_id: str, tags: list[dict]) -> None:
        """A new prediction is the order's latest: keep the cached index's tags in step."""
        index = self.app.state.similarity[1]
        if index is not None:
            index.set_tags(event_id, [t["code"] for t in tags])

    def find_similar(self, order: dict, tag_codes, k: int = 3, user_id: str | None = None, *,
                     preloaded: tuple | None = None) -> list[dict]:
        index, mine, others = preloaded or (self.similarity_index(), None, None)
        found = index.query(order_text(order), tag_codes, exclude=order["event_id"], k=k)
        if preloaded is None:
            ids = [s["event_id"] for s in found]
            mine = self.store.feedback_summary(ids, user_id=user_id)
            others = self.store.feedback_summary(ids, exclude_user=user_id) if user_id else {}
        return [dict(s, human_outcome=mine.get(s["event_id"]), others_outcome=others.get(s["event_id"]))
                for s in found]

    def enrich(self, order: dict, result: dict, preloaded: tuple | None = None) -> dict:
        similar = self.find_similar(order, [t["code"] for t in result["tags"]],
                                    user_id=result["user_id"], preloaded=preloaded)
        result = dict(result, similar=similar)
        corrected = [s for s in similar if s["similarity"] >= 0.5 and s["human_outcome"]
                     and s["human_outcome"]["latest"]["action"] == "correct"
                     and s["human_outcome"]["latest"]["corrected_score"] is not None
                     and abs(s["human_outcome"]["latest"]["corrected_score"] - result["score"]) > SIMILAR_GAP]
        if corrected:
            human = corrected[0]["human_outcome"]["latest"]["corrected_score"]
            triage = dict(result.get("triage") or {"reasons": []})
            triage["reasons"] = list(triage["reasons"]) + [
                f"相似工单 {corrected[0]['event_id']} 曾被人工改为 {human:.2f}，本条模型分 {result['score']:.2f} 仍差距较大"
            ]
            triage["needs_review"] = True
            triage["needs_dispatch_review"] = (result.get("defect_review") or {}).get("status") != "absent"
            result["triage"] = triage
        return result

    @staticmethod
    def weights_key(role: str | None) -> str:
        return f"weights:role:{role}" if role else "weights"

    def current_weights(self, role: str | None = None) -> dict:
        if role:
            stored, _ = self.store.get_setting(self.weights_key(role))
            if stored:
                return stored
        stored, _ = self.store.get_setting("weights")
        return stored or Weights().model_dump()

    def run_prediction(self, order: dict, profile: dict, weights: dict) -> Prediction:
        result = self.predictor.predict(WorkOrder(**order), UserProfile(**profile), weights=weights)
        result = self.enrich(order, result)
        prediction = Prediction(**result, prediction_id=str(uuid4()),
                                predicted_at=datetime.now(timezone.utc))
        self.store.save(dict(order=order, profile=profile, weights=weights),
                        prediction.model_dump(mode="json"))
        self.remember_tags(order["event_id"], result["tags"])
        if prediction.analysis and prediction.analysis.get("new_terms"):
            self.store.add_term_candidates(order["event_id"], prediction.analysis["new_terms"])
        return prediction

    def agent_unavailable(self, what: str) -> dict | None:
        if not self.analyzer.enabled:
            return {"status": "disabled", "note": f"未配置大模型，{what}不可用。"}
        from core.agent_openjiuwen import available
        if not available():
            return {"status": "unavailable", "note": f"{what}需要 openjiuwen（.jiuwen-venv）。"}
        return None

    def find_order(self, event_id: str) -> dict:
        order = next((o for o in self.store.all_orders() if o["event_id"] == event_id), None)
        if order is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        return order

    def dispatch_users(self, event_id: str) -> tuple[dict, list[dict]]:
        latest = self.store.latest_for_event(event_id)
        users = [{"user_id": u["user_id"], "name": u.get("name"), "role": u["role"],
                  "responsible_units": u["responsible_units"],
                  "current_score": (latest.get(u["user_id"]) or {}).get("score"),
                  "currently_pushed": bool(latest.get(u["user_id"]) and latest[u["user_id"]]["score"] >= 0.5)}
                 for u in self.store.list_users() if u.get("role")]
        return latest, users

    def dispatch_queues(self) -> tuple[list[str], list[str]]:
        """Prioritize conflicting no-defect reports, even for old predictions."""
        done = self.store.dispatched_events()
        orders = {o["event_id"]: o for o in self.store.all_orders() if o["event_id"] not in done}
        offline, flagged = set(), set()
        for (_, event_id), result in self.store.latest_results().items():
            if event_id not in orders:
                continue
            triage = result.get("triage") or {}
            if absence_conflict(orders[event_id], result):
                offline.add(event_id)
            elif duty_evidence(orders[event_id]) or triage.get("needs_dispatch_review", triage.get("needs_review")):
                flagged.add(event_id)
        first = [e for e in orders if e in offline]
        return first, first + [e for e in orders if e in flagged and e not in offline]

    @staticmethod
    def apply_understanding(order: dict, prediction: dict | None, understanding: dict | None) -> dict | None:
        if understanding is None:
            return prediction
        text = order.get("title", "") + "\n" + order.get("content", "")
        defect = understanding.get("defect_review")
        priority = understanding.get("priority_review")
        issues = understanding.get("issues", [])
        if not isinstance(defect, dict) or not isinstance(priority, dict) or not isinstance(issues, list):
            raise HTTPException(status_code=422, detail="understanding 必须包含 defect_review、priority_review 和 issues")
        d_status = defect.get("status", "unknown")
        d_evidence = defect.get("evidence", "")
        if d_status not in ("present", "absent", "unknown") or not isinstance(d_evidence, str):
            raise HTTPException(status_code=422, detail="defect_review 格式无效")
        if (d_status != "unknown" and not d_evidence.strip()) or (d_evidence and d_evidence not in text):
            raise HTTPException(status_code=422, detail="defect_review.evidence 必须逐字出现在工单原文中")
        p_level = priority.get("suggested_priority")
        p_evidence = priority.get("evidence", "")
        if not isinstance(p_evidence, str) or (p_evidence and p_evidence not in text):
            raise HTTPException(status_code=422, detail="priority_review.evidence 必须逐字出现在工单原文中")
        if p_level is not None and p_level not in ("普通", "高", "紧急"):
            raise HTTPException(status_code=422, detail="priority_review.suggested_priority 必须是 普通/高/紧急 或 null")
        for issue in issues:
            if not isinstance(issue, dict):
                raise HTTPException(status_code=422, detail="issues 项必须为对象")
            quote = issue.get("evidence", "")
            if not isinstance(quote, str) or (quote and quote not in text):
                raise HTTPException(status_code=422, detail="issues.evidence 必须逐字出现在工单原文中")
        merged = dict(prediction or {})
        merged["defect_review"] = {"status": d_status, "reason": str(defect.get("reason") or ""), "evidence": d_evidence}
        merged["priority_review"] = {"suggested_priority": p_level, "reason": str(priority.get("reason") or ""), "evidence": p_evidence}
        if d_status == "absent":
            merged["effective_level"] = None
        return merged
