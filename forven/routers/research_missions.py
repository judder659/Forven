"""Private mission records and version-checked operator commands."""

from collections.abc import Callable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, ValidationError

from forven.api_security import require_operator_access
from forven.research_missions import commands, coordination, historical, portfolio, queries, retrieval, review_state, reviews
from forven.research_missions import commission, mainnet, research_pilot, research_policy
from forven.research_missions.models import Command, CreateMission, MissionError, State
from forven.research_missions.review_protocol import ResponseCommand, ReviewCommand

router = APIRouter(prefix="/api/research", tags=["research"], dependencies=[Depends(require_operator_access)])
Cursor = Annotated[int, Query(ge=0, le=9_223_372_036_854_775_807)]
PageSize = Annotated[int, Query(ge=1, le=100)]
HistoryQuery = TypeVar("HistoryQuery", retrieval.Page, retrieval.Search, retrieval.Cutoff, historical.Query)


def _respond(operation: Callable[[], dict], *, private: Response | None = None) -> dict:
    cache = {"Cache-Control": "no-store, private"} if private is not None else {}
    if private is not None:
        private.headers.update(cache)
    try:
        return operation()
    except MissionError as exc:
        detail = {"message": str(exc), "current": exc.current} if exc.current is not None else str(exc)
        raise HTTPException(exc.status, detail=detail, headers=cache) from exc


def _history_query(request: Request, schema: type[HistoryQuery], **fields: object) -> HistoryQuery:
    # Scalar query parameters keep the OpenAPI schema usable on the oldest
    # supported FastAPI. A repeated or ignored parameter could widen the page.
    if (set(request.query_params) - fields.keys()
            or len(request.query_params.multi_items()) != len(request.query_params)):
        raise HTTPException(422, "Unknown or repeated history filter.")
    try:
        return schema.model_validate(fields)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid history filter or page.") from exc


@router.get("/findings")
def list_findings(
    request: Request, response: Response, mission_id: str | None = None, cursor: str | None = None,
    limit: int = 10, subject: str | None = None, conclusion: str | None = None, q: str = "", as_of: str | None = None,
) -> dict:
    query = _history_query(request, retrieval.Search, mission_id=mission_id, cursor=cursor, limit=limit,
                           subject=subject, conclusion=conclusion, q=q, as_of=as_of)
    return _respond(lambda: retrieval.search(query), private=response)


@router.get("/findings/preview")
def preview_findings(
    request: Request, response: Response, mission_id: str | None = None, cursor: str | None = None, limit: int = 10,
) -> dict:
    query = _history_query(request, retrieval.Page, mission_id=mission_id, cursor=cursor, limit=limit)
    return _respond(lambda: retrieval.preview(query), private=response)


@router.post("/findings/import")
def import_findings(body: retrieval.SavePreview, response: Response) -> dict:
    return _respond(lambda: retrieval.save(body), private=response)


@router.post("/findings/rebuild")
def rebuild_findings(body: retrieval.EmptyCommand, response: Response) -> dict:
    return _respond(retrieval.rebuild, private=response)


@router.get("/findings/{finding_id}")
def get_finding(finding_id: str, request: Request, response: Response, as_of: str | None = None) -> dict:
    cutoff = _history_query(request, retrieval.Cutoff, as_of=as_of)
    return _respond(lambda: retrieval.detail(finding_id, cutoff), private=response)


@router.get("/findings/{finding_id}/comparison")
def compare_findings(finding_id: str, request: Request, response: Response, as_of: str | None = None) -> dict:
    cutoff = _history_query(request, retrieval.Cutoff, as_of=as_of)
    return _respond(lambda: retrieval.comparison(finding_id, cutoff), private=response)


@router.post("/findings/{finding_id}/correction")
def flag_finding(finding_id: str, body: retrieval.Correction, response: Response) -> dict:
    return _respond(lambda: retrieval.flag(finding_id, body), private=response)


@router.get("/history")
def list_history(
    request: Request, response: Response, cursor: str | None = None, limit: int = 10, as_of: str | None = None,
) -> dict:
    query = _history_query(request, historical.Query, cursor=cursor, limit=limit, as_of=as_of)
    return _respond(lambda: historical.list_history(query), private=response)


@router.get("/history/preview")
def preview_history(
    request: Request, response: Response, cursor: str | None = None, limit: int = 10, as_of: str | None = None,
) -> dict:
    query = _history_query(request, historical.Query, cursor=cursor, limit=limit, as_of=as_of)
    return _respond(lambda: historical.preview(query), private=response)


@router.post("/history/import")
def import_history(body: historical.Save, response: Response) -> dict:
    return _respond(lambda: historical.save(body), private=response)


@router.post("/observations")
def create_observation(body: portfolio.Scan, response: Response) -> dict:
    return _respond(lambda: portfolio.scan(body), private=response)


