from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

from . import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _engine():
    """Builds the database engine. Postgres uses pg8000 (pure Python), so it also
    installs on Termux/phones. Supabase/Neon urls with sslmode=require just work."""
    url = make_url(config.DATABASE_URL)
    connect_args = {}
    if url.drivername.startswith("postgres"):
        if not url.username or not url.host or url.host == "...":
            raise RuntimeError(
                "DATABASE_URL is incomplete. Paste the real connection string from "
                "Supabase or Neon, or delete the DATABASE_URL line to test with a local file."
            )
        query = dict(url.query)
        sslmode = query.pop("sslmode", None)
        query.pop("channel_binding", None)  # added by Neon, pg8000 does not know it
        url = url.set(drivername="postgresql+pg8000", query=query)
        if sslmode not in (None, "disable"):
            connect_args["ssl_context"] = True
    elif url.drivername.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


engine = _engine()
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Batch(Base):
    __tablename__ = "batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    thumb_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    subjects: Mapped[List["Subject"]] = relationship(
        cascade="all, delete-orphan", order_by="Subject.id"
    )
    # lectures placed straight into the batch (no subject / unit)
    lectures: Mapped[List["Lecture"]] = relationship(
        cascade="all, delete-orphan", order_by="Lecture.id", foreign_keys="Lecture.batch_id"
    )


class Subject(Base):
    __tablename__ = "subjects"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"))
    name: Mapped[str] = mapped_column(String(200))
    thumb_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    units: Mapped[List["Unit"]] = relationship(
        cascade="all, delete-orphan", order_by="Unit.id"
    )
    # lectures placed straight into the subject (no unit)
    lectures: Mapped[List["Lecture"]] = relationship(
        cascade="all, delete-orphan", order_by="Lecture.id", foreign_keys="Lecture.subject_id"
    )


class Unit(Base):
    __tablename__ = "units"
    id: Mapped[int] = mapped_column(primary_key=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    name: Mapped[str] = mapped_column(String(200))
    thumb_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    lectures: Mapped[List["Lecture"]] = relationship(
        cascade="all, delete-orphan", order_by="Lecture.id", foreign_keys="Lecture.unit_id"
    )


class Lecture(Base):
    """One lecture: a video, a PDF, or both. The numbers are message ids
    inside the private Telegram channel where the files are stored."""

    __tablename__ = "lectures"
    id: Mapped[int] = mapped_column(primary_key=True)
    # A lecture lives in exactly one folder: a unit, a subject or straight in a batch.
    unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id"), nullable=True)
    subject_id: Mapped[Optional[int]] = mapped_column(ForeignKey("subjects.id"), nullable=True)
    batch_id: Mapped[Optional[int]] = mapped_column(ForeignKey("batches.id"), nullable=True)
    title: Mapped[str] = mapped_column(String(300))
    video_msg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    pdf_msg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    thumb_msg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    # Direct links (https). When set, the app plays/opens them straight away.
    video_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    pdf_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    free: Mapped[bool] = mapped_column(Boolean, default=False)
    # Length of the video in seconds (filled in by the first premium student who plays it).
    duration: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Custom thumbnail: a direct image link, a Google Drive share link, or a public Telegram post link.
    thumb_url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)


class Key(Base):
    __tablename__ = "keys"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # The student's own password, stored only as a salted hash. Never sent to the app or shown in the admin panel.
    password_hash: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    # Where a password-reset code is sent. Kept private: never shown in the admin panel.
    phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    active_session_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class Setting(Base):
    """Small key/value store. The 'about' key holds the About Developer page as JSON."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Coupon(Base):
    """Discount code for the shop bot. percent is 1-99. max_uses 0 means unlimited."""

    __tablename__ = "coupons"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    percent: Mapped[int]
    max_uses: Mapped[int] = mapped_column(default=0)
    uses: Mapped[int] = mapped_column(default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class LectureView(Base):
    """How many times each lecture video was opened (for the admin dashboard)."""

    __tablename__ = "lecture_views"
    lecture_id: Mapped[int] = mapped_column(primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger, default=0)


class Order(Base):
    """One purchase attempt made through the shop bot."""

    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    plan_name: Mapped[str] = mapped_column(String(100))
    days: Mapped[int]
    amount_paise: Mapped[int]
    device_id: Mapped[str] = mapped_column(String(32), default="")
    coupon: Mapped[str] = mapped_column(String(32), default="")
    link_id: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | paid
    payment_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    key: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LectureStreamCache(Base):
    """Pre-extracted multi-quality YouTube streams shared across all users."""

    __tablename__ = "lecture_stream_cache"
    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    expires_at: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=0)


def init_db() -> None:
    Base.metadata.create_all(engine)
    order_cols = {c["name"] for c in inspect(engine).get_columns("orders")}
    with engine.begin() as conn:
        if "device_id" not in order_cols:
            conn.execute(text("ALTER TABLE orders ADD COLUMN device_id VARCHAR(32) DEFAULT ''"))
        if "coupon" not in order_cols:
            conn.execute(text("ALTER TABLE orders ADD COLUMN coupon VARCHAR(32) DEFAULT ''"))
    key_cols = {c["name"] for c in inspect(engine).get_columns("keys")}
    with engine.begin() as conn:
        if "password_hash" not in key_cols:
            conn.execute(text("ALTER TABLE keys ADD COLUMN password_hash VARCHAR(300)"))
        if "phone" not in key_cols:
            conn.execute(text("ALTER TABLE keys ADD COLUMN phone VARCHAR(20)"))
        if "email" not in key_cols:
            conn.execute(text("ALTER TABLE keys ADD COLUMN email VARCHAR(200)"))
        if "active_session_id" not in key_cols:
            conn.execute(text("ALTER TABLE keys ADD COLUMN active_session_id VARCHAR(32)"))
    # create_all does not add columns to a table that already exists, so add them here.
    have = {c["name"] for c in inspect(engine).get_columns("lectures")}
    with engine.begin() as conn:
        for col in ("video_url", "pdf_url"):
            if col not in have:
                conn.execute(text(f"ALTER TABLE lectures ADD COLUMN {col} VARCHAR(2000)"))
        for tbl in ("batches", "subjects", "units", "lectures"):
            cols = {c["name"] for c in inspect(engine).get_columns(tbl)}
            if "thumb_url" not in cols:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN thumb_url VARCHAR(2000)"))
        if "duration" not in have:
            conn.execute(text("ALTER TABLE lectures ADD COLUMN duration INTEGER"))
        if "subject_id" not in have:
            conn.execute(text("ALTER TABLE lectures ADD COLUMN subject_id INTEGER REFERENCES subjects(id)"))
        if "batch_id" not in have:
            conn.execute(text("ALTER TABLE lectures ADD COLUMN batch_id INTEGER REFERENCES batches(id)"))
        if engine.dialect.name == "postgresql":  # a lecture may now live outside a unit
            conn.execute(text("ALTER TABLE lectures ALTER COLUMN unit_id DROP NOT NULL"))
