"""Endpoints for the suggest-then-approve paper tracks (weekly and intraday). Nothing is traded until a person approves."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from api import auth, server
from api.autotrader import AutoTrader, MAX_LOTS, MIN_LOTS, SuggestionError

router = APIRouter(prefix="/suggest", tags=["suggest"])


def _track(request: Request, name: str) -> AutoTrader:
    track = getattr(request.app.state, "sug_tracks", {}).get(name)
    if track is None:
        raise HTTPException(status_code=404, detail="Unknown track (use weekly or intraday)")
    return track


class EnableBody(BaseModel):
    lots: Optional[int] = Field(default=None, ge=MIN_LOTS, le=MAX_LOTS)


class DecisionBody(BaseModel):
    suggestion_id: int = Field(ge=1)


@router.get("/{track}")
async def status(track: str, request: Request) -> Dict[str, Any]:
    out = _track(request, track).status(server.now_ist())
    if getattr(request.state, "role", auth.ADMIN) == auth.VIEWER:
        out = dict(out, journal=None)          # a viewer never sees account size, equity or total P&L
    return out


@router.post("/{track}/enable")
async def enable(track: str, body: EnableBody, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    t.enable(server.now_ist(), body.lots)
    return t.status(server.now_ist())


@router.post("/{track}/disable")
async def disable(track: str, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    t.disable(server.now_ist())
    return t.status(server.now_ist())


@router.get("/{track}/preview")
async def preview(track: str, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    return await run_in_threadpool(t.preview, server.now_ist())


@router.get("/{track}/exit-preview")
async def exit_preview(track: str, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    return await run_in_threadpool(t.exit_preview, server.now_ist())


@router.post("/{track}/approve")
async def approve(track: str, body: DecisionBody, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    try:
        result = await run_in_threadpool(t.approve_suggestion, body.suggestion_id, server.now_ist())
    except SuggestionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, **result, **t.status(server.now_ist())}


@router.post("/{track}/reject")
async def reject(track: str, body: DecisionBody, request: Request) -> Dict[str, Any]:
    t = _track(request, track)
    try:
        await run_in_threadpool(t.reject_suggestion, body.suggestion_id, server.now_ist())
    except SuggestionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, **t.status(server.now_ist())}


@router.get("/{track}/events")
async def events(track: str, request: Request, limit: int = 50) -> Dict[str, Any]:
    t = _track(request, track)
    return {"events": request.app.state.ledger.list_events(limit, None, journal_id=t.journal_id)}
