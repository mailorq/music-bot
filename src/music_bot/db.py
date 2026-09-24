import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    create_engine,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS
from music_bot.models import Track

_DOWNLOAD_LEASE_SECONDS = DOWNLOAD_TASK_TIME_LIMIT_SECONDS + 120


class Base(DeclarativeBase):
    pass


class DownloadJob(Base):
    __tablename__ = "download_jobs"
    __table_args__ = (
        CheckConstraint("status in ('pending', 'processing', 'sent', 'failed')"),
        CheckConstraint("attempts >= 0"),
        Index("ix_download_jobs_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    request_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    track_data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_id: Mapped[str | None] = mapped_column(String(256))
    error_code: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def create_async_sessions(url: str) -> tuple[async_sessionmaker[AsyncSession], AsyncEngine]:
    engine = create_async_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10)
    return async_sessionmaker(engine, expire_on_commit=False), engine


def create_sync_sessions(url: str) -> sessionmaker[Session]:
    engine = create_engine(url, pool_pre_ping=True, pool_size=4, max_overflow=4)
    return sessionmaker(engine, expire_on_commit=False)


async def enqueue_download(
    sessions: async_sessionmaker[AsyncSession],
    request_key: str,
    user_id: int,
    chat_id: int,
    track: Track,
) -> uuid.UUID:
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
            status="pending",
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[DownloadJob.request_key])
        .returning(DownloadJob.id)
    )
    async with sessions.begin() as session:
        inserted = await session.scalar(statement)
        if inserted is not None:
            return inserted
        existing = await session.scalar(
            select(DownloadJob.id).where(DownloadJob.request_key == request_key)
        )
        if existing is None:
            raise RuntimeError("download job disappeared")
        return existing


def claim_download(session: Session, job_id: uuid.UUID) -> DownloadJob | None:
    now = datetime.now(UTC)
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if job is None or job.status == "sent":
            return None
        if job.status == "processing" and job.lease_until is not None and job.lease_until > now:
            return None
        if job.attempts >= 3:
            job.status = "failed"
            job.error_code = "attempt_limit"
            job.lease_until = None
            job.updated_at = now
            return None
        job.status = "processing"
        job.attempts += 1
        job.lease_until = now + timedelta(seconds=_DOWNLOAD_LEASE_SECONDS)
        job.updated_at = now
    return job


def finish_download(session: Session, job_id: uuid.UUID, attempt: int, file_id: str) -> None:
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if job is None or job.status != "processing" or job.attempts != attempt:
            raise RuntimeError("download claim expired")
        job.status = "sent"
        job.file_id = file_id
        job.error_code = None
        job.lease_until = None
        job.updated_at = datetime.now(UTC)


def fail_download(session: Session, job_id: uuid.UUID, attempt: int, code: str) -> None:
    with session.begin():
        job = session.get(DownloadJob, job_id, with_for_update=True)
        if job is None or job.status != "processing" or job.attempts != attempt:
            return
        job.status = "failed"
        job.error_code = code
        job.lease_until = None
        job.updated_at = datetime.now(UTC)
