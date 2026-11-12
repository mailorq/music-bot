import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, Protocol, cast

from pydantic import ValidationError
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    case,
    delete,
    event,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import ConnectionPoolEntry
from sqlalchemy.sql.elements import ColumnElement

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS
from music_bot.media.contracts import LEGACY_OPTIONS, MediaOptions, OutputMode, PreparedMedia
from music_bot.models import Track
from music_bot.storage.sync_database import create_sync_sessions as create_sync_sessions

_DOWNLOAD_LEASE_SECONDS = DOWNLOAD_TASK_TIME_LIMIT_SECONDS + 120
_MAX_ACTIVE_DOWNLOADS = 20
_MAX_USER_ACTIVE_DOWNLOADS = 2
_MAX_DOWNLOAD_ALIASES = 128
_TERMINAL_RETENTION = timedelta(days=7)


class DownloadQueueFull(Exception):
    pass


class DownloadAdmissionNotStarted(Exception):
    pass


class EnqueuedDownload(NamedTuple):
    id: uuid.UUID
    status: str
    created: bool


class Base(DeclarativeBase):
    pass


class DownloadJob(Base):
    __tablename__ = "download_jobs"
    __table_args__ = (
        CheckConstraint("status in ('pending', 'processing', 'sent', 'failed')"),
        CheckConstraint("attempts >= 0"),
        Index("ix_download_jobs_status_created", "status", "created_at"),
        Index("ix_download_jobs_status_dispatch", "status", "next_dispatch_at"),
        Index("ix_download_jobs_status_updated", "status", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    request_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    track_data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    media_options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    prepared_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_id: Mapped[str | None] = mapped_column(String(256))
    error_code: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_dispatch_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DownloadRequestAlias(Base):
    __tablename__ = "download_request_aliases"

    request_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("download_jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )


def _request_job_id(request_key: str) -> ColumnElement[uuid.UUID]:
    return func.coalesce(
        select(DownloadJob.id)
        .where(DownloadJob.request_key == request_key)
        .correlate(None)
        .scalar_subquery(),
        select(DownloadRequestAlias.job_id)
        .where(DownloadRequestAlias.request_key == request_key)
        .scalar_subquery(),
    )


class _TerminableConnection(Protocol):
    def terminate(self) -> None: ...


def _abort_invalidated_connection(
    dbapi_connection: object,
    connection_record: ConnectionPoolEntry,
    exception: BaseException | None,
) -> None:
    # an invalidated asyncpg connection must not wait for cancellation on an unavailable server
    driver = connection_record.driver_connection
    if driver is not None:
        cast(_TerminableConnection, driver).terminate()


def create_async_sessions(url: str) -> tuple[async_sessionmaker[AsyncSession], AsyncEngine]:
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=10,
        pool_timeout=1,
        connect_args={"timeout": 3, "command_timeout": 3},
    )
    event.listen(engine.sync_engine, "invalidate", _abort_invalidated_connection)
    return async_sessionmaker(engine, expire_on_commit=False), engine


async def enqueue_download(
    sessions: async_sessionmaker[AsyncSession],
    request_key: str,
    user_id: int,
    chat_id: int,
    track: Track,
    dedupe_active_track: bool = False,
    media_options: MediaOptions = LEGACY_OPTIONS,
) -> EnqueuedDownload:
    job_id = uuid.uuid4()
    now = datetime.now(UTC)
    statement = (
        insert(DownloadJob)
        .values(
            id=job_id,
            request_key=request_key,
            user_id=user_id,
            chat_id=chat_id,
            track_data=track.model_dump(mode="json"),
            media_options=media_options.model_dump(mode="json", exclude_defaults=True),
            status="pending",
            attempts=0,
            next_dispatch_at=now,
            available_at=now,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[DownloadJob.request_key])
        .returning(DownloadJob.id)
    )
    async with sessions.begin() as session:
        total: int | None = 0
        user_total: int | None = 0
        try:
            await session.execute(text("select pg_advisory_xact_lock(739125091)"))
            existing = await session.scalar(
                select(DownloadJob).where(DownloadJob.id == _request_job_id(request_key))
            )
            if existing is not None:
                status = (
                    existing.error_code
                    if existing.error_code is not None
                    and existing.error_code in {"delivery_unknown", "no_size_reduction"}
                    else existing.status
                )
                return EnqueuedDownload(existing.id, status, False)
            active = DownloadJob.status.in_(("pending", "processing"))
            duplicate = None
            if dedupe_active_track:
                duplicate = await session.scalar(
                    select(DownloadJob).where(
                        active,
                        DownloadJob.user_id == user_id,
                        DownloadJob.track_data["provider"].as_string() == track.provider.value,
                        DownloadJob.track_data["provider_id"].as_string() == track.provider_id,
                        DownloadJob.media_options
                        == media_options.model_dump(mode="json", exclude_defaults=True),
                    )
                )
            if duplicate is None:
                total = await session.scalar(
                    select(func.count()).select_from(DownloadJob).where(active)
                )
                user_total = await session.scalar(
                    select(func.count())
                    .select_from(DownloadJob)
                    .where(active, DownloadJob.user_id == user_id)
                )
            else:
                alias_at_capacity = await session.scalar(
                    select(DownloadRequestAlias.request_key)
                    .where(DownloadRequestAlias.job_id == duplicate.id)
                    .offset(_MAX_DOWNLOAD_ALIASES - 1)
                    .limit(1)
                )
                if alias_at_capacity is not None:
                    raise DownloadQueueFull("active download alias capacity is full")
        except SQLAlchemyError as error:
            raise DownloadAdmissionNotStarted from error
        if duplicate is not None:
            # alias insertion and commit have the same uncertain-outcome boundary as a new job
            await session.execute(
                insert(DownloadRequestAlias).values(request_key=request_key, job_id=duplicate.id)
            )
            return EnqueuedDownload(duplicate.id, duplicate.status, False)
        if (total or 0) >= _MAX_ACTIVE_DOWNLOADS or (user_total or 0) >= _MAX_USER_ACTIVE_DOWNLOADS:
            raise DownloadQueueFull("download queue is full")
        inserted = await session.scalar(statement)
        if inserted is not None:
            return EnqueuedDownload(inserted, "pending", True)
        raise RuntimeError("download job conflict after admission lock")


def claim_download(session: Session, job_id: uuid.UUID) -> DownloadJob | None:
    now = datetime.now(UTC)
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if job is None or job.status in {"sent", "failed"}:
            return None
        if job.status == "pending" and job.available_at > now:
            return None
        if job.status == "processing" and job.lease_until is not None and job.lease_until > now:
            return None
        if job.delivery_started_at is not None:
            job.status = "failed"
            job.error_code = "delivery_unknown"
            job.lease_until = None
            job.updated_at = now
            return job
        if job.attempts >= 3:
            job.status = "failed"
            job.error_code = "attempt_limit"
            job.lease_until = None
            job.updated_at = now
            return job
        job.status = "processing"
        job.attempts += 1
        job.lease_until = now + timedelta(seconds=_DOWNLOAD_LEASE_SECONDS)
        job.updated_at = now
    return job


def mark_delivery_started(
    session: Session, job_id: uuid.UUID, attempt: int, prepared: PreparedMedia | None = None
) -> None:
    now = datetime.now(UTC)
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if (
            job is None
            or job.status != "processing"
            or job.attempts != attempt
            or job.lease_until is None
            or job.lease_until <= now
            or job.delivery_started_at is not None
        ):
            raise RuntimeError("download claim expired")
        job.delivery_started_at = now
        if prepared is not None:
            job.prepared_data = prepared.model_dump(mode="json")
        job.updated_at = now


async def compact_download_source(
    sessions: async_sessionmaker[AsyncSession], parent_id: uuid.UUID, user_id: int, chat_id: int
) -> tuple[Track, MediaOptions] | None:
    import orjson

    async with sessions() as session:
        parent = await session.scalar(
            select(DownloadJob).where(
                DownloadJob.id == parent_id,
                DownloadJob.user_id == user_id,
                DownloadJob.chat_id == chat_id,
                DownloadJob.status == "sent",
                DownloadJob.updated_at >= datetime.now(UTC) - _TERMINAL_RETENTION,
            )
        )
        if parent is None or parent.prepared_data is None:
            return None
        try:
            options = MediaOptions.model_validate_json(orjson.dumps(parent.media_options))
            prepared = PreparedMedia.model_validate_json(orjson.dumps(parent.prepared_data))
            if (
                options.mode is not OutputMode.AUTO
                or prepared.mode is not OutputMode.AUTO
                or not prepared.smaller_available
            ):
                return None
            track = Track.model_validate_json(orjson.dumps(parent.track_data))
            return track, MediaOptions(
                mode=OutputMode.COMPACT,
                policy_version=1,
                compact_reference_bytes=prepared.size_bytes,
            )
        except ValidationError:
            return None


def finish_download(session: Session, job_id: uuid.UUID, attempt: int, file_id: str) -> None:
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if (
            job is not None
            and job.status == "sent"
            and job.attempts == attempt
            and job.file_id == file_id
        ):
            return
        if job is None or job.status != "processing" or job.attempts != attempt:
            raise RuntimeError("download claim expired")
        job.status = "sent"
        job.file_id = file_id
        job.error_code = None
        job.lease_until = None
        job.updated_at = datetime.now(UTC)


def fail_download(
    session: Session,
    job_id: uuid.UUID,
    attempt: int,
    code: str,
    retry_delay_seconds: int | None = None,
) -> bool:
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if job is None or job.status != "processing" or job.attempts != attempt:
            return False
        retry = retry_delay_seconds is not None and job.attempts < 3
        job.status = "pending" if retry else "failed"
        job.error_code = code
        job.lease_until = None
        job.updated_at = datetime.now(UTC)
        if retry and retry_delay_seconds is not None:
            job.delivery_started_at = None
            job.available_at = job.updated_at + timedelta(seconds=retry_delay_seconds)
            job.next_dispatch_at = job.available_at
        return retry


def due_downloads(session: Session, limit: int = 100) -> list[uuid.UUID]:
    now = datetime.now(UTC)
    with session.begin():
        ids = session.scalars(
            select(DownloadJob.id)
            .where(
                DownloadJob.next_dispatch_at <= now,
                (
                    ((DownloadJob.status == "pending") & (DownloadJob.available_at <= now))
                    | ((DownloadJob.status == "processing") & (DownloadJob.lease_until < now))
                ),
            )
            .order_by(DownloadJob.next_dispatch_at, DownloadJob.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        if ids:
            session.execute(
                update(DownloadJob)
                .where(DownloadJob.id.in_(ids))
                .values(next_dispatch_at=now + timedelta(seconds=120))
            )
    return list(ids)


def retry_dispatch(session: Session, job_id: uuid.UUID) -> None:
    now = datetime.now(UTC)
    with session.begin():
        session.execute(
            update(DownloadJob)
            .where(
                DownloadJob.id == job_id,
                DownloadJob.status.in_(("pending", "processing")),
                DownloadJob.next_dispatch_at > now,
            )
            .values(next_dispatch_at=now + timedelta(seconds=5))
        )


def purge_terminal_downloads(session: Session, limit: int = 1000) -> int:
    cutoff = datetime.now(UTC) - _TERMINAL_RETENTION
    removed = 0
    with session.begin():
        for status in ("sent", "failed"):
            ids = session.scalars(
                select(DownloadJob.id)
                .where(DownloadJob.status == status, DownloadJob.updated_at < cutoff)
                .order_by(DownloadJob.updated_at)
                .limit(limit // 2)
                .with_for_update(skip_locked=True)
            ).all()
            if ids:
                session.execute(delete(DownloadJob).where(DownloadJob.id.in_(ids)))
                removed += len(ids)
    return removed


async def get_download_status(
    sessions: async_sessionmaker[AsyncSession], request_key: str
) -> str | None:
    async with sessions() as session:
        return await session.scalar(
            select(
                case(
                    (
                        DownloadJob.error_code.in_(("delivery_unknown", "no_size_reduction")),
                        DownloadJob.error_code,
                    ),
                    else_=DownloadJob.status,
                )
            ).where(DownloadJob.id == _request_job_id(request_key))
        )
