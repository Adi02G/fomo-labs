"""Comprehensive offline tests for Task 2.8 discovery persistence."""

import hashlib
import itertools
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import IntegrityError, OperationalError, StatementError
from sqlalchemy.orm import sessionmaker

from fomo_labs.database import (
    DiscoveredItem,
    DiscoveredItemSource,
    DiscoveryRecord,
    DiscoveryRepository,
    PersistenceError,
    PersistenceSummary,
    create_database_engine,
    init_database,
)
from fomo_labs.database import models as db_models
from fomo_labs.database import repository as db_repository
from fomo_labs.database.repository import (
    MAX_DESCRIPTION_LENGTH,
    compute_content_fingerprint,
    normalize_stored_description,
)
from fomo_labs.models import ContentCategory, ContentItem, ContentType, SourceType

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
IST = timezone(timedelta(hours=5, minutes=30))


def _make_record(
    *,
    title: str = "Open Source LLM Tools",
    description: str | None = "Local-first tooling release.",
    source_name: str = "Example RSS",
    source_type: SourceType = SourceType.RSS,
    source_url: str = "https://example.com/post?utm_source=rss",
    category: ContentCategory = ContentCategory.AI,
    content_type: ContentType = ContentType.ARTICLE,
    published_at: datetime | None = T0 - timedelta(hours=2),
    discovered_at: datetime = T0,
) -> DiscoveryRecord:
    return DiscoveryRecord(
        item=ContentItem(
            title=title,
            description=description,
            source_name=source_name,
            source_url=source_url,
            category=category,
            content_type=content_type,
            published_at=published_at,
            discovered_at=discovered_at,
        ),
        source_type=source_type,
    )


def _sqlite_session_factory(url: str = "sqlite:///:memory:"):
    eng = create_database_engine(url)
    init_database(eng)
    factory = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
    return eng, factory


