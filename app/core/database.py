import logging
from collections.abc import Generator
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine, Inspector
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.schema import CreateColumn

from app.core.config import settings

logger = logging.getLogger(__name__)

# Only live bookings own their slot; cancelled rows must not keep blocking it.
ACTIVE_BOOKING_SLOT_PREDICATE = (
    "upper(status) NOT IN ('CANCELLED', 'NO_SHOW', 'EXPIRED')"
)

_engine_options: dict[str, Any] = {"pool_pre_ping": True}
# SQLite (local/dev) does not support QueuePool tuning; PostgreSQL gets a larger
# pool so concurrent owner/customer requests do not queue on a single connection.
if not str(settings.DATABASE_URL).startswith("sqlite"):
    _engine_options.update(pool_size=20, max_overflow=30, pool_recycle=1800)

engine = create_engine(settings.DATABASE_URL, **_engine_options)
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
    # GST columns must be added with their defaults before the generic compiler
    # loop, so old pricing rows receive usable values on an existing database.
    _ensure_gst_columns(bind)
    _ensure_verification_columns(bind)
    # New follow-up columns on venues (followup_recall_days,
    # followup_templates_json) and the customer_followup_logs table are handled
    # by the non-destructive create_all / ADD COLUMN IF NOT EXISTS loop below.
    inspector = inspect(bind)
    facility_columns = {column["name"] for column in inspector.get_columns("facilities")}
    # The join flag needs a category-aware backfill, so add it before the generic
    # column loop and only when upgrading a database that predates the milestone.
    _ensure_player_join_columns(bind, needs_backfill="allow_player_joins" not in facility_columns)
    _ensure_duration_extension_columns(bind)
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
    _ensure_modular_billing_columns(bind)
    _ensure_subscription_columns(bind)
    _ensure_quota_unlock_columns(bind)
    _ensure_direct_payment_columns(bind)
    _ensure_gateway_columns(bind)
    _ensure_checkout_payment_columns(bind)
    _ensure_booking_refund_columns(bind)
    _ensure_booking_followup_column(bind)
    _ensure_booking_reminder_column(bind)
    _ensure_venue_rule_overrides(bind)
    _ensure_platform_settings(bind)
    _ensure_unique_phone_index(bind, inspector)
    _ensure_active_booking_slot_index(bind)
    _ensure_indexes(bind)
    _widen_participant_status(bind)
    _backfill_booking_slot_times(bind)


def _ensure_gst_columns(bind: Engine) -> None:
    """Add Rule 46 pricing columns non-destructively with usable defaults.

    Runs before the generic ADD COLUMN loop so existing installations get the
    defaults below instead of NULL tax rates. No column is ever dropped.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS gst_enabled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS supplier_legal_name VARCHAR(200)",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS supplier_trade_name VARCHAR(200)",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS supplier_gstin VARCHAR(15)",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS supplier_address VARCHAR(500)",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS supplier_state_code VARCHAR(2) DEFAULT '24'",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS sac_code VARCHAR(20) DEFAULT '998315'",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS gst_rate_percent NUMERIC(5, 2) DEFAULT 18.00",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS gst_inclusive BOOLEAN DEFAULT FALSE",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS invoice_prefix VARCHAR(5) DEFAULT 'EZB'",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS assisted_setup_fee_inr NUMERIC(12, 2) DEFAULT 1000.00",
        "UPDATE platform_pricing_plans SET gst_enabled = FALSE WHERE gst_enabled IS NULL",
        "UPDATE platform_pricing_plans SET gst_inclusive = FALSE WHERE gst_inclusive IS NULL",
        "UPDATE platform_pricing_plans SET supplier_state_code = '24' WHERE supplier_state_code IS NULL OR supplier_state_code = '27'",
        "UPDATE platform_pricing_plans SET sac_code = '998315' WHERE sac_code IS NULL",
        "UPDATE platform_pricing_plans SET gst_rate_percent = 18.00 WHERE gst_rate_percent IS NULL",
        "UPDATE platform_pricing_plans SET invoice_prefix = 'EZB' WHERE invoice_prefix IS NULL",
        "UPDATE platform_pricing_plans SET assisted_setup_fee_inr = 1000.00 WHERE assisted_setup_fee_inr IS NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN gst_enabled SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN gst_inclusive SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN supplier_state_code SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN sac_code SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN gst_rate_percent SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN invoice_prefix SET NOT NULL",
        "ALTER TABLE platform_pricing_plans ALTER COLUMN assisted_setup_fee_inr SET NOT NULL",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_verification_columns(bind: Engine) -> None:
    """Add owner verification fields and the editable platform VPA non-destructively.

    ``support_tickets`` is created by ``create_all`` above; no existing column or
    row is ever dropped when Super Admin edits these settings.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS about_text TEXT",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS google_maps_url VARCHAR(500)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS gstin VARCHAR(20)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS gstin VARCHAR(15)",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS platform_upi_id VARCHAR(120)",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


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
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS pass_style VARCHAR(20) DEFAULT 'standard'",
        "ALTER TABLE facilities ADD COLUMN IF NOT EXISTS category VARCHAR(80)",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cart_group_code VARCHAR(24)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS cancellation_cutoff_hours INTEGER DEFAULT 12",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS max_free_bookings_per_day INTEGER DEFAULT 1",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS auto_extend_days INTEGER NOT NULL DEFAULT 14",
        "UPDATE venues SET cancellation_cutoff_hours = 12 WHERE cancellation_cutoff_hours IS NULL",
        "UPDATE venues SET max_free_bookings_per_day = 1 WHERE max_free_bookings_per_day IS NULL",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
        connection.execute(
            text("UPDATE venues SET pass_style = 'standard' WHERE pass_style IS NULL")
        )


