"""Offline contract tests for the research endpoint."""

import inspect

import pytest
from fastapi.testclient import TestClient

from fomo_labs.api import create_app
from fomo_labs.api.routes import research
from fomo_labs.api.routes.research import verify_research
from fomo_labs.research import ResearchBrief


def payload_item(index: int = 0) -> dict[str, object]:
    """Return a JSON-compatible content item."""
    return {
        "id": str(index),
        "title": "Atlas supports local inference.",
        "source_name": f"Publisher {index}",
        "source_url": f"https://publisher{index}.example/story",
        "category": "ai",
        "content_type": "article",
    }


def test_happy_path_and_openapi() -> None:
    assert not inspect.iscoroutinefunction(verify_research)
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify",
            json={
                "topic": " Atlas ",
                "items": [payload_item(n) for n in range(3)],
                "max_claims": 1,
            },
        )
        paths = client.get("/openapi.json").json()["paths"]
    assert response.status_code == 200
    brief = ResearchBrief.model_validate(response.json())
    assert brief.topic == "Atlas"
    assert len(brief.claims) == 1
    assert brief.claims[0].status == "supported"
    assert len(brief.claims[0].evidence) == 2
    assert "/api/research/verify" in paths
    assert "/api/health" in paths
    assert "/api/trends/discover" in paths


def test_empty_input() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify", json={"topic": "Atlas", "items": []}
        )
    assert response.status_code == 200
    assert response.json() == {"topic": "Atlas", "claims": [], "uncertainty_flags": []}


@pytest.mark.parametrize(
    "updates",
    [
        {"topic": ""},
        {"topic": "  "},
        {"topic": 3},
        {"topic": None},
        {"unexpected": True},
        {"max_claims": True},
        {"max_claims": "20"},
        {"max_claims": 1.5},
        {"max_claims": 0},
        {"max_claims": -1},
        {"max_claims": 101},
        {"max_claims": None},
        {"items": None},
        {"items": "bad"},
        {"items": [{}]},
        {"items": [payload_item()] * 501},
        {"topic": "x" * 501},
    ],
)
def test_request_validation(updates: dict[str, object]) -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify",
            json={
                "topic": "Atlas",
                "items": [],
                **updates,
            },
        )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "updates",
    [
        {"unexpected": True},
        {"title": " "},
        {"title": 1},
        {"source_url": "file:///tmp/data"},
        {"source_url": "invalid"},
        {"category": "invalid"},
        {"content_type": "invalid"},
        {"source_name": " "},
        {"published_at": "2026-01-01T00:00:00"},
        {"description": False},
        {"title": "x" * 10_001},
        {"description": "x" * 50_001},
    ],
)
def test_nested_content_validation(updates: dict[str, object]) -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify",
            json={
                "topic": "Atlas",
                "items": [{**payload_item(), **updates}],
            },
        )
    assert response.status_code == 422


@pytest.mark.parametrize("body", [{}, {"topic": "Atlas"}, {"items": []}, None, []])
def test_required_fields_and_body(body: object) -> None:
    with TestClient(create_app()) as client:
        response = client.post("/api/research/verify", json=body)
    assert response.status_code == 422


def test_credential_bearing_source_url_is_rejected() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify",
            json={
                "topic": "Atlas",
                "items": [
                    {
                        **payload_item(),
                        "source_url": "https://user:secret@example.com/story",
                    }
                ],
            },
        )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Atlas might support local inference.", "uncertain"),
        ("Atlas does not support local inference.", "conflicting"),
    ],
)
def test_endpoint_returns_evidence_flags(text: str, status: str) -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/research/verify",
            json={
                "topic": "Atlas",
                "items": [
                    payload_item(),
                    {
                        **payload_item(1),
                        "title": text,
                    },
                ],
                "max_claims": 1,
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data["claims"][0]["status"] == status
    assert data["uncertainty_flags"] == data["claims"][0]["uncertainty_flags"]
    assert data["claims"][0]["evidence"][0]["source_item_id"] == "1"


def test_unexpected_failure_hides_internal_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object) -> ResearchBrief:
        raise RuntimeError("private implementation detail")

    monkeypatch.setattr(research, "build_research_brief", fail)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/api/research/verify", json={"topic": "Atlas", "items": []}
        )
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error."}