def test_schema_utc_datetime_check_constraint_and_cascade_delete() -> None:
    """UTCDateTime enforces aware UTC; CHECK >= 1 and FK CASCADE work on SQLite."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            rec = _make_record(
                published_at=(T0 - timedelta(hours=1)).astimezone(IST),
                discovered_at=T0.astimezone(IST),
            )
            summary = repo.record_discoveries([rec])
            assert summary.persisted is True

            item = session.scalars(select(DiscoveredItem)).one()
            assert item.published_at is not None
            assert item.published_at.tzinfo == UTC
            assert item.published_at == T0 - timedelta(hours=1)
            assert item.first_seen_at.tzinfo == UTC
            assert item.first_seen_at == T0
            assert item.last_seen_at.tzinfo == UTC
            assert item.created_at.tzinfo == UTC
            assert item.updated_at.tzinfo == UTC

            # Naive datetime bind must fail loudly.
            bad_item = DiscoveredItem(
                canonical_url_hash="a" * 64,
                canonical_url="https://example.com/naive",
                original_url="https://example.com/naive",
                title="Naive",
                first_source_name="S",
                first_source_type="rss",
                category="ai",
                content_type="article",
                first_seen_at=datetime(2026, 12, 24, 12, 0, 0),
                last_seen_at=T0,
                discovery_count=1,
                created_at=T0,
                updated_at=T0,
            )
            session.add(bad_item)
            with pytest.raises(StatementError, match="timezone-aware"):
                session.commit()
            session.rollback()

            # CHECK (discovery_count >= 1) enforced by SQLite.
            zero_count = DiscoveredItem(
                canonical_url_hash="b" * 64,
                canonical_url="https://example.com/zero",
                original_url="https://example.com/zero",
                title="Zero",
                first_source_name="S",
                first_source_type="rss",
                category="ai",
                content_type="article",
                first_seen_at=T0,
                last_seen_at=T0,
                discovery_count=0,
                created_at=T0,
                updated_at=T0,
            )
            session.add(zero_count)
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            # Foreign key ON DELETE CASCADE removes child sightings.
            assert len(session.scalars(select(DiscoveredItemSource)).all()) == 1
            session.delete(session.scalars(select(DiscoveredItem)).one())
            session.commit()
            assert session.scalars(select(DiscoveredItemSource)).all() == []
    finally:
        eng.dispose()


def test_content_fingerprint_known_vector_normalization_and_boundaries() -> None:
    """Fingerprint uses versioned UTF-8 length-prefixed SHA-256 with NFKC+casefold."""
    title = "  Ｈｅｌｌｏ\t\nWORLD  "
    desc = "  Alpha   Beta\nGamma  "
    expected_payload = b"v1\x0011:hello world\x0016:alpha beta gamma"
    expected_hash = hashlib.sha256(expected_payload).hexdigest()
    assert compute_content_fingerprint(title, desc) == expected_hash

    # Missing, empty, and whitespace-only descriptions yield identical digests.
    fp_none = compute_content_fingerprint("Title", None)
    fp_empty = compute_content_fingerprint("Title", "")
    fp_spaces = compute_content_fingerprint("Title", "   \t\n  ")
    assert fp_none == fp_empty == fp_spaces

    # Length-prefix prevents delimiter ambiguity.
    assert compute_content_fingerprint("a\0b", "c") != compute_content_fingerprint(
        "a", "b\0c"
    )

    # Description > MAX_DESCRIPTION_LENGTH matches recomputed stored column.
    long_desc = "  " + ("X" * 1200) + "  "
    stored = normalize_stored_description(long_desc)
    assert stored is not None
    assert len(stored) == MAX_DESCRIPTION_LENGTH
    assert compute_content_fingerprint("Same Title", long_desc) == (
        compute_content_fingerprint("Same Title", stored)
    )


def test_intra_run_field_by_field_merge_is_permutation_invariant() -> None:
    """All permutations of duplicates produce identical merged row and fingerprint."""
    rec_anchor = _make_record(
        title="Canonical Launch Announcement",
        description=None,
        source_name="Alpha RSS",
        source_type=SourceType.RSS,
        source_url="https://example.com/item?utm_source=a",
        category=ContentCategory.OTHER,
        content_type=ContentType.ARTICLE,
        published_at=T0 - timedelta(hours=5),
        discovered_at=T0 + timedelta(minutes=2),
    )
    rec_rich = _make_record(
        title="Short Title",
        description=(
            "A much richer, detailed description carried by a duplicate collector."
        ),
        source_name="Beta HN",
        source_type=SourceType.HACKER_NEWS,
        source_url="https://example.com/item?ref=hn",
        category=ContentCategory.AI,
        content_type=ContentType.DISCUSSION,
        published_at=T0 - timedelta(hours=3),
        discovered_at=T0 + timedelta(minutes=1),
    )
    rec_paper = _make_record(
        title="Paper Link",
        description="Tiny.",
        source_name="Gamma arXiv",
        source_type=SourceType.ARXIV,
        source_url="https://example.com/item?utm_medium=feed",
        category=ContentCategory.RESEARCH,
        content_type=ContentType.RESEARCH_PAPER,
        published_at=T0 - timedelta(hours=6),
        discovered_at=T0,
    )

    snapshots = set()
    for perm in itertools.permutations([rec_anchor, rec_rich, rec_paper]):
        eng, factory = _sqlite_session_factory()
        try:
            with factory() as session:
                repo = DiscoveryRepository(session)
                summary = repo.record_discoveries(list(perm))
                assert summary.persisted is True
                assert summary.input_record_count == 3
                assert summary.unique_item_count == 1
                assert summary.new_item_count == 1
                assert summary.new_source_sighting_count == 3
                assert summary.updated_source_sighting_count == 0

                item = session.scalars(select(DiscoveredItem)).one()
                assert item.description == rec_rich.item.description
                assert item.published_at == T0 - timedelta(hours=6)
                assert item.first_seen_at == T0
                assert item.last_seen_at == T0 + timedelta(minutes=2)
                assert item.category == ContentCategory.RESEARCH.value
                assert item.content_type == ContentType.RESEARCH_PAPER.value
                assert item.content_fingerprint == compute_content_fingerprint(
                    item.title, item.description
                )
                snapshots.add(
                    (
                        item.canonical_url,
                        item.original_url,
                        item.title,
                        item.description,
                        item.first_source_name,
                        item.first_source_type,
                        item.category,
                        item.content_type,
                        item.published_at,
                        item.first_seen_at,
                        item.last_seen_at,
                        item.content_fingerprint,
                    )
                )
        finally:
            eng.dispose()

    assert len(snapshots) == 1


def test_cross_run_merge_rules_protect_attribution_and_quality() -> None:
    """Cross-run merges never downgrade quality or overwrite first-source identity."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            initial = _make_record(
                title="Initial Title",
                description="Comprehensive initial excerpt with useful context.",
                source_name="First RSS",
                source_type=SourceType.RSS,
                source_url="https://example.com/article?utm_source=first",
                category=ContentCategory.OTHER,
                content_type=ContentType.ARTICLE,
                published_at=T0 - timedelta(hours=2),
                discovered_at=T0,
            )
            repo.record_discoveries([initial])

            # Different source tries to overwrite title/desc -> ignored;
            # category other -> ai and earlier published_at DO upgrade.
            other_src = _make_record(
                title="Different Source Title",
                description="Even longer description from a non-first source." * 3,
                source_name="Other HN",
                source_type=SourceType.HACKER_NEWS,
                source_url="https://example.com/article?ref=hn",
                category=ContentCategory.AI,
                content_type=ContentType.REPOSITORY,
                published_at=T0 - timedelta(hours=4),
                discovered_at=T0 + timedelta(minutes=10),
            )
            s2 = repo.record_discoveries([other_src])
            assert s2.updated_item_count == 1
            assert s2.new_source_sighting_count == 1

            item = session.scalars(select(DiscoveredItem)).one()
            assert item.first_source_name == "First RSS"
            assert item.first_source_type == "rss"
            assert item.original_url == "https://example.com/article?utm_source=first"
            assert item.title == "Initial Title"
            assert item.description == (
                "Comprehensive initial excerpt with useful context."
            )
            assert item.category == "ai"
            assert item.content_type == "repository"
            assert item.published_at == T0 - timedelta(hours=4)
            assert item.first_seen_at == T0
            assert item.last_seen_at == T0 + timedelta(minutes=10)
            assert item.discovery_count == 2
            session.rollback()

            # First source with None or SHORTER description must NOT downgrade.
            shorter_fs = _make_record(
                title="Initial Title",
                description="Short.",
                source_name="first rss",  # normalized match
                source_type=SourceType.RSS,
                source_url="https://example.com/article?utm_source=first",
                category=ContentCategory.OTHER,
                content_type=ContentType.OTHER,
                published_at=T0 - timedelta(hours=1),
                discovered_at=T0 + timedelta(minutes=20),
            )
            s3 = repo.record_discoveries([shorter_fs])
            assert s3.seen_item_count == 1
            assert s3.updated_item_count == 0
            item = session.scalars(select(DiscoveredItem)).one()
            assert item.description == (
                "Comprehensive initial excerpt with useful context."
            )
            assert item.category == "ai"
            assert item.content_type == "repository"
            assert item.published_at == T0 - timedelta(hours=4)
            session.rollback()

            # First source with longer description & typo-fixed title DOES update.
            expanded_fs = _make_record(
                title="Initial Title!",
                description=(
                    "Comprehensive initial excerpt with useful context and new details."
                ),
                source_name="First RSS",
                source_type=SourceType.RSS,
                source_url="https://example.com/article?utm_source=first",
                category=ContentCategory.STARTUPS,
                content_type=ContentType.DISCUSSION,
                published_at=T0 - timedelta(hours=4),
                discovered_at=T0 + timedelta(minutes=30),
            )
            s4 = repo.record_discoveries([expanded_fs])
            assert s4.updated_item_count == 1
            item = session.scalars(select(DiscoveredItem)).one()
            assert item.title == "Initial Title!"
            assert item.description is not None
            assert item.description.endswith("and new details.")
            assert item.category == "ai"  # non-other never replaced
            assert item.content_type == "repository"  # never downgraded
            assert item.content_fingerprint == compute_content_fingerprint(
                item.title, item.description
            )
    finally:
        eng.dispose()


