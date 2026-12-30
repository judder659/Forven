"""Private mission records and version-checked operator commands."""

from collections.abc import Callable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError

from forven.api_security import require_operator_access
from forven.research_missions import commands, queries, retrieval, review_state, reviews
from forven.research_missions.models import Command, CreateMission, MissionError, State
from forven.research_missions.review_protocol import ResponseCommand, ReviewCommand

router = APIRouter(prefix="/api/research", tags=["research"], dependencies=[Depends(require_operator_access)])
Cursor = Annotated[int, Query(ge=0, le=9_223_372_036_854_775_807)]
PageSize = Annotated[int, Query(ge=1, le=100)]
HistoryQuery = TypeVar("HistoryQuery", retrieval.Page, retrieval.Search)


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


@router.get("/findings/{finding_id}")
def get_finding(finding_id: str, response: Response) -> dict:
    return _respond(lambda: retrieval.detail(finding_id), private=response)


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
