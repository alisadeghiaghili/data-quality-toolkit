"""Optional token authentication for the DQT web UI.

The screens are read-only and bind to loopback by default -- the safe posture
``dqt.ui.app``'s own docstring insists on.  A DBA who *does* expose the UI over
a network still needs strangers kept out, and "put it behind a reverse proxy"
is a deployment answer this package cannot enforce on its own.  This module is
the application-side half of that decision.

Set ``DQT_UI_TOKEN`` and every route except the liveness probe demands the
token; leave it unset and the UI behaves exactly as it always has.  The token
is compared with :func:`hmac.compare_digest`, so response timing cannot leak
it a character at a time.  It comes from the environment, is never hardcoded,
and is never written to a log.
"""

from __future__ import annotations

import hmac
import os

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

__all__ = ["TOKEN_ENV_VAR", "UITokenAuthMiddleware"]

#: The environment variable that turns authentication on.  Unset or blank
#: means "no token is configured", which keeps the loopback-only default
#: working unchanged.
TOKEN_ENV_VAR = "DQT_UI_TOKEN"

#: Routes reachable without a token even when one is configured.  The liveness
#: probe is for ops tooling and names only the store path; every other route
#: can carry schema names and issue data, so it is guarded.
_PUBLIC_PATHS = frozenset({"/health"})


def _presented_token(request: Request) -> str | None:
    """Return the token this request offers, or None.

    The ``Authorization: Bearer`` header is the clean channel -- it does not
    leak into access logs, browser history, or ``Referer``.  The ``token``
    query parameter is the lesser evil, kept so a plain browser can reach the
    screens at all; it is documented as a convenience, not endorsed.

    Args:
        request: The incoming request.

    Returns:
        The presented token, or None when the request offers none.
    """
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and credential.strip():
        return credential.strip()
    return request.query_params.get("token") or None


class UITokenAuthMiddleware(BaseHTTPMiddleware):
    """Demand ``DQT_UI_TOKEN`` on every route but the liveness probe.

    Example::

        from dqt.ui.app import app  # the dashboard installs this gate at import
        from fastapi.testclient import TestClient

        client = TestClient(app)
        # DQT_UI_TOKEN unset (the default): client.get("/runs") -> 200.
        # DQT_UI_TOKEN set: the same call -> 401 without a credential, 200
        # with ``Authorization: Bearer <token>`` (or ``?token=<token>``);
        # /health stays open either way.  Every branch: the named tests in
        # tests/unit/ui/test_ui_auth.py.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Check the request's token before the route runs.

        Args:
            request: The incoming request.
            call_next: Continues to the route once the gate is satisfied.

        Returns:
            The route's response, or a flat 401 when a token is configured and
            this request did not present the right one.
        """
        expected = os.environ.get(TOKEN_ENV_VAR, "").strip()
        if not expected or request.url.path in _PUBLIC_PATHS:
            return await call_next(request)
        presented = _presented_token(request)
        if presented is None or not hmac.compare_digest(presented, expected):
            return JSONResponse(
                status_code=401,
                content={"detail": "This DQT UI requires an authentication token."},
            )
        return await call_next(request)