def test_counting_semantics_all_six_scenarios_and_invariants() -> None:
    """Verify all six worked examples and bonus duplicate second-run scenario."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            rss_rec = _make_record(
                source_name="RSS A",
                source_type=SourceType.RSS,
                source_url="https://example.com/a?utm_source=1",
                description=None,
                category=ContentCategory.OTHER,
                discovered_at=T0,
            )
            # Scenario 1: First discovery.
            s1 = repo.record_discoveries([rss_rec])
            assert (
                s1.persisted,
                s1.input_record_count,
                s1.unique_item_count,
                s1.new_item_count,
                s1.seen_item_count,
                s1.updated_item_count,
                s1.new_source_sighting_count,
                s1.updated_source_sighting_count,
            ) == (True, 1, 1, 1, 0, 0, 1, 0)

            # Scenario 2: Rediscovery from same source, newer timestamp only.
            s2 = repo.record_discoveries(
                [
                    rss_rec.model_copy(
                        update={
                            "item": rss_rec.item.model_copy(
                                update={"discovered_at": T0 + timedelta(minutes=5)}
                            )
                        }
                    )
                ]
            )
            assert (
                s2.new_item_count,
                s2.seen_item_count,
                s2.updated_item_count,
                s2.new_source_sighting_count,
                s2.updated_source_sighting_count,
            ) == (0, 1, 0, 0, 1)

            # Scenario 3: New source sighting without item metadata change.
            hn_rec = _make_record(
                source_name="HN",
                source_type=SourceType.HACKER_NEWS,
                source_url="https://example.com/a?ref=hn",
                description=None,
                category=ContentCategory.OTHER,
                discovered_at=T0 + timedelta(minutes=10),
            )
            s3 = repo.record_discoveries([hn_rec])
            assert (
                s3.new_item_count,
                s3.seen_item_count,
                s3.updated_item_count,
                s3.new_source_sighting_count,
                s3.updated_source_sighting_count,
            ) == (0, 1, 0, 1, 0)

            # Scenario 5: Existing item with improved metadata.
            improved = _make_record(
                source_name="RSS A",
                source_type=SourceType.RSS,
                source_url="https://example.com/a?utm_source=1",
                description="Filled excerpt.",
                category=ContentCategory.AI,
                discovered_at=T0 + timedelta(minutes=15),
            )
            s5 = repo.record_discoveries([improved])
            assert (
                s5.new_item_count,
                s5.seen_item_count,
                s5.updated_item_count,
                s5.new_source_sighting_count,
                s5.updated_source_sighting_count,
            ) == (0, 0, 1, 0, 1)

            # Scenario 6: Existing item with no meaningful changes.
            s6 = repo.record_discoveries(
                [
                    rss_rec.model_copy(
                        update={
                            "item": rss_rec.item.model_copy(
                                update={"discovered_at": T0 + timedelta(minutes=20)}
                            )
                        }
                    )
                ]
            )
            assert (
                s6.new_item_count,
                s6.seen_item_count,
                s6.updated_item_count,
                s6.new_source_sighting_count,
                s6.updated_source_sighting_count,
            ) == (0, 1, 0, 0, 1)

            # Bonus: Multi-source + duplicate in a subsequent run.
            arxiv_rec = _make_record(
                source_name="arXiv",
                source_type=SourceType.ARXIV,
                source_url="https://example.com/a?ref=arxiv",
                description=None,
                category=ContentCategory.OTHER,
                discovered_at=T0 + timedelta(minutes=25),
            )
            s_bonus = repo.record_discoveries([rss_rec, arxiv_rec, rss_rec])
            assert (
                s_bonus.input_record_count,
                s_bonus.unique_item_count,
                s_bonus.seen_item_count,
                s_bonus.new_source_sighting_count,
                s_bonus.updated_source_sighting_count,
            ) == (3, 1, 1, 1, 1)

            # Scenario 4: First run of item B with RSS, HN, and duplicate RSS.
            b_rss = _make_record(
                source_name="RSS A",
                source_type=SourceType.RSS,
                source_url="https://example.com/b?utm_source=1",
            )
            b_hn = _make_record(
                source_name="HN",
                source_type=SourceType.HACKER_NEWS,
                source_url="https://example.com/b?ref=hn",
            )
            s4 = repo.record_discoveries([b_rss, b_hn, b_rss])
            assert (
                s4.input_record_count,
                s4.unique_item_count,
                s4.new_item_count,
                s4.seen_item_count,
                s4.updated_item_count,
                s4.new_source_sighting_count,
                s4.updated_source_sighting_count,
            ) == (3, 1, 1, 0, 0, 2, 0)

        with pytest.raises(ValidationError):
            PersistenceSummary(
                persisted=True,
                input_record_count=1,
                unique_item_count=1,
                new_item_count=1,
                seen_item_count=1,
                updated_item_count=0,
                new_source_sighting_count=1,
                updated_source_sighting_count=0,
            )
    finally:
        eng.dispose()


def test_empty_batch_performs_zero_db_io_and_leaves_session_reusable() -> None:
    """record_discoveries([]) must not open a transaction or emit any SQL."""
    eng, factory = _sqlite_session_factory()
    executed_sql: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        executed_sql.append(statement)

    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            # Seed one row to confirm existing records remain untouched.
            repo.record_discoveries([_make_record()])
            executed_sql.clear()

            event.listen(eng, "before_cursor_execute", _capture_sql)
            try:
                with patch.object(
                    session, "connection", wraps=session.connection
                ) as spy_conn:
                    summary = repo.record_discoveries([])
                spy_conn.assert_not_called()
            finally:
                event.remove(eng, "before_cursor_execute", _capture_sql)

            assert summary.persisted is False
            assert summary.input_record_count == 0
            assert summary.unique_item_count == 0
            assert executed_sql == []
            assert session.in_transaction() is False

            # Same session must remain reusable for a subsequent non-empty write.
            after = repo.record_discoveries(
                [_make_record(source_url="https://example.com/post-2")]
            )
            assert after.new_item_count == 1
            assert len(session.scalars(select(DiscoveredItem)).all()) == 2
    finally:
        eng.dispose()


def test_hash_collision_defense_vs_legitimate_tracking_variants() -> None:
    """Tracking variants succeed; genuine canonical/original mismatches fail."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            r1 = _make_record(source_url="https://example.com/x?utm_source=a")
            r2 = _make_record(
                source_name="HN",
                source_type=SourceType.HACKER_NEWS,
                source_url="https://example.com/x?ref=hn",
            )
            summary = repo.record_discoveries([r1, r2])
            assert summary.unique_item_count == 1
            assert summary.new_source_sighting_count == 2

            # Force canonical_url hash collision against stored row.
            stored_item = session.scalars(select(DiscoveredItem)).one()
            stored_canon_hash = stored_item.canonical_url_hash
            session.rollback()

            real_sha = db_repository._sha256_hex

            def _collide_canon(val: str) -> str:
                if val == "https://example.com/other":
                    return stored_canon_hash
                return real_sha(val)

            with (
                patch.object(db_repository, "_sha256_hex", side_effect=_collide_canon),
                pytest.raises(PersistenceError, match="collision"),
            ):
                repo.record_discoveries(
                    [_make_record(source_url="https://example.com/other")]
                )
            assert session.in_transaction() is False

            # Force original_url hash collision on a second source sighting.
            item = session.scalars(select(DiscoveredItem)).one()
            real_hash = hashlib.sha256(b"https://example.com/x").hexdigest()
            assert item.canonical_url_hash == real_hash

            fake_orig_hash = "e" * 64
            session.add(
                DiscoveredItemSource(
                    item_id=item.id,
                    source_name="HN",
                    normalized_source_name="hn",
                    source_type="hacker_news",
                    original_url_hash=fake_orig_hash,
                    original_url="https://example.com/different-raw",
                    first_seen_at=T0,
                    last_seen_at=T0,
                    discovery_count=1,
                )
            )
            session.commit()

            def _collide_orig(val: str) -> str:
                if val == "https://example.com/x?ref=hn2":
                    return fake_orig_hash
                return real_sha(val)

            with (
                patch.object(db_repository, "_sha256_hex", side_effect=_collide_orig),
                pytest.raises(PersistenceError, match="Original URL hash"),
            ):
                repo.record_discoveries(
                    [
                        _make_record(
                            source_name="HN",
                            source_type=SourceType.HACKER_NEWS,
                            source_url="https://example.com/x?ref=hn2",
                        )
                    ]
                )
            assert session.in_transaction() is False
    finally:
        eng.dispose()


