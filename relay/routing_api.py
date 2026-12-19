"""Owner routes for task classification and routing profiles."""
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import effort, profiles, routing

KIND = Literal["docs", "tests", "bugfix", "review", "refactor", "feature", "investigate", "ops"]
TIER = Literal["low", "medium", "high", "xhigh", "max"]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefer: list[str] = Field(default_factory=list, max_length=8)
    models: dict[str, str] = Field(default_factory=dict)
    min_effort: TIER | None = None
    max_effort: TIER | None = None


class Preview(BaseModel):
    """Enough of a task envelope to classify and route it without submitting anything."""
    model_config = ConfigDict(extra="forbid")
    project: str = Field(default="", max_length=64)
    objective: str = Field(min_length=1, max_length=2000)
    kind: KIND | None = None
    effort: TIER | Literal["auto"] | None = None
    classification: Literal["standard", "restricted", "local_only"] = "standard"
    allowed_adapters: list[str] = Field(default_factory=list, max_length=8)
    allowed_actions: list[str] = Field(default_factory=lambda: ["read_inputs", "edit_sandbox", "return_patch"])
    inputs: list[str] = Field(default_factory=list, max_length=64)
    required_tools: list[str] = Field(default_factory=list, max_length=16)
    max_attempts: int = Field(default=2, ge=1, le=10)
    max_cost_usd: float = Field(default=1.0, ge=0, le=1000, allow_inf_nan=False)


def install_routing(app, store, owner):
    @app.get("/v1/routing/profiles", dependencies=owner)
    def list_profiles():
        with store._transaction() as db:
            return {"kinds": list(effort.KINDS), "tiers": list(effort.TIERS), "profiles": profiles.load(db)}

    @app.put("/v1/routing/profiles/{kind}", dependencies=owner)
    def put_profile(kind: str, body: Profile):
        with store._transaction() as db:
            try:
                return profiles.save(db, kind, body.model_dump())
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @app.delete("/v1/routing/profiles/{kind}", dependencies=owner)
    def reset_profile(kind: str):
        if kind not in effort.KINDS:
            raise HTTPException(404, "Unknown kind")
        with store._transaction() as db:
            profiles.reset(db, kind)
            return profiles.load(db)[kind]

    @app.post("/v1/routing/classify", dependencies=owner)
    def classify(body: Preview):
        """Classify a draft and show which pair would get it now. Submits nothing, reserves nothing."""
        task = body.model_dump(exclude_none=True)
        task["limits"] = {"max_attempts": task.pop("max_attempts"), "max_cost_usd": task.pop("max_cost_usd")}
        with store._transaction() as db:
            loaded = profiles.load(db)
            result = {"routing": routing.routing_note(task, None, loaded)}
            if body.project and body.allowed_adapters:
                pairs, why = routing.evaluate(task, store._fleet(db), store._limits(db), store._now(), loaded)
                result["pairs"] = [{
                    "worker_id": w["worker_id"], "adapter": e["adapter"],
                    "model": (loaded.get(result["routing"]["kind"], {}).get("models") or {}).get(e["adapter"]),
                } for w, e in pairs]
                if not pairs:
                    result["reason"] = why
            return result


def install_fleet(app, store, owner):
    @app.get("/v1/fleet", dependencies=owner)
    def fleet():
        """Every worker's last heartbeat with liveness, plus active adapter limits: the Agents view."""
        with store._transaction() as db:
            now = store._now()
            workers = [{
                "worker_id": hb["worker_id"], "live": now - received < routing.HEARTBEAT_TTL,
                "last_heartbeat": routing.iso(received), "os": hb.get("os"), "sandbox": hb.get("sandbox"),
                "slots": hb.get("slots"), "tools": hb.get("tools", []), "projects": hb.get("projects", []),
                "adapters": [{k: a.get(k) for k in ("adapter", "version", "account_alias", "egress", "state")}
                             for a in hb.get("adapters", [])],
            } for hb, received in store._fleet(db)]
            mock = routing.MOCK_WORKER
            workers.append({"worker_id": mock["worker_id"], "live": True, "last_heartbeat": None, "os": None,
                            "sandbox": "none", "slots": None, "tools": mock["tools"], "projects": mock["projects"],
                            "adapters": [dict(a, version="built-in", account_alias="mock") for a in mock["adapters"]],
                            "builtin": True})
        limits = store.limits()  # its own transaction: the store lock is not re-entrant
        return {"workers": sorted(workers, key=lambda w: w["worker_id"]), "limits": limits}
