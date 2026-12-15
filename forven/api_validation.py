"""Public request-validation feedback without raw request values or validator context."""

from typing import get_args, get_origin

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from forven.position_caps import PositionCapsUnavailable
from forven.position_caps import UNAVAILABLE as CAPS_UNAVAILABLE


def _safe_text(value: object) -> str:
    # A JSON escape can represent an unpaired surrogate. JSONResponse encodes
    # UTF-8 strictly and would turn even the error response into an HTTP 500.
    return str(value).encode("utf-8", "replace").decode("utf-8")


def _validation_detail(error: dict) -> dict:
    code = _safe_text(error.get("type") or "value_error")
    location = [
        part if isinstance(part, int) else _safe_text(part)
        for part in error.get("loc", ())
    ]
    # Input and ctx may hold credentials, undecodable bytes, non-finite
    # numbers or arbitrary exceptions. Custom validator messages can quote
    # the value too. Keep built-in field and bounds feedback intact.
    if code in {"value_error", "assertion_error", "union_tag_invalid", "union_tag_not_found"}:
        message = (
            "Enter at least $0.01 with up to two decimal places."
            if location and location[-1] in ("ceiling_usd", "live_notional_ceiling_usd")
            else "Invalid value. Check this field and try again."
        )
    elif code == "extra_forbidden":
        location = location[:-1]
        message = "Remove the unexpected field and try again."
    else:
        message = _safe_text(error.get("msg") or "Invalid value.")
    return {"type": code, "loc": location, "msg": message}


def _declared_location(parts: list[str | int], annotation: object) -> list[str | int]:
    """Keep schema fields and list indices. A dict key can be arbitrary request text."""
    if not parts or parts[0] != "body":
        return parts
    safe = parts[:1]
    for part in parts[1:]:
        args = get_args(annotation)
        if type(None) in args:
            # Unwrap a nullable model, retaining no untrusted union branch labels.
            candidates = [arg for arg in args if arg is not type(None)]
            if len(candidates) == 1:
                annotation = candidates[0]
        if isinstance(part, int):
            safe.append(part)
            items = get_args(annotation)
            annotation = items[0] if get_origin(annotation) in (list, tuple) and items else None
            continue
        fields = getattr(annotation, "model_fields", {})
        field = fields.get(part) or next((item for item in fields.values() if item.alias == part), None)
        if field is None:
            break
        safe.append(part)
        annotation = field.annotation
    return safe


async def request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    body = getattr(request.scope.get("route"), "body_field", None)
    annotation = getattr(getattr(body, "field_info", None), "annotation", None)
    details = [_validation_detail(error) for error in exc.errors()]
    for detail in details:
        detail["loc"] = _declared_location(detail["loc"], annotation)
    return JSONResponse(status_code=422, content={"detail": details})


async def position_caps_error(_request: Request, _exc: PositionCapsUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": CAPS_UNAVAILABLE})