def test_begin_immediate_uses_exact_enlisted_session_connection() -> None:
    """BEGIN IMMEDIATE and all batch SQL execute on one exact enlisted connection."""
    eng, factory = _sqlite_session_factory()
    recorded: list[tuple[int, str]] = []
    checkouts: list[int] = []

    def _on_checkout(_dbapi_conn, _conn_record, _conn_proxy) -> None:
        checkouts.append(id(_dbapi_conn))

    def _on_execute(conn, _cursor, statement, _params, _ctx, _executemany) -> None:
        recorded.append((id(conn), statement.strip()))

    event.listen(eng, "checkout", _on_checkout)
    event.listen(eng, "before_cursor_execute", _on_execute)
    try:
        with factory() as session:
            checkouts.clear()
            recorded.clear()
            repo = DiscoveryRepository(session)
            summary = repo.record_discoveries([_make_record()])
            assert summary.new_item_count == 1
    finally:
        event.remove(eng, "checkout", _on_checkout)
        event.remove(eng, "before_cursor_execute", _on_execute)
        eng.dispose()

    assert len(checkouts) == 1
    assert recorded, "Expected SQL statements to be recorded."
    conn_ids = {cid for cid, _ in recorded}
    assert len(conn_ids) == 1
    assert recorded[0][1] == "BEGIN IMMEDIATE"
    assert not any(stmt.upper() == "BEGIN" for _, stmt in recorded)


