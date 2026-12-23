"""Integration tests run against the stack started with ``docker compose up -d --build --wait``."""

from __future__ import annotations

import uuid

import httpx2
import pytest

from tests.support import stack


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/integration" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def running_stack():
    try:
        health = stack.wait_until(
            lambda: httpx2.get(f"{stack.api_url()}/healthz", timeout=5).json(), timeout=30, what="the ATHENA API"
        )
    except AssertionError:
        pytest.fail(f"ATHENA API not reachable at {stack.api_url()}. Start the stack: docker compose up -d --build --wait")
    if health.get("llm_mode") != "replay":
        pytest.fail("Integration tests replay recorded LLM responses; start the stack with ATHENA_LLM_MODE=replay")
    return health


@pytest.fixture(scope="session")
def reviewer_name() -> str:
    return f"pytest-reviewer-{uuid.uuid4().hex[:6]}"


@pytest.fixture(scope="session")
def reviewer_token(running_stack, reviewer_name) -> str:
    return stack.create_token(reviewer_name, "reviewer")


@pytest.fixture(scope="session")
def requester_token(running_stack) -> str:
    return stack.create_token(f"pytest-requester-{uuid.uuid4().hex[:6]}", "requester")


@pytest.fixture(scope="session")
def api(reviewer_token) -> stack.Api:
    return stack.Api(reviewer_token)


@pytest.fixture()
def db():
    with stack.db_connect() as conn:
        yield conn