def _ensure_duration_extension_columns(bind: Engine) -> None:
    """Add per-facility duration extension controls non-destructively.

    Appointment categories are backfilled once on upgrade; later owner choices
    are never rewritten.
    """
    existing_columns = {column["name"] for column in inspect(bind).get_columns("facilities")}
    needs_backfill = "allow_duration_extend" not in existing_columns
    keywords = ("clinic", "dental", "medical", "salon", "spa", "consultation")
    predicates = " OR ".join(
        f"lower(coalesce(category, sport_or_category, '')) LIKE '%{keyword}%'" for keyword in keywords
    )
    statements: tuple[str, ...] = (
        "ALTER TABLE facilities ADD COLUMN IF NOT EXISTS allow_duration_extend BOOLEAN DEFAULT TRUE",
        "ALTER TABLE facilities ADD COLUMN IF NOT EXISTS extension_step_minutes INTEGER",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
        if needs_backfill:
            connection.execute(
                text(f"UPDATE facilities SET allow_duration_extend = FALSE WHERE ({predicates})")
            )


def _ensure_modular_billing_columns(bind: Engine) -> None:
    """Add pay-per-venue / pay-per-category columns and the per-owner venue cap.

    Non-destructive: every statement is idempotent and no column is ever
    dropped, so existing owners keep their venues and staff assignments.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS max_venues INTEGER DEFAULT 3",
        "ALTER TABLE venue_staff ADD COLUMN IF NOT EXISTS staff_role VARCHAR(10) DEFAULT 'desk'",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS first_venue_price INTEGER DEFAULT 129900",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS additional_venue_price INTEGER DEFAULT 109900",
        "ALTER TABLE platform_pricing_plans ADD COLUMN IF NOT EXISTS additional_category_price INTEGER DEFAULT 69900",
        "UPDATE users SET max_venues = 3 WHERE max_venues IS NULL",
        "UPDATE venue_staff SET staff_role = 'desk' WHERE staff_role IS NULL",
        "UPDATE platform_pricing_plans SET first_venue_price = 129900 WHERE first_venue_price IS NULL",
        "UPDATE platform_pricing_plans SET additional_venue_price = 109900 WHERE additional_venue_price IS NULL",
        "UPDATE platform_pricing_plans SET additional_category_price = 69900 WHERE additional_category_price IS NULL",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_subscription_columns(bind: Engine) -> None:
    """Add renewal-reminder and AutoPay consent columns with safe defaults.

    Every statement is idempotent (``IF NOT EXISTS``) and nothing is dropped, so
    older databases keep working while ``getattr(owner, ..., default)`` in the
    service layer still handles rows written before the upgrade.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_ends_at TIMESTAMPTZ",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS accepted_pricing_plan_id INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS autopay_enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_reminder_stage VARCHAR(8)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_reminder_sent_at TIMESTAMPTZ",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_reminder_period_end TIMESTAMPTZ",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cashfree_subscription_id VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cashfree_mandate_status VARCHAR(20)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_autopay_debit_at TIMESTAMPTZ",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS autopay_grace_ends_at TIMESTAMPTZ",
        "UPDATE users SET autopay_enabled = TRUE WHERE autopay_enabled IS NULL",
        "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS plan_id INTEGER",
        "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS failure_reason VARCHAR(300)",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_quota_unlock_columns(bind: Engine) -> None:
    """Persist manual quota-unlock UTRs on databases created before this field."""
    with bind.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS "
                "manual_utr VARCHAR(35)"
            )
        )