def test_idle_session_contract_preserves_caller_transaction_and_dirty_state() -> None:
    """Non-idle session raises PersistenceError without rolling back or flushing."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            repo.record_discoveries([_make_record()])

            # Active transaction.
            session.execute(select(DiscoveredItem)).all()
            assert session.in_transaction() is True
            with pytest.raises(PersistenceError, match="idle session"):
                repo.record_discoveries([_make_record(source_url="https://ex.com/2")])
            assert session.in_transaction() is True
            session.rollback()

            # Pending dirty object.
            item = session.scalars(select(DiscoveredItem)).one()
            item.title = "Caller Uncommitted Edit"
            assert session.dirty
            with pytest.raises(PersistenceError, match="idle session"):
                repo.record_discoveries([_make_record(source_url="https://ex.com/3")])
            assert item.title == "Caller Uncommitted Edit"
            assert session.dirty
            session.rollback()

            # Pending new object.
            session.add(
                DiscoveredItem(
                    canonical_url_hash="c" * 64,
                    canonical_url="https://example.com/pending",
                    original_url="https://example.com/pending",
                    title="Pending",
                    first_source_name="S",
                    first_source_type="rss",
                    category="ai",
                    content_type="article",
                    first_seen_at=T0,
                    last_seen_at=T0,
                    discovery_count=1,
                    created_at=T0,
                    updated_at=T0,
                )
            )
            assert session.new
            with pytest.raises(PersistenceError, match="idle session"):
                repo.record_discoveries([_make_record(source_url="https://ex.com/4")])
            assert session.new
            session.rollback()
    finally:
        eng.dispose()


def test_lock_retry_recovery_exhaustion_and_mid_batch_rollback() -> None:
    """Transient SQLite locks retry safely; persistent/non-lock errors roll back."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            real_load = repo._load_existing_items
            calls = 0

            def _flaky_load(hashes, *, is_postgres):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OperationalError(
                        "SELECT", {}, Exception("database is locked")
                    )
                return real_load(hashes, is_postgres=is_postgres)

            with (
                patch.object(repo, "_load_existing_items", side_effect=_flaky_load),
                patch.object(db_repository.time, "sleep"),
            ):
                summary = repo.record_discoveries([_make_record()])
            assert calls == 2
            assert summary.new_item_count == 1
            assert session.in_transaction() is False

            # Exhaust all 3 retry attempts -> zero partial rows, session reusable.
            def _always_locked(_hashes, *, is_postgres):
                del is_postgres
                raise OperationalError("SELECT", {}, Exception("database is locked"))

            with (
                patch.object(repo, "_load_existing_items", side_effect=_always_locked),
                patch.object(db_repository.time, "sleep"),
                pytest.raises(PersistenceError, match="Failed to persist"),
            ):
                repo.record_discoveries(
                    [_make_record(source_url="https://example.com/locked")]
                )
            assert session.in_transaction() is False
            assert len(session.scalars(select(DiscoveredItem)).all()) == 1
            session.rollback()

            # Non-lock mid-batch error rolls back partial item & sighting inserts.
            real_load_sightings = repo._load_existing_sightings

            def _boom_sightings(item_ids, *, is_postgres):
                del item_ids, is_postgres
                raise OperationalError("SELECT", {}, Exception("disk i/o error"))

            with (
                patch.object(
                    repo, "_load_existing_sightings", side_effect=_boom_sightings
                ),
                pytest.raises(PersistenceError, match="Failed to persist"),
            ):
                repo.record_discoveries(
                    [_make_record(source_url="https://example.com/mid-fail")]
                )
            assert session.in_transaction() is False
            # Confirm zero partial rows persisted.
            assert len(session.scalars(select(DiscoveredItem)).all()) == 1
            session.rollback()

            # Confirm exact same session succeeds immediately afterward.
            repo._load_existing_sightings = real_load_sightings  # type: ignore[method-assign]
            ok = repo.record_discoveries(
                [_make_record(source_url="https://example.com/recovered")]
            )
            assert ok.new_item_count == 1
    finally:
        eng.dispose()


