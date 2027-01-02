"""Offline HTTP validation and editorial workflow tests."""

import logging

import pytest
from fastapi.testclient import TestClient

from fomo_labs.api import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fomo_labs.core.config import settings
    from fomo_labs.core.logging import APP_LOGGER_NAME

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    logger = logging.getLogger(APP_LOGGER_NAME)
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", logger.propagate)
    monkeypatch.setattr(logger, "level", logger.level)
    try:
        with TestClient(create_app()) as test_client:
            yield test_client
    finally:
        for handler in logger.handlers:
            if handler.name:
                handler.close()


@pytest.mark.parametrize("platform", ["linkedin", "x", "newsletter"])
def test_generate_and_review(client, platform):
    response = client.post(
        "/api/content/generate",
        json={
            "topic": "Local AI",
            "platform": platform,
            "source_urls": ["https://example.com"],
            "key_points": ["Runs offline"],
            "voice_profile": {"tone": "friendly", "signature_closing": "Thanks!"},
        },
    )
    assert response.status_code == 200
    draft = response.json()
    assert draft["platform"] == platform
    assert draft["source_references"] == ["https://example.com"]
    assert "Thanks!" in draft["body"]
    assert draft["character_count"] == len(draft["body"])
    for version, status in enumerate(["in_review", "approved"], 2):
        response = client.post(
            "/api/content/review", json={"draft": draft, "status": status}
        )
        assert response.status_code == 200
        updated = response.json()
        assert updated["id"] == draft["id"]
        assert updated["version"] == version
        assert updated["status"] == status
        draft = updated
    response = client.post(
        "/api/content/review",
        json={
            "draft": draft,
            "body": "Revised body",
            "revision_notes": "Updated details",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "needs_revision"
    assert response.json()["character_count"] == len("Revised body")
    assert response.json()["version"] == 4


@pytest.mark.parametrize(
    "patch",
    [
        {"topic": " "},
        {"platform": "bad"},
        {"unexpected": True},
        {"include_hashtags": "false"},
        {"include_hashtags": 0},
        {"source_urls": ["not a URL"]},
        {"source_urls": [42]},
        {"voice_profile": {"unknown": True}},
        {"key_points": [False]},
        {"voice_profile": {"avoid_phrases": ["Local AI"]}},
    ],
)
def test_invalid_generation_returns_422(client, patch):
    response = client.post(
        "/api/content/generate",
        json={
            "topic": "Local AI",
            "platform": "linkedin",
            **patch,
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "approved"},
        {"status": "published"},
        {"body": " "},
        {"title": False},
        {"revision_notes": 9},
        {"extra": True},
    ],
)
def test_invalid_review_returns_422(client, patch):
    draft = client.post(
        "/api/content/generate",
        json={
            "topic": "AI",
            "platform": "linkedin",
        },
    ).json()
    response = client.post("/api/content/review", json={"draft": draft, **patch})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "patch",
    [
        {"version": True},
        {"character_count": 1},
        {"extra": True},
        {"source_references": ["file:///private"]},
    ],
)
def test_nested_draft_validation(client, patch):
    draft = client.post(
        "/api/content/generate",
        json={
            "topic": "AI",
            "platform": "linkedin",
        },
    ).json()
    response = client.post("/api/content/review", json={"draft": {**draft, **patch}})
    assert response.status_code == 422


def test_routes_documented_and_required_fields(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/content/generate" in paths
    assert "/api/content/review" in paths
    assert "/api/health" in paths
    for route in ("generate", "review"):
        assert client.post(f"/api/content/{route}", json={}).status_code == 422
