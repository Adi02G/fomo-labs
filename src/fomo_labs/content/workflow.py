"""Pure editorial transitions; no persistence or publishing side effects."""

from types import MappingProxyType

from fomo_labs.content.schemas import ContentDraft, ContentEditRequest, DraftStatus

ALLOWED_STATUS_TRANSITIONS = MappingProxyType(
    {
        DraftStatus.DRAFT: frozenset({DraftStatus.IN_REVIEW}),
        DraftStatus.IN_REVIEW: frozenset(
            {
                DraftStatus.APPROVED,
                DraftStatus.REJECTED,
                DraftStatus.NEEDS_REVISION,
            }
        ),
        DraftStatus.APPROVED: frozenset({DraftStatus.NEEDS_REVISION}),
        DraftStatus.REJECTED: frozenset({DraftStatus.NEEDS_REVISION}),
        DraftStatus.NEEDS_REVISION: frozenset(
            {DraftStatus.DRAFT, DraftStatus.IN_REVIEW}
        ),
    }
)


def apply_edit(
    draft: ContentDraft,
    title: str | None = None,
    body: str | None = None,
    status: DraftStatus | None = None,
    revision_notes: str | None = None,
) -> ContentDraft:
    """Return a validated independent draft with its version increased by one.

    Null means unchanged. Same-state edits are allowed. Editing approved text
    automatically requests revision; changed text cannot be approved in one step.
    """
    edit = ContentEditRequest(
        draft=draft,
        title=title,
        body=body,
        status=status,
        revision_notes=revision_notes,
    )
    data = draft.model_dump()
    for field in ("title", "body", "revision_notes"):
        value = getattr(edit, field)
        if value is not None:
            data[field] = value
    changed = data["title"] != draft.title or data["body"] != draft.body
    target = edit.status or draft.status
    if changed and target == DraftStatus.APPROVED:
        if edit.status is not None:
            raise ValueError("Changed content must be reviewed before approval.")
        target = DraftStatus.NEEDS_REVISION
    if (
        target != draft.status
        and target not in ALLOWED_STATUS_TRANSITIONS[draft.status]
    ):
        raise ValueError("Invalid draft status transition.")
    data.update(
        status=target, version=draft.version + 1, character_count=len(data["body"])
    )
    return ContentDraft.model_validate(data)
