"""Offline coverage of generation, validation, and editorial transitions."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from fomo_labs.content import (
    ALLOWED_STATUS_TRANSITIONS,
    BrandVoiceProfile,
    ContentDraft,
    ContentGenerationRequest,
    ContentPlatform,
    DraftStatus,
    apply_edit,
    generate_content,
    generate_with_provider,
)
from fomo_labs.providers.llm.base import LLMProvider, LLMResponse


def request_for(platform: ContentPlatform = ContentPlatform.LINKEDIN, **kwargs):
    return ContentGenerationRequest(topic="Local AI", platform=platform, **kwargs)


@pytest.mark.parametrize("platform", ContentPlatform)
def test_generation_preserves_evidence_and_input(platform):
    request = request_for(
        platform,
        source_urls=["https://example.com", "http://example.org/news?q=a%20b"],
        key_points=["Runs offline", "Users retain control"],
    )
    before = request.model_dump()
    draft = generate_content(request)
    repeated = generate_content(request)
    assert draft.model_dump(exclude={"id"}) == repeated.model_dump(exclude={"id"})
    assert draft.id != repeated.id
    assert draft.platform == platform
    assert draft.source_references == request.source_urls
    assert draft.character_count == len(draft.body)
    assert draft.status == DraftStatus.DRAFT
    assert draft.version == 1
    assert all(point in draft.body for point in request.key_points)
    assert request.model_dump() == before
    assert draft.source_references is not request.source_urls
    if platform == ContentPlatform.NEWSLETTER:
        assert draft.body.startswith("## ")
        assert "### Key points" in draft.body
        assert not draft.hashtags
    else:
        assert draft.hashtags
        assert all(tag in draft.body for tag in draft.hashtags)


@pytest.mark.parametrize("platform", ContentPlatform)
def test_voice_and_avoid_phrases(platform):
    voice = BrandVoiceProfile(
        name="FOMO",
        tone="friendly",
        audience="builders",
        style_guidelines=["Use short sentences"],
        avoid_phrases=["hype", "[secret]"],
        signature_closing="Build well. No HYPE",
    )
    request = ContentGenerationRequest(
        topic="Local HYPE AI",
        platform=platform,
        voice_profile=voice,
        key_points=["Avoid HyPe and [secret] claims"],
        source_urls=["https://example.com/hype"],
        include_hashtags=False,
    )
    draft = generate_content(request)
    assert "Let's explore" in draft.body
    assert "builders" in draft.body
    assert "Build well." in draft.body
    assert "hype" not in (draft.title + draft.body).lower()
    assert "[secret]" not in draft.body
    assert draft.source_references == request.source_urls
    assert draft.voice_profile == voice
    assert draft.voice_profile is not voice
    assert not draft.hashtags


@pytest.mark.parametrize(
    "tone,opening",
    [
        ("formal", "Overview"),
        ("casual", "Let's talk about"),
        ("enthusiastic", "Excited to explore"),
        ("custom", "Overview"),
    ],
)
def test_tones(tone, opening):
    draft = generate_content(request_for(voice_profile=BrandVoiceProfile(tone=tone)))
    assert draft.body.startswith(opening)


@pytest.mark.parametrize("length", [1, 240, 280, 281, 2500, 12000])
def test_x_posts_fit_and_preserve_long_points(length):
    point = "z" * length
    draft = generate_content(request_for(ContentPlatform.X, key_points=[point]))
    posts = draft.body.split("\n\n")
    assert all(len(post) <= 280 for post in posts)
    if len(posts) > 1:
        assert all(
            post.startswith(f"{i}/{len(posts)} ") for i, post in enumerate(posts, 1)
        )
        content = "".join(post.split(" ", 1)[1] for post in posts)
        assert point in content
    else:
        assert point in draft.body


@pytest.mark.parametrize(
    "patch",
    [
        {"topic": " "},
        {"topic": 5},
        {"platform": "other"},
        {"include_hashtags": "true"},
        {"include_hashtags": 1},
        {"source_urls": ["file:///tmp/private"]},
        {"source_urls": ["bad"]},
        {"source_urls": ["https://user:secret@example.com"]},
        {"source_urls": "https://example.com"},
        {"key_points": [False]},
        {"key_points": [" "]},
        {"key_points": ["a"] * 101},
        {"unexpected": True},
        {"voice_profile": {"name": " "}},
        {"voice_profile": {"avoid_phrases": [""]}},
        {"voice_profile": {"tone": 3}},
        {"voice_profile": {"extra": 1}},
    ],
)
def test_request_validation(patch):
    with pytest.raises(ValidationError):
        ContentGenerationRequest.model_validate(
            {
                "topic": "AI",
                "platform": "linkedin",
                **patch,
            }
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"version": True},
        {"version": "1"},
        {"version": 0},
        {"character_count": True},
        {"character_count": 0},
        {"id": "bad"},
        {"status": "published"},
        {"body": " "},
        {"unexpected": 1},
        {"platform": "x", "body": "z" * 281, "character_count": 281},
    ],
)
def test_draft_validation(patch):
    data = generate_content(request_for()).model_dump()
    with pytest.raises(ValidationError):
        ContentDraft.model_validate({**data, **patch})


@pytest.mark.parametrize("initial", DraftStatus)
@pytest.mark.parametrize("target", DraftStatus)
def test_every_status_transition(initial, target):
    draft = generate_content(request_for())
    draft = ContentDraft.model_validate({**draft.model_dump(), "status": initial})
    if target == initial or target in ALLOWED_STATUS_TRANSITIONS[initial]:
        updated = apply_edit(draft, status=target)
        assert updated.status == target
        assert updated.version == draft.version + 1
    else:
        with pytest.raises(ValueError, match="transition"):
            apply_edit(draft, status=target)
    assert draft.status == initial
    assert draft.version == 1


def test_edit_is_pure_and_preserves_metadata():
    draft = generate_content(request_for(source_urls=["https://example.com/a"]))
    before = draft.model_dump()
    edited = apply_edit(
        draft,
        title="New title",
        body="Edited content",
        revision_notes="Shortened for clarity",
    )
    assert edited.title == "New title"
    assert edited.body == "Edited content"
    assert edited.character_count == len(edited.body)
    assert edited.revision_notes == "Shortened for clarity"
    assert edited.id == draft.id
    assert edited.source_references == draft.source_references
    assert edited.version == 2
    edited.source_references.append("https://example.com/b")
    assert draft.model_dump() == before
    assert apply_edit(edited).version == 3


def test_approved_edits_require_new_review():
    draft = generate_content(request_for())
    reviewing = apply_edit(draft, status=DraftStatus.IN_REVIEW)
    approved = apply_edit(reviewing, status=DraftStatus.APPROVED)
    assert apply_edit(approved, body="Updated").status == DraftStatus.NEEDS_REVISION
    with pytest.raises(ValueError, match="reviewed"):
        apply_edit(approved, body="Updated", status=DraftStatus.APPROVED)
    with pytest.raises(ValueError, match="reviewed"):
        apply_edit(reviewing, title="Updated", status=DraftStatus.APPROVED)
    assert apply_edit(approved, revision_notes="Checked").status == DraftStatus.APPROVED


@pytest.mark.parametrize(
    "patch",
    [{"body": " "}, {"title": 42}, {"status": "published"}, {"revision_notes": False}],
)
def test_direct_edits_are_validated(patch):
    with pytest.raises(ValueError):
        apply_edit(generate_content(request_for()), **patch)


def test_edits_cannot_bypass_avoided_phrases_or_x_limit():
    draft = generate_content(
        request_for(
            ContentPlatform.X,
            voice_profile=BrandVoiceProfile(avoid_phrases=["hype"]),
        )
    )
    with pytest.raises(ValueError):
        apply_edit(draft, body="HYPE")
    with pytest.raises(ValueError):
        apply_edit(draft, body="z" * 281)


def test_filter_handles_overlaps_and_generated_hashtags():
    request = ContentGenerationRequest(
        topic="axb",
        platform="linkedin",
        voice_profile=BrandVoiceProfile(avoid_phrases=["ab", "x"]),
    )
    # Filtering may remove all usable title text; never return a violating draft.
    with pytest.raises(ValueError):
        generate_content(request)
    request = ContentGenerationRequest(
        topic="Local AI",
        platform="linkedin",
        voice_profile=BrandVoiceProfile(avoid_phrases=["#Local"]),
    )
    draft = generate_content(request)
    assert "#Local" not in draft.hashtags
    assert "#Local" not in draft.body


@pytest.mark.parametrize("platform", ContentPlatform)
def test_provider_success_preserves_voice_and_evidence(platform):
    provider = Mock(spec=LLMProvider)
    provider.generate.return_value = LLMResponse(
        content="Useful HYPE content",
        model="local",
        provider="stub",
    )
    request = request_for(
        platform,
        source_urls=["https://example.com"],
        voice_profile=BrandVoiceProfile(
            avoid_phrases=["hype"],
            signature_closing="Thanks!",
            style_guidelines=["Short sentences"],
        ),
    )
    draft = generate_with_provider(request, provider)
    assert "Useful" in draft.body
    assert "HYPE" not in draft.body
    assert "Thanks!" in draft.body
    assert draft.source_references == request.source_urls
    assert draft.status == DraftStatus.DRAFT
    provider.generate.assert_called_once()
    assert "Short sentences" in provider.generate.call_args.args[0].messages[1].content


@pytest.mark.parametrize(
    "failure", [RuntimeError("secret"), TimeoutError("secret"), "", " ", "x" * 20001]
)
def test_provider_failure_falls_back_without_logging_secrets(failure, caplog):
    provider = Mock(spec=LLMProvider)
    if isinstance(failure, Exception):
        provider.generate.side_effect = failure
    else:
        provider.generate.return_value = LLMResponse(
            content=failure,
            model="local",
            provider="stub",
        )
    request = request_for()
    expected = generate_content(request).model_dump(exclude={"id"})
    assert (
        generate_with_provider(request, provider).model_dump(exclude={"id"}) == expected
    )
    assert "secret" not in caplog.text
    assert "deterministic" in caplog.text


def test_no_provider_uses_local_generation():
    request = request_for()
    assert generate_with_provider(request).model_dump(exclude={"id"}) == (
        generate_content(request).model_dump(exclude={"id"})
    )
