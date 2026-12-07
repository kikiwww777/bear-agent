"""Inspect the serialized request at the default model client's HTTP boundary."""
from __future__ import annotations

import httpx2

from backend.privacy.egress import ModelEgressGuard
from backend.privacy.model_tools import _session
from backend.privacy.virtual_paths import PrivacyBoundaryError


def install_transport_guard(model, guard: ModelEgressGuard, *, transport=None) -> None:
    """Replace default sync/async clients with guarded request transports."""
    import anthropic

    def check(content: bytes) -> None:
        session = _session.get()
        if session is None:
            raise PrivacyBoundaryError("PRIVACY_SESSION_REQUIRED")
        guard.check_json_bytes(session, content)

    def before_request(request: httpx2.Request) -> None:
        if request.method == "POST":
            check(request.read())

    async def before_async_request(request: httpx2.Request) -> None:
        if request.method == "POST":
            check(await request.aread())

    params = model._client_params
    client_args = {"base_url": params["base_url"]}
    if params.get("timeout") is not None:
        client_args["timeout"] = params["timeout"]
    if model.anthropic_proxy:
        client_args["proxy"] = model.anthropic_proxy
    if transport is not None:
        client_args["transport"] = transport
    sync_http = httpx2.Client(**client_args, event_hooks={"request": [before_request]})
    async_http = httpx2.AsyncClient(**client_args, event_hooks={"request": [before_async_request]})
    model.__dict__["_client"] = anthropic.Client(**params, http_client=sync_http)
    model.__dict__["_async_client"] = anthropic.AsyncClient(**params, http_client=async_http)