@router.get("/observations/{observation_id}")
def get_observation(observation_id: str, response: Response) -> dict:
    return _respond(lambda: portfolio.observation(observation_id), private=response)


@router.get("/proposals")
def list_proposals(
    request: Request, response: Response, proposal_id: str | None = None, version: Cursor = 0, cursor: Cursor = 0,
) -> dict:
    if (set(request.query_params) - {"proposal_id", "version", "cursor"}
            or len(request.query_params.multi_items()) != len(request.query_params) or proposal_id == ""):
        raise HTTPException(422, "Invalid proposal filter.")
    return _respond(lambda: portfolio.list_proposals(proposal_id, version=version, cursor=cursor), private=response)


@router.post("/proposals/{proposal_id}/commands")
def decide_proposal(proposal_id: str, body: portfolio.Decision, response: Response) -> dict:
    return _respond(lambda: portfolio.decide(proposal_id, body), private=response)


async def _no_shadow_inputs(request: Request) -> None:
    # The server alone selects events, clock, scope and batch size.
    invalid = HTTPException(422, "Shadow replay takes no parameters.", headers={"Cache-Control": "no-store, private"})
    if request.query_params:
        raise invalid
    async for chunk in request.stream():
        if chunk:
            raise invalid


@router.get("/coordination", dependencies=[Depends(_no_shadow_inputs)])
def shadow_status(response: Response) -> dict:
    return _respond(coordination.status, private=response)


@router.post("/coordination/replay", dependencies=[Depends(_no_shadow_inputs)])
def shadow_replay(response: Response) -> dict:
    return _respond(coordination.replay, private=response)


@router.get("/missions")
def list_missions(state: State | None = None, cursor: Cursor = 0, limit: PageSize = 25) -> dict:
    return _respond(lambda: queries.list_missions(state=state, cursor=cursor or None, limit=limit))


@router.post("/missions")
def create_mission(body: CreateMission) -> dict:
    return _respond(lambda: commands.create(body))


@router.get("/missions/{mission_id}")
def get_mission(mission_id: str) -> dict:
    return _respond(lambda: queries.detail(mission_id))


@router.post("/missions/{mission_id}/commands")
def command_mission(mission_id: str, body: Command) -> dict:
    return _respond(lambda: commands.execute(mission_id, body))


@router.get("/missions/{mission_id}/events")
def mission_events(mission_id: str, cursor: Cursor = 0, limit: PageSize = 50) -> dict:
    return _respond(lambda: queries.events(mission_id, cursor=cursor, limit=limit))


@router.get("/missions/{mission_id}/experiments/{experiment_id}/prior-evidence")
def prior_evidence(mission_id: str, experiment_id: str, request: Request, response: Response) -> dict:
    if request.query_params:
        raise HTTPException(422, "The original declaration fixes the prior evidence scope.")
    return _respond(lambda: retrieval.prior_evidence(mission_id, experiment_id), private=response)


@router.get("/experiments/{experiment_id}")
def get_experiment(experiment_id: str) -> dict:
    return _respond(lambda: queries.experiment(experiment_id))


@router.get("/experiments/{experiment_id}/reviews")
def get_reviews(experiment_id: str) -> dict:
    return _respond(lambda: review_state.detail(experiment_id))


@router.get("/experiments/{experiment_id}/reviews/events")
def review_events(experiment_id: str, cursor: Cursor = 0, limit: PageSize = 20) -> dict:
    return _respond(lambda: review_state.events(experiment_id, cursor=cursor, limit=limit))


@router.post("/experiments/{experiment_id}/reviews")
def command_review(experiment_id: str, body: ReviewCommand) -> dict:
    return _respond(lambda: reviews.execute(experiment_id, body))


@router.post("/reviews/{review_id}/responses")
def respond_to_review(review_id: str, body: ResponseCommand) -> dict:
    return _respond(lambda: reviews.execute(review_id, body))


def _strict_policy(request: Request) -> None:
    if request.query_params:
        raise HTTPException(422, "Unexpected research policy parameters.")


@router.get("/mainnet", dependencies=[Depends(_strict_policy)])
def mainnet_observations(response: Response) -> dict:
    return _respond(mainnet.status, private=response)


@router.post("/mainnet", dependencies=[Depends(_strict_policy)])
def change_mainnet_observations(body: mainnet.Change, response: Response) -> dict:
    return _respond(lambda: mainnet.command(body), private=response)


@router.get("/policy")
def research_overview(request: Request, response: Response, cursor: Cursor = 0) -> dict:
    if set(request.query_params) - {"cursor"} or len(request.query_params.multi_items()) > 1:
        raise HTTPException(422, "Select one research page.")
    return _respond(lambda: research_pilot.overview(cursor), private=response)


@router.post("/policy", dependencies=[Depends(_strict_policy)])
def change_research_policy(body: research_policy.Change, response: Response) -> dict:
    return _respond(lambda: research_pilot.change(body), private=response)


