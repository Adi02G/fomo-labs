"""Local templates with an explicitly supplied, optional LLM provider."""

import re
import textwrap

from fomo_labs.content.schemas import (
    ContentDraft,
    ContentGenerationRequest,
    ContentPlatform,
)
from fomo_labs.core.logging import get_logger
from fomo_labs.providers.llm.base import LLMMessage, LLMProvider, LLMRequest


def _filter(text: str, phrases: list[str]) -> str:
    # Repeat because removing one phrase can expose another avoided phrase.
    while True:
        previous = text
        for phrase in phrases:
            text = re.sub(re.escape(phrase), "", text, flags=re.IGNORECASE)
        text = re.sub(r"[ \t]+", " ", text).strip()
        if text == previous:
            return text


def _x_body(body: str) -> str:
    body = " ".join(body.split())
    if len(body) <= 280:
        return body
    # Reserve space for numbering, then converge on the actual prefix width.
    width = 276
    while True:
        chunks = textwrap.wrap(body, width=width, break_on_hyphens=False)
        prefix_width = 2 * len(str(len(chunks))) + 2
        if width + prefix_width <= 280:
            return "\n\n".join(
                f"{i}/{len(chunks)} {chunk}" for i, chunk in enumerate(chunks, 1)
            )
        width = 280 - prefix_width


def _build_draft(request: ContentGenerationRequest, body: str) -> ContentDraft:
    voice = request.voice_profile
    title = _filter(request.topic, voice.avoid_phrases)
    closing = voice.signature_closing
    if closing:
        body = f"{body.rstrip()}\n\n{closing}"
    hashtags: list[str] = []
    if request.include_hashtags and request.platform != ContentPlatform.NEWSLETTER:
        words = re.findall(r"\w+", title, flags=re.UNICODE)[:3]
        for word in words:
            tag = _filter(f"#{word}", voice.avoid_phrases)
            if len(tag) > 1 and tag not in hashtags:
                hashtags.append(tag)
        if hashtags:
            body += "\n\n" + " ".join(hashtags)
    body = _filter(body, voice.avoid_phrases)
    if request.platform == ContentPlatform.X:
        body = _x_body(body)
    return ContentDraft(
        platform=request.platform,
        title=title,
        body=body,
        hashtags=hashtags,
        source_references=list(request.source_urls),
        voice_profile=voice.model_copy(deep=True),
        character_count=len(body),
    )


def generate_content(request: ContentGenerationRequest) -> ContentDraft:
    """Generate from supplied facts only, without network access or paid APIs.

    Known tones select an opening; custom tones use a neutral opening. Audience
    is rendered explicitly. Free-form style instructions require an LLM.
    """
    openings = {
        "professional": "Key insights",
        "friendly": "Let's explore",
        "casual": "Let's talk about",
        "enthusiastic": "Excited to explore",
        "formal": "Overview",
    }
    opening = openings.get(request.voice_profile.tone.casefold(), "Overview")
    introduction = f"{opening}: {request.topic}"
    audience = f"For {request.voice_profile.audience}."
    points = "\n".join(f"- {point}" for point in request.key_points)
    if request.platform == ContentPlatform.NEWSLETTER:
        body = f"## {introduction}\n\n{audience}"
        if points:
            body += f"\n\n### Key points\n\n{points}"
    else:
        body = f"{introduction}\n\n{audience}"
        if points:
            body += f"\n\n{points}"
    return _build_draft(request, body)


def generate_with_provider(
    request: ContentGenerationRequest, provider: LLMProvider | None = None
) -> ContentDraft:
    """Use an explicitly authorized provider; fall back on errors or invalid text.

    Callers must authorize sending the request to their chosen provider. The
    HTTP API uses only deterministic generation. Provider text is unverified.
    """
    fallback = generate_content(request)
    if provider is None:
        return fallback
    try:
        response = provider.generate(
            LLMRequest(
                messages=[
                    LLMMessage(
                        role="system",
                        content=(
                            "Write only a content body using supplied facts and voice. "
                            "Follow style_guidelines. Do not invent facts or hashtags, "
                            "or append signature_closing; those are added locally."
                        ),
                    ),
                    LLMMessage(role="user", content=request.model_dump_json()),
                ]
            )
        )
        if not response.content.strip():
            raise ValueError("Empty provider output.")
        return _build_draft(request, response.content)
    except Exception:
        # Provider failures must not log private prompts or exception messages.
        get_logger("content.generator").warning(
            "Content provider failed; using deterministic generation."
        )
        return fallback
