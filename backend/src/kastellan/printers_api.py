"""Printers over HTTP: having one show itself. Reading them needs no request: see printers.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request

from . import ipp, printers
from .auth_api import client_address, require_signin

if TYPE_CHECKING:
    from .hub import Hub


def router(hub: Hub) -> APIRouter:
    api = APIRouter(prefix="/api/devices")

    @api.post("/{id}/printer/identify")
    async def identify(id: str, request: Request) -> dict[str, bool]:
        """The printer blinks or beeps, to tell which one it is. Signed-in admins; audited."""
        w = require_signin(request)
        status = hub.monitor.status.get(id) if id in hub.config.devices else None
        if status is None or not status.printer:
            raise HTTPException(404, "no printer that has been read")
        if not status.printer["identify"]:
            raise HTTPException(400, "this printer can't show itself")
        outcome = "failed"
        try:
            if not hub.demo:
                await printers.identify(hub.config.devices[id].host, status.printer)
            outcome = "done"
        except ipp.IppError as e:
            raise HTTPException(502, str(e)) from e
        finally:
            address = client_address(request.scope)
            hub.audit.record("printer.identify", w.user, address, device=id, outcome=outcome)
        return {"done": True}

    return api
