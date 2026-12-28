"""Tests for the optional token gate on the DQT web UI (``dqt.ui.auth``).

The screens are loopback-only and unauthenticated by design; ``DQT_UI_TOKEN``
is the opt-in that changes that.  These tests pin both halves of the contract:
with the variable unset the old behaviour survives untouched, and with it set
every route but the liveness probe demands the token -- accepted from the
``Authorization`` header or a ``token`` query parameter, and anything else
refused with a flat 401 that does not hint at how wrong it was.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="the ui extra is not installed")

from fastapi.testclient import TestClient  # noqa: E402

from dqt.common.storage import RunStore  # noqa: E402
from dqt.ui.app import app  # noqa: E402

TOKEN = "demo-token-for-tests"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A TestClient over an empty, initialised store.

    The store's contents are irrelevant here -- these tests ask whether the
    gate lets a request through, not what a permitted request gets back.
    """
    db = tmp_path / "runs.db"
    RunStore(db_path=db).init_schema()
    monkeypatch.setenv("DQT_STORE_PATH", str(db))
    yield TestClient(app)


def test_unconfigured_token_leaves_requests_unguarded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With DQT_UI_TOKEN unset, the loopback-only default still works."""
    monkeypatch.delenv("DQT_UI_TOKEN", raising=False)

    assert client.get("/runs").status_code == 200


def test_configured_token_blocks_a_request_with_no_credential(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_UI_TOKEN", TOKEN)

    assert client.get("/runs").status_code == 401


def test_configured_token_blocks_a_wrong_credential(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_UI_TOKEN", TOKEN)

    response = client.get("/runs", headers={"Authorization": "Bearer not-the-token"})

    assert response.status_code == 401


def test_correct_bearer_header_is_admitted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_UI_TOKEN", TOKEN)

    response = client.get("/runs", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200


def test_correct_query_token_is_admitted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_UI_TOKEN", TOKEN)

    response = client.get(f"/runs?token={TOKEN}")

    assert response.status_code == 200


def test_health_stays_reachable_without_a_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The liveness probe is for ops tooling; guarding it would defeat it."""
    monkeypatch.setenv("DQT_UI_TOKEN", TOKEN)

    assert client.get("/health").status_code == 200
