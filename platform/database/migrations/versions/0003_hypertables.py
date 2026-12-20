"""convert telemetry and forecasts to timescale hypertables

Revision ID: 0003
Revises: 0002
Create Date: 2026-09-24

"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    res = conn.execute(
        sa.text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
    ).scalar()
    if res:
        # migrate_data=true because 0002 may have already inserted seed rows in dev.
        op.execute(
            "SELECT create_hypertable('telemetry', 'event_time', if_not_exists => TRUE, migrate_data => TRUE);"
        )
        op.execute(
            "SELECT create_hypertable('forecasts', 'valid_time', if_not_exists => TRUE, migrate_data => TRUE);"
        )
        # Retention/compression policy scaffold (values tuned during capacity testing per doc 06 §5).
        op.execute("SELECT add_retention_policy('telemetry', INTERVAL '3 years', if_not_exists => TRUE);")
    else:
        print("Notice: timescaledb extension not active; telemetry and forecasts remain standard indexed PostgreSQL tables.")


def downgrade() -> None:
    pass