@router.post("/policy/check", dependencies=[Depends(_strict_policy)])
def check_research_policy(body: research_pilot.Cycle, response: Response) -> dict:
    return _respond(lambda: research_pilot.cycle(body), private=response)


@router.get("/policy/decisions/{decision_id}", dependencies=[Depends(_strict_policy)])
def research_decision(decision_id: str, response: Response) -> dict:
    return _respond(lambda: research_pilot.detail(decision_id), private=response)


@router.post("/policy/decisions/{decision_id}", dependencies=[Depends(_strict_policy)])
def decide_research(decision_id: str, body: research_pilot.Decision, response: Response) -> dict:
    return _respond(lambda: research_pilot.decide(decision_id, body), private=response)


@router.post("/policy/decisions/{decision_id}/candidate", dependencies=[Depends(_strict_policy)])
def submit_research_candidate(decision_id: str, body: commission.Submit, response: Response) -> dict:
    return _respond(lambda: commission.submit(decision_id, body), private=response)


@router.post("/policy/workers/{agent_id}", dependencies=[Depends(_strict_policy)])
def bind_research_worker(agent_id: str, body: research_pilot.Binding, response: Response) -> dict:
    return _respond(lambda: research_pilot.bind(agent_id, body), private=response)


@router.get("/policy/status", dependencies=[Depends(_strict_policy)])
def research_policy_status(response: Response) -> dict:
    return _respond(research_pilot.status, private=response)


@router.get("/brain-missions")
def list_brain_missions(
    response: Response,
    state: str | None = None,
    limit: PageSize = 30,
) -> dict:
    from forven import db
    from forven.research_missions import brain_missions

    def _run() -> dict:
        with db.get_db_immediate(timeout_seconds=0.5) as conn:
            return brain_missions.list_missions(conn, state=state, limit=limit)

    return _respond(_run, private=response)


@router.post("/brain-missions/{mission_id}/cancel")
def cancel_brain_mission(mission_id: str, response: Response) -> dict:
    from forven import db
    from forven.research_missions import brain_missions

    def _run() -> dict:
        try:
            with db.get_db_immediate(timeout_seconds=0.5) as conn:
                return {"mission": brain_missions.cancel_mission(conn, mission_id)}
        except brain_missions.BrainMissionError as exc:
            raise MissionError(str(exc), exc.status) from exc

    return _respond(_run, private=response)


@router.get("/brain-memory")
def search_brain_memory(
    response: Response,
    q: str = "",
    category: str | None = None,
    symbol: str | None = None,
    verdict: str | None = None,
    limit: PageSize = 20,
) -> dict:
    from forven import db
    from forven.research_missions import brain_missions

    def _run() -> dict:
        with db.get_db_immediate(timeout_seconds=0.5) as conn:
            return brain_missions.search_memory(
                conn, q=q, category=category, symbol=symbol, verdict=verdict, limit=limit,
            )

    return _respond(_run, private=response)


@router.post("/brain-missions/{mission_id}/challenge")
async def challenge_brain_mission(mission_id: str, response: Response) -> dict:
    from forven.agents.tools_brain import _run_skeptic_challenge
    from forven.research_missions import brain_missions

    response.headers.update({"Cache-Control": "no-store, private"})
    try:
        record = await _run_skeptic_challenge(mission_id)
        return {"memory": record}
    except brain_missions.BrainMissionError as exc:
        raise HTTPException(exc.status, detail=str(exc), headers={"Cache-Control": "no-store, private"}) from exc


class GapSource(BaseModel):
    source: str = Field(min_length=1, max_length=240)
    version: str = Field(min_length=1, max_length=64)


@router.get("/brain-gaps")
def list_brain_gaps(
    response: Response,
    status: str = "",
    q: str = "",
    limit: PageSize = 20,
    offset: Cursor = 0,
    grouped: bool = False,
    kind: str = "",
    group: str = "",
) -> dict:
    from forven import db
    from forven.research_missions import gap_resolution
    from forven.system_mode_policy import brain_feedback_allowed

    def read() -> dict:
        with db.get_db() as conn:
            return gap_resolution.listing(
                conn,
                status,
                q,
                limit,
                offset,
                can_investigate=brain_feedback_allowed,
                grouped=grouped,
                kind=kind,
                group=group,
            )

    return _respond(read, private=response)


@router.post("/brain-gaps/{gap_id}/source")
def supply_gap_source(gap_id: str, body: GapSource, response: Response) -> dict:
    from forven import db
    from forven.research_missions import gap_resolution

    def submit() -> dict:
        try:
            with db.kv_write_scope(timeout_seconds=0.5) as conn:
                gap_resolution.supply(conn, gap_id, body.source, body.version)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"status": "pending"}

    return _respond(submit, private=response)
