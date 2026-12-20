"""enable timescaledb extension

Revision ID: 0001
Revises:
Create Date: 2026-09-24

"""
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Safe check for TimescaleDB extension availability (available on local TimescaleDB,
    # but not on standard Cloud SQL for PostgreSQL / AWS RDS).
    conn = op.get_bind()
    res = conn.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'")
    ).scalar()
    if res:
        op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb;")
    else:
        print("Notice: timescaledb extension not available in pg_available_extensions; continuing with standard PostgreSQL.")


def downgrade() -> None:
    pass
