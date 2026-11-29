from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine, Inspector
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.schema import CreateColumn

from app.core.config import settings

engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def ensure_schema(bind: Engine) -> None:
    """Create missing tables and add new model columns to existing tables.

    ``create_all`` never alters tables that already exist, so columns added in
    later milestones stay missing on databases with real rows and every read
    of those columns fails with UndefinedColumn. This adds only the missing
    columns (with the same defaults/nullability as the models), preserving all
    existing user, venue and booking rows.
    """
    # Create_all also creates the new facility_schedule_logs audit table; existing
    # tables are never dropped or rewritten, so schedule history stays intact.
    Base.metadata.create_all(bind=bind)
    # New follow-up columns on venues (followup_recall_days,
    # followup_templates_json) and the customer_followup_logs table are handled
    # by the non-destructive create_all / ADD COLUMN IF NOT EXISTS loop below.
    inspector = inspect(bind)
    for table in Base.metadata.sorted_tables:
        existing_columns = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_columns:
                continue
            definition = str(CreateColumn(column).compile(dialect=bind.dialect))
            with bind.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE {table.name} ADD COLUMN IF NOT EXISTS {definition}")
                )
    _ensure_onboarding_columns(bind)
    _ensure_unique_phone_index(bind, inspector)
    _ensure_indexes(bind)
    _widen_participant_status(bind)
    _backfill_booking_slot_times(bind)


def _ensure_onboarding_columns(bind: Engine) -> None:
    """Add guided-onboarding columns to databases created before this milestone.

    The generic loop above already compiles model columns, but these explicit
    statements document the non-destructive upgrade path for existing PostgreSQL
    rows: nothing is dropped, rewritten or backfilled with fake data.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS venue_type VARCHAR(40)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS photos_json TEXT",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS house_rules TEXT",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS max_facilities INTEGER DEFAULT 3",
        "ALTER TABLE facilities ADD COLUMN IF NOT EXISTS category VARCHAR(80)",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cart_group_code VARCHAR(24)",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _widen_participant_status(bind: Engine) -> None:
    """Allow CANCELLED_BY_HOST on databases created with the old VARCHAR(10)."""
    try:
        with bind.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE booking_participants "
                    "ALTER COLUMN status TYPE VARCHAR(20)"
                )
            )
    except Exception:
        # Table may not exist yet in partial environments; create_all handles it.
        pass


def _ensure_unique_phone_index(bind: Engine, inspector: Inspector) -> None:
    """Re-create users.phone uniqueness on databases created before the constraint existed."""
    has_unique_phone = any(
        index.get("unique") is True and list(index.get("column_names") or []) == ["phone"]
        for index in inspector.get_indexes("users")
    ) or any(
        list(constraint.get("column_names") or []) == ["phone"]
        for constraint in inspector.get_unique_constraints("users")
    )
    if has_unique_phone:
        return
    with bind.begin() as connection:
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_phone ON users (phone)")
        )


def _ensure_indexes(bind: Engine) -> None:
    """Create model-declared indexes that may be missing on existing tables."""
    inspector = inspect(bind)
    for table in Base.metadata.sorted_tables:
        try:
            existing = {idx["name"] for idx in inspector.get_indexes(table.name)}
        except Exception:
            continue
        for index in table.indexes:
            if not index.name or index.name in existing:
                continue
            cols = ", ".join(f'"{c.name}"' for c in index.columns)
            unique = "UNIQUE " if index.unique else ""
            stmt = f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" ON "{table.name}" ({cols})'
            try:
                with bind.begin() as connection:
                    connection.execute(text(stmt))
            except Exception:
                # Keep startup resilient; missing optional index should not block boot.
                pass


def _backfill_booking_slot_times(bind: Engine) -> None:
    """Backfill denormalized booking slot_date/start_time for fast indexed queries."""
    try:
        with bind.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE bookings AS b
                    SET slot_date = s.slot_date, start_time = s.start_time
                    FROM slots AS s
                    WHERE b.slot_id = s.id
                      AND (b.slot_date IS NULL OR b.start_time IS NULL)
                    """
                )
            )
    except Exception:
        # Table/columns may not exist in partial environments; safe to skip.
        pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
