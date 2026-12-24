"""TP-Link Easy Smart switches over HTTP (easysmart.py): keeping the switch's admin login, after
trying it, and forgetting it. Signed-in admins, audited (never the password). Nothing on the
switch is ever changed."""

from __future__ import annotations

import time
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import config_edit, easysmart, setup_run
from .auth_api import client_address, require_signin
from .networks import is_public
from .vault import Locked

if TYPE_CHECKING:
    from .config import Device
    from .hub import Hub


class Setup(BaseModel):
    user: str = Field(default="admin", pattern=r"^[\x21-\x7e]{1,32}$")
    password: str = Field(min_length=1, max_length=64)
    port: int = Field(default=80, ge=1, le=65535)


def router(hub: Hub) -> APIRouter:
    api = APIRouter(prefix="/api/devices")

    def device_of(id: str) -> Device:
        if hub.demo:
            raise HTTPException(409, "demo mode shows a made-up network; nothing is changed")
        return setup_run.device_of(hub, id)

    @api.post("/{id}/easysmart/setup")
    async def setup(id: str, body: Setup, request: Request) -> dict[str, Any]:
        """Try the login by reading the switch, keep the password (the secret easysmart-<id>) and
        write `easysmart:` in config.yaml."""
        w = require_signin(request)
        device = device_of(id)
        address = client_address(request.scope)
        audit = partial(hub.audit.record, "easysmart.setup", w.user, address, device=id, login=body.user)
        if is_public(device.host):
            raise HTTPException(400, "its password would cross the internet unencrypted")
        try:
            async with hub.switch_lock(id):
                reading = await easysmart.read(device.host, body.port, body.user, body.password)
        except easysmart.SwitchError as e:
            audit(outcome=f"failed: {e}")
            raise HTTPException(409 if isinstance(e, easysmart.LoginRefused) else 502, str(e)) from e
        if hub.config.devices.get(id) != device:
            raise HTTPException(409, "the device changed during setup; try again")
        value: dict[str, Any] = {} if body.user == "admin" else {"user": body.user}
        if body.port != 80:
            value["port"] = body.port
        if device.easysmart and device.easysmart.password_secret:
            value["password_secret"] = device.easysmart.password_secret
        name = hub.switch_secret(id)
        before = hub.secrets.get(name) if hub.secrets.has(name) else None
        # Validate before replacing the live login; restore it if saving fails.
        hub.check(config_edit.set_device_key(config_edit.read(hub.settings.config), id, "easysmart", value))
        try:
            hub.secrets.set(name, body.password)
            setup_run.add_device_key(hub, w.user, address, id, "easysmart", body.port, value, replace=True)
        except Exception:
            if before is not None:
                hub.secrets.set(name, before)
            audit(outcome="failed to save setup")
            raise
        audit(outcome="done")
        login = (device.host, body.port, body.user, body.password)
        hub.switch_read(id, login, time.monotonic())
        await hub.note_switch(id, reading)
        return {k: reading[k] for k in ("model", "firmware")} | {"ports": len(reading["ports"])}

    @api.delete("/{id}/easysmart")
    async def remove(id: str, request: Request) -> dict[str, Any]:
        """Forget the login, its password too."""
        w = require_signin(request)
        device = device_of(id)
        if device.easysmart is None:
            raise HTTPException(404, "no switch login for this device")
        name, shared = hub.switch_secret(id), device.easysmart.password_secret
        if not shared and hub.secrets.has(name):  # a secret named by hand may serve others
            try:
                hub.secrets.delete(name)
            except Locked as e:
                raise HTTPException(423, str(e)) from e
        setup_run.remove_device_key(hub, w.user, client_address(request.scope), id, "easysmart")
        hub.audit.record("easysmart.remove", w.user, client_address(request.scope), device=id)
        return {"removed": True}

    return api