def test_seen_history_releases_own_snapshot_and_preserves_caller_tx() -> None:
    """get_recent_seen_history() enables read->write on one session cleanly."""
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            repo.record_discoveries([_make_record()])

            history = repo.get_recent_seen_history(limit=10)
            assert len(history) == 1
            assert isinstance(history[0], ContentItem)
            assert session.in_transaction() is False

            # Immediate write on same session must succeed.
            s2 = repo.record_discoveries(
                [_make_record(source_url="https://example.com/second")]
            )
            assert s2.new_item_count == 1

            # Caller-owned transaction stays active.
            session.execute(select(DiscoveredItem)).all()
            assert session.in_transaction() is True
            assert len(repo.get_recent_seen_history(limit=5)) == 2
            assert session.in_transaction() is True
            session.rollback()

            with pytest.raises(ValueError, match="limit"):
                repo.get_recent_seen_history(limit=0)
            with pytest.raises(ValueError, match="limit"):
                repo.get_recent_seen_history(limit=501)
            with pytest.raises(ValueError, match="limit"):
                repo.get_recent_seen_history(limit=True)  # type: ignore[arg-type]
    finally:
        eng.dispose()


def test_file_backed_sqlite_writer_serialization_and_thread_concurrency(
    tmp_path: Path,
) -> None:
    """Concurrent threads serialize cleanly on file-backed SQLite with exact counts."""
    db_file = tmp_path / "concurrent.db"
    eng, factory = _sqlite_session_factory(f"sqlite:///{db_file}")
    try:
        # 1. Explicit writer serialization against a held BEGIN IMMEDIATE lock.
        lock_acquired = threading.Event()
        release_lock = threading.Event()
        writer_errors: list[BaseException] = []

        def _hold_write_lock() -> None:
            raw_conn = sqlite3.connect(str(db_file), isolation_level=None)
            try:
                raw_conn.execute("BEGIN IMMEDIATE")
                lock_acquired.set()
                release_lock.wait(timeout=5.0)
                raw_conn.execute("COMMIT")
            finally:
                raw_conn.close()

        def _delayed_writer() -> None:
            try:
                with factory() as session:
                    DiscoveryRepository(session).record_discoveries(
                        [_make_record(source_url="https://example.com/serialized")]
                    )
            except BaseException as exc:  # pragma: no cover - assertion target
                writer_errors.append(exc)

        holder = threading.Thread(target=_hold_write_lock)
        holder.start()
        assert lock_acquired.wait(timeout=5.0)
        writer = threading.Thread(target=_delayed_writer)
        writer.start()
        time.sleep(0.1)
        release_lock.set()
        holder.join(timeout=5.0)
        writer.join(timeout=5.0)
        assert writer_errors == []

        # 2. Five threads inserting identical and overlapping batches via Barrier.
        num_threads = 5
        barrier = threading.Barrier(num_threads)
        errors: list[BaseException] = []

        def _worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                with factory() as session:
                    DiscoveryRepository(session).record_discoveries(
                        [
                            _make_record(
                                source_name="Shared RSS",
                                source_type=SourceType.RSS,
                                source_url="https://example.com/shared?utm_source=1",
                            ),
                            _make_record(
                                source_name=f"Worker {idx}",
                                source_type=SourceType.HACKER_NEWS,
                                source_url=f"https://example.com/shared?ref=w{idx}",
                            ),
                        ]
                    )
            except BaseException as exc:  # pragma: no cover - assertion target
                errors.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in range(num_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert errors == []
        with factory() as session:
            shared = session.scalars(
                select(DiscoveredItem).where(
                    DiscoveredItem.canonical_url == "https://example.com/shared"
                )
            ).one()
            assert shared.discovery_count == num_threads
            sightings = session.scalars(
                select(DiscoveredItemSource).where(
                    DiscoveredItemSource.item_id == shared.id
                )
            ).all()
            assert len(sightings) == 1 + num_threads
            shared_rss = next(
                s for s in sightings if s.normalized_source_name == "shared rss"
            )
            assert shared_rss.discovery_count == num_threads
    finally:
        eng.dispose()


def test_multiprocess_init_database_and_failure_not_cached(tmp_path: Path) -> None:
    """Simultaneous subprocess init creates tables safely; failed init not cached."""
    db_file = tmp_path / "mp_init.db"
    script = (
        "from fomo_labs.database import create_database_engine, init_database; "
        f"eng = create_database_engine('sqlite:///{db_file.as_posix()}'); "
        "init_database(eng); "
        "eng.dispose()"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, err

    eng = create_database_engine(f"sqlite:///{db_file}")
    try:
        inspector = inspect(eng)
        assert inspector.has_table("discovered_items")
        assert inspector.has_table("discovered_item_sources")
    finally:
        eng.dispose()

    # Failed initialization must NOT be cached in _INITIALIZED_ENGINES.
    bad_eng = create_database_engine("sqlite:///:memory:")
    try:
        with (
            patch.object(
                db_models,
                "_init_sqlite",
                side_effect=OperationalError("DDL", {}, Exception("boom")),
            ),
            pytest.raises(OperationalError),
        ):
            init_database(bad_eng)
        assert bad_eng not in db_models._INITIALIZED_ENGINES

        # Subsequent call succeeds cleanly and caches.
        init_database(bad_eng)
        assert bad_eng in db_models._INITIALIZED_ENGINES
    finally:
        bad_eng.dispose()


def test_postgresql_advisory_lock_and_for_update_savepoint_paths() -> None:
    """Verify PostgreSQL advisory lock init and FOR UPDATE + savepoint handling."""
    mock_conn = MagicMock()
    mock_engine = MagicMock()
    mock_engine.dialect.name = "postgresql"
    mock_engine.begin.return_value.__enter__.return_value = mock_conn

    with patch.object(db_models.Base.metadata, "create_all") as mock_create_all:
        init_database(mock_engine)

    executed_sql = str(mock_conn.execute.call_args.args[0])
    assert "pg_advisory_xact_lock" in executed_sql
    mock_create_all.assert_called_once()

    # Verify PostgreSQL savepoint IntegrityError recovery inside record_discoveries.
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            # Pre-seed row so savepoint fallback query finds the winner.
            repo = DiscoveryRepository(session)
            repo.record_discoveries([_make_record()])
            existing = session.scalars(select(DiscoveredItem)).one()
            session.rollback()

            pg_conn = MagicMock()
            pg_conn.dialect.name = "postgresql"
            orig_scalars = session.scalars
            first_item_query = True

            def _fake_scalars(stmt):
                nonlocal first_item_query
                sql = str(stmt)
                if (
                    "discovered_items" in sql
                    and "FOR UPDATE" in sql
                    and first_item_query
                ):
                    first_item_query = False
                    mock_res = MagicMock()
                    mock_res.all.return_value = []
                    return mock_res
                return orig_scalars(stmt)

            orig_flush = session.flush
            raised_once = False

            def _conflict_once():
                nonlocal raised_once
                if not raised_once:
                    raised_once = True
                    raise IntegrityError("INSERT", {}, Exception("duplicate key"))
                return orig_flush()

            with (
                patch.object(session, "connection", return_value=pg_conn),
                patch.object(session, "scalars", side_effect=_fake_scalars),
                patch.object(session, "flush", side_effect=_conflict_once),
                patch.object(session, "commit"),
                patch.object(session, "begin_nested") as mock_nested,
            ):
                mock_nested.return_value.__enter__.return_value = None
                mock_nested.return_value.__exit__.return_value = False
                summary = repo.record_discoveries([_make_record()])

            assert mock_nested.called
            assert summary.seen_item_count == 1
            assert existing.discovery_count >= 2
    finally:
        eng.dispose()


def test_postgresql_non_unique_integrity_error_is_not_masked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When savepoint recovery finds no conflicting row, re-raise IntegrityError."""
    # 1. Item savepoint recovery path.
    eng, factory = _sqlite_session_factory()
    try:
        with factory() as session:
            repo = DiscoveryRepository(session)
            pg_conn = MagicMock()
            pg_conn.dialect.name = "postgresql"
            mock_res = MagicMock()
            mock_res.all.return_value = []
            mock_res.one_or_none.return_value = None
            injected_item_error = IntegrityError(
                "INSERT", {}, Exception("check failed")
            )

            with (
                caplog.at_level(
                    logging.WARNING, logger="fomo_labs.database.repository"
                ),
                patch.object(session, "connection", return_value=pg_conn),
                patch.object(session, "scalars", return_value=mock_res),
                patch.object(session, "flush", side_effect=injected_item_error),
                patch.object(session, "begin_nested") as mock_nested,
                pytest.raises(PersistenceError, match="Failed to persist") as exc_info,
            ):
                mock_nested.return_value.__enter__.return_value = None
                mock_nested.return_value.__exit__.return_value = False
                repo.record_discoveries([_make_record()])

            mock_nested.assert_called_once()
            mock_res.one_or_none.assert_called_once()
            assert exc_info.value.__cause__ is injected_item_error
            assert "IntegrityError" in caplog.text
            assert "NoResultFound" not in caplog.text
            assert session.in_transaction() is False
    finally:
        eng.dispose()

    # 2. Source-sighting savepoint recovery path.
    caplog.clear()
    eng2, factory2 = _sqlite_session_factory()
    try:
        with factory2() as session:
            repo = DiscoveryRepository(session)
            repo.record_discoveries([_make_record()])
            seeded_item_id = session.scalars(select(DiscoveredItem.id)).one()
            session.rollback()

            pg_conn = MagicMock()
            pg_conn.dialect.name = "postgresql"
            orig_scalars = session.scalars
            injected_sighting_error = IntegrityError(
                "INSERT", {}, Exception("fk failed")
            )
            flush_failed = False
            sighting_recovery_reached = False
            item_lookup_matched = False
            recovery_res = MagicMock()
            recovery_res.one_or_none.return_value = None

            def _is_table_for_update(stmt: object, table_name: str) -> bool:
                froms = getattr(stmt, "get_final_froms", None)
                if froms is None:
                    return False
                has_table = any(
                    getattr(source, "name", None) == table_name for source in froms()
                )
                return has_table and getattr(stmt, "_for_update_arg", None) is not None

            def _fake_scalars(stmt):
                nonlocal item_lookup_matched, sighting_recovery_reached
                if _is_table_for_update(stmt, "discovered_items"):
                    item_lookup_matched = True
                    return orig_scalars(stmt)
                if _is_table_for_update(stmt, "discovered_item_sources"):
                    if flush_failed:
                        sighting_recovery_reached = True
                        return recovery_res
                    empty_res = MagicMock()
                    empty_res.all.return_value = []
                    return empty_res
                return orig_scalars(stmt)

            def _fail_sighting_flush() -> None:
                nonlocal flush_failed
                flush_failed = True
                raise injected_sighting_error

            with (
                caplog.at_level(
                    logging.WARNING, logger="fomo_labs.database.repository"
                ),
                patch.object(session, "connection", return_value=pg_conn),
                patch.object(session, "scalars", side_effect=_fake_scalars),
                patch.object(session, "flush", side_effect=_fail_sighting_flush),
                patch.object(session, "begin_nested") as mock_nested,
                pytest.raises(PersistenceError, match="Failed to persist") as exc_info,
            ):
                mock_nested.return_value.__enter__.return_value = None
                mock_nested.return_value.__exit__.return_value = False
                repo.record_discoveries(
                    [
                        _make_record(
                            source_name="Second Source",
                            source_type=SourceType.HACKER_NEWS,
                            source_url="https://example.com/post?ref=hn",
                        )
                    ]
                )

            assert item_lookup_matched is True
            mock_nested.assert_called_once()
            assert sighting_recovery_reached is True
            recovery_res.one_or_none.assert_called_once()
            assert exc_info.value.__cause__ is injected_sighting_error
            assert "IntegrityError" in caplog.text
            assert "NoResultFound" not in caplog.text
            assert session.in_transaction() is False

            # Verify the pre-existing item and its original sighting remain persisted.
            persisted_items = session.scalars(select(DiscoveredItem)).all()
            assert len(persisted_items) == 1
            assert persisted_items[0].id == seeded_item_id
            persisted_sightings = session.scalars(select(DiscoveredItemSource)).all()
            assert len(persisted_sightings) == 1
            assert persisted_sightings[0].item_id == seeded_item_id
    finally:
        eng2.dispose()


def test_source_name_length_validation_and_casefold_expansion() -> None:
    """Validate raw and normalized source names against MAX_SOURCE_NAME_LENGTH."""
    eng, factory = _sqlite_session_factory()
    executed_sql: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        executed_sql.append(statement)

    try:
        with factory() as session:
            repo = DiscoveryRepository(session)

            # Exactly 255 characters succeeds.
            ok_name = "S" * 255
            summary = repo.record_discoveries([_make_record(source_name=ok_name)])
            assert summary.new_item_count == 1
            item = session.scalars(select(DiscoveredItem)).one()
            assert item.first_source_name == ok_name
            session.rollback()

            executed_sql.clear()
            event.listen(eng, "before_cursor_execute", _capture_sql)
            try:
                # 256 raw characters rejected before any DB transaction/SQL.
                with (
                    patch.object(
                        session, "connection", wraps=session.connection
                    ) as spy_conn,
                    pytest.raises(PersistenceError, match="255"),
                ):
                    repo.record_discoveries([_make_record(source_name="A" * 256)])
                spy_conn.assert_not_called()

                # 128 'ß' chars expand to 256 via .casefold() -> rejected cleanly.
                with (
                    patch.object(
                        session, "connection", wraps=session.connection
                    ) as spy_conn,
                    pytest.raises(PersistenceError, match="255"),
                ):
                    repo.record_discoveries([_make_record(source_name="ß" * 128)])
                spy_conn.assert_not_called()
            finally:
                event.remove(eng, "before_cursor_execute", _capture_sql)

            assert executed_sql == []
            assert session.in_transaction() is False
    finally:
        eng.dispose()


def test_init_database_resolves_default_engine_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """init_database(bind=None) reads current db_session.engine dynamically."""
    from fomo_labs.database import session as db_session

    dynamic_eng = create_database_engine("sqlite:///:memory:")
    explicit_eng = create_database_engine("sqlite:///:memory:")
    try:
        monkeypatch.setattr(db_session, "engine", dynamic_eng)
        init_database()

        dyn_inspector = inspect(dynamic_eng)
        assert dyn_inspector.has_table("discovered_items")
        assert dyn_inspector.has_table("discovered_item_sources")

        exp_inspector_before = inspect(explicit_eng)
        assert not exp_inspector_before.has_table("discovered_items")

        init_database(bind=explicit_eng)
        exp_inspector_after = inspect(explicit_eng)
        assert exp_inspector_after.has_table("discovered_items")
        assert exp_inspector_after.has_table("discovered_item_sources")
    finally:
        dynamic_eng.dispose()
        explicit_eng.dispose()