def _ensure_direct_payment_columns(bind: Engine) -> None:
    """Add direct-to-venue payment columns without touching existing venue rows.

    The generic ADD COLUMN loop above covers model columns; these explicit
    statements keep the upgrade path obvious for production databases that were
    created before venues held their own gateway credentials.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS razorpay_account_id VARCHAR(100)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS razorpay_key_id VARCHAR(100)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS razorpay_key_secret VARCHAR(200)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS upi_id VARCHAR(100)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS upi_payee_name VARCHAR(100)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS allow_manual_upi BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(20) DEFAULT 'BOTH'",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_gateway_columns(bind: Engine) -> None:
    """Add plug-and-play gateway + business-verification columns non-destructively.

    Existing Razorpay credentials (``razorpay_key_id`` / ``razorpay_key_secret``)
    are untouched; ``payment_gateway`` defaults to ``razorpay`` so legacy venues
    keep their current behaviour. No column is ever dropped.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS business_reg_no VARCHAR(32)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS payment_gateway VARCHAR(24) DEFAULT 'razorpay'",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS gateway_merchant_id VARCHAR(120)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS gateway_secret_key VARCHAR(200)",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS verification_attempts INTEGER DEFAULT 0",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS verified_trade_name VARCHAR(160)",
        "UPDATE venues SET payment_gateway = 'razorpay' WHERE payment_gateway IS NULL",
        "UPDATE venues SET verification_attempts = 0 WHERE verification_attempts IS NULL",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_checkout_payment_columns(bind: Engine) -> None:
    """Add customer checkout columns non-destructively to older bookings tables."""
    statements: tuple[str, ...] = (
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20) DEFAULT 'ONLINE'",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS upi_utr VARCHAR(12)",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_claimed_at TIMESTAMPTZ",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_booking_refund_columns(bind: Engine) -> None:
    """Add refund reconciliation columns idempotently for existing bookings tables."""
    statements: tuple[str, ...] = (
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS customer_refund_upi VARCHAR(100)",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_reference VARCHAR(100)",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_escalated_at TIMESTAMPTZ",
        "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_escalation_note VARCHAR(300)",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_booking_followup_column(bind: Engine) -> None:
    """Add the per-booking scheduled follow-up date idempotently."""
    with bind.begin() as connection:
        connection.execute(
            text("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS followup_date VARCHAR(10)")
        )


def _ensure_booking_reminder_column(bind: Engine) -> None:
    """Add the one-shot WhatsApp reminder timestamp idempotently."""
    with bind.begin() as connection:
        connection.execute(
            text("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ")
        )


def _ensure_venue_rule_overrides(bind: Engine) -> None:
    """Add nullable per-venue booking/trust override columns non-destructively.

    ``NULL`` means "inherit the platform default", so no existing venue row is
    ever rewritten and older databases keep their current behaviour.
    """
    statements: tuple[str, ...] = (
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS override_cart_hold_minutes INTEGER",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS override_checkout_hold_minutes INTEGER",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS override_no_show_limit INTEGER",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS override_auto_unverify_threshold INTEGER",
        "ALTER TABLE venues ADD COLUMN IF NOT EXISTS override_auto_unverify_window_days INTEGER",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_platform_settings(bind: Engine) -> None:
    """Seed the default WhatsApp reminder settings without overwriting edits.

    ``platform_settings`` is created by ``create_all`` above; these inserts are
    idempotent so a Super-Admin edit is never reset on restart.
    """
    statements: tuple[str, ...] = (
        "INSERT INTO platform_settings (key, value, updated_at) "
        "VALUES ('reminder_lead_minutes', '180', now()) ON CONFLICT (key) DO NOTHING",
        "INSERT INTO platform_settings (key, value, updated_at) "
        "VALUES ('reminder_template_name', 'booking_reminder_3h', now()) ON CONFLICT (key) DO NOTHING",
    )
    with bind.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_player_join_columns(bind: Engine, needs_backfill: bool) -> None:
    """Add the per-unit join flag non-destructively, with a one-time backfill.

    Existing rows in private appointment categories become entry-pass-only;
    owner overrides are never rewritten on later restarts.
    """
    private_keywords = (
        "clinic",
        "dental",
        "medical",
        "salon",
        "spa",
        "consultation",
    )
    predicates = " OR ".join(
        f"lower(coalesce(category, '')) LIKE '%{keyword}%'" for keyword in private_keywords
    )
    with bind.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE facilities ADD COLUMN IF NOT EXISTS "
                "allow_player_joins BOOLEAN DEFAULT true"
            )
        )
        if needs_backfill:
            connection.execute(
                text(
                    f"UPDATE facilities SET allow_player_joins = false WHERE ({predicates})"
                )
            )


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


