"""Owner routes for phase 5 operator controls: policies, assignment, pause, stop and costs."""
from datetime import datetime
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import budgets, control, modes, policies, routing

SLUG = r"^[a-z0-9][a-z0-9._-]{0,63}$"
ACTIONS = Literal["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch", "propose_handoff", "review_patch"]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(pattern=SLUG)
    allowed_adapters: list[str] = Field(min_length=1)
    classifications: list[Literal["standard", "restricted", "local_only"]] = Field(min_length=1)
    allowed_actions: list[ACTIONS] = Field(min_length=1)
    max_cost_usd: float = Field(ge=0, allow_inf_nan=False)
    expires_at: str

    @field_validator("allowed_adapters")
    @classmethod
    def slugs(cls, value):
        import re
        if not all(re.fullmatch(SLUG, item) for item in value):
            raise ValueError("adapters must be slugs")
        return value

    @field_validator("expires_at")
    @classmethod
    def timestamp(cls, value):
        try:
            if datetime.fromisoformat(value.upper().replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            raise ValueError("expires_at must be an ISO 8601 timestamp with a timezone") from None
        return value


class PolicyDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(min_length=1)
    decision: Literal["approve", "revoke"]


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(min_length=1)
    adapter: str = Field(min_length=1)
    digest: str = Field(min_length=1)


class Pause(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


class Stop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(min_length=1)


def install_operator(app, store, owner):
    def dash():
        return app.state.dashboard  # set once the app is assembled, see relay.api.create_app

    @app.post("/v1/policies", dependencies=owner)
    def create_policy(body: Policy):
        return policies.create(store, body.model_dump())

    @app.get("/v1/policies", dependencies=owner)
    def list_policies():
        return policies.listing(store)

    @app.post("/v1/policies/{policy_id}/decisions", dependencies=owner)
    def decide_policy(policy_id: str, body: PolicyDecision):
        result = policies.decide(store, policy_id, body.digest, body.decision)
        dash().sync()
        return result

    @app.post("/v1/tasks/{task_id}/assign", dependencies=owner)
    def assign(task_id: str, body: Assignment, request: Request):
        dash().before_decision(request, task_id, "approve")  # assigning is an approval: restricted needs a passkey
        result = modes.assign(store, task_id, body.digest, body.worker_id, body.adapter,
                              request.state.member["member_id"])
        dash().after_decision(task_id, body.digest, "approve")
        return result

    @app.post("/v1/control/pause", dependencies=owner)
    def pause(body: Pause):
        with store._transaction() as db:
            return control.set_paused(db, body.paused, store._now())

    @app.get("/v1/control", dependencies=owner)
    def state():
        with store._transaction() as db:
            return control.state(db)

    @app.post("/v1/tasks/{task_id}/stop", dependencies=owner)
    def stop(task_id: str, body: Stop):
        result = control.stop_task(store, task_id, body.digest)
        if result["status"] == "cancelled":
            dash().after_decision(task_id, body.digest, "cancel")
        return result

    @app.get("/v1/costs", dependencies=owner)
    def costs(group_by: str = "task", since: str | None = None):
        if group_by not in budgets.GROUPS:
            raise HTTPException(422, f"group_by must be one of {', '.join(budgets.GROUPS)}")
        try:
            start = routing.epoch(since) if since else 0.0
        except ValueError:
            raise HTTPException(422, "since must be an ISO 8601 timestamp") from None
        with store._transaction() as db:
            return budgets.costs(db, group_by, start)