def _ensure_active_booking_slot_index(bind: Engine) -> None:
    """Let cancelled bookings release their slot for a future booking.

    ``bookings.slot_id`` used to be globally unique, so once a booking was
    cancelled its slot stayed locked forever and re-booking failed with a
    slot-already-booked conflict. Replace that constraint with
    a partial unique index that only covers live bookings.

    Databases upgraded from the old schema can keep a *full* unique index with
    the right name but no ``WHERE`` predicate, which makes every re-hold or
    re-booking of a previously used slot raise ``UniqueViolation``. The index is
    therefore inspected and rebuilt whenever its predicate is missing.
    """
    inspector = inspect(bind)
    drop_statements: list[str] = []
    try:
        for constraint in inspector.get_unique_constraints("bookings"):
            if list(constraint.get("column_names") or []) == ["slot_id"]:
                name = constraint.get("name")
                if name:
                    drop_statements.append(
                        f'ALTER TABLE bookings DROP CONSTRAINT IF EXISTS "{name}"'
                    )
    except Exception:
        pass
    try:
        for index in inspector.get_indexes("bookings"):
            name = index.get("name")
            if (
                index.get("unique") is True
                and list(index.get("column_names") or []) == ["slot_id"]
                and name
                and name != "uq_bookings_active_slot"
            ):
                drop_statements.append(f'DROP INDEX IF EXISTS "{name}"')
    except Exception:
        pass
    try:
        with bind.begin() as connection:
            for statement in drop_statements:
                connection.execute(text(statement))
            _rebuild_active_slot_index_if_needed(connection, bind)
    except Exception:
        # Keep startup resilient; a stale constraint should not stop the app.
        pass


def _existing_active_slot_predicate(
    connection: Connection, bind: Engine
) -> tuple[bool, str | None]:
    """Return ``(index_exists, predicate_sql)`` for uq_bookings_active_slot."""
    dialect = bind.dialect.name
    if dialect == "postgresql":
        row = connection.execute(
            text(
                "SELECT pg_get_expr(index_row.indpred, index_row.indrelid) "
                "FROM pg_index AS index_row "
                "WHERE index_row.indexrelid = to_regclass('uq_bookings_active_slot')"
            )
        ).first()
        if row is None:
            return False, None
        return True, (str(row[0]) if row[0] is not None else None)
    if dialect == "sqlite":
        row = connection.execute(
            text(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND name = 'uq_bookings_active_slot'"
            )
        ).first()
        if row is None:
            return False, None
        statement = str(row[0] or "")
        if " WHERE " not in statement.upper():
            return True, None
        marker = statement.upper().index(" WHERE ")
        return True, statement[marker + len(" WHERE ") :]
    # Unknown dialect: do not drop an index we cannot inspect safely.
    return True, "unknown-dialect"


def _rebuild_active_slot_index_if_needed(connection: Connection, bind: Engine) -> None:
    """Drop a stale full-unique index and recreate it as a partial index."""
    has_index, predicate = _existing_active_slot_predicate(connection, bind)
    if has_index and predicate:
        return
    if has_index:
        duplicate = connection.execute(
            text(
                "SELECT slot_id FROM bookings "
                f"WHERE {ACTIVE_BOOKING_SLOT_PREDICATE} "
                "GROUP BY slot_id HAVING count(*) > 1 LIMIT 1"
            )
        ).first()
        if duplicate is not None:
            # Never drop the only guard while the data itself is inconsistent.
            logger.warning(
                "Skipping uq_bookings_active_slot rebuild: slot_id %s has "
                "duplicate live bookings",
                duplicate[0],
            )
            return
        connection.execute(text('DROP INDEX IF EXISTS "uq_bookings_active_slot"'))
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_bookings_active_slot "
            f"ON bookings (slot_id) WHERE {ACTIVE_BOOKING_SLOT_PREDICATE}"
        )
    )
    if has_index:
        logger.info("Rebuilt uq_bookings_active_slot as a partial unique index")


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
            where = _index_where_sql(index, bind)
            stmt = (
                f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" '
                f'ON "{table.name}" ({cols}){where}'
            )
            try:
                with bind.begin() as connection:
                    connection.execute(text(stmt))
            except Exception:
                # Keep startup resilient; missing optional index should not block boot.
                pass


def _index_where_sql(index: Any, bind: Engine) -> str:
    """Compile a model index's partial predicate for the target dialect.

    Without this an ``IF NOT EXISTS`` create on a database that is missing the
    index would rebuild ``uq_bookings_active_slot`` as a *full* unique index,
    which blocks re-booking any slot that already has a cancelled row.
    """
    for dialect_name in ("postgresql", "sqlite"):
        try:
            options = index.dialect_options[dialect_name]
        except (KeyError, TypeError):
            continue
        predicate = options.get("where") if hasattr(options, "get") else None
        if predicate is None:
            continue
        try:
            compiled = str(
                predicate.compile(
                    dialect=bind.dialect,
                    compile_kwargs={"literal_binds": True},
                )
            ).strip()
        except Exception:
            continue
        if compiled:
            return f" WHERE {compiled}"
    return ""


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
