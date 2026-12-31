"""Daily signup totals with disposable, day-scoped IP buckets. No backfill."""
import sqlalchemy as sa
from alembic import op

revision = "9ac0b43d7e61"
down_revision = "71c40895f3ae"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "signup_daily",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("signups", sa.Integer, nullable=False, server_default="0"),
        sa.Column("covered", sa.Integer, nullable=False, server_default="0"),
        sa.Column("unique_ips", sa.Integer, nullable=False, server_default="0"),
        sa.Column("ips_3plus", sa.Integer, nullable=False, server_default="0"),
        sa.Column("ips_5plus", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_per_ip", sa.Integer, nullable=False, server_default="0"),
        sa.Column("partial", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    # A crash or failover can clear both tables. The durable counters are also
    # the guard against accidentally re-keying the same day after such a loss.
    prefixes = ["UNLOGGED"] if op.get_bind().dialect.name == "postgresql" else []
    op.create_table(
        "signup_day_keys",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("secret", sa.LargeBinary(32), nullable=False),
        prefixes=prefixes,
    )
    op.create_table(
        "signup_ip_buckets",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("digest", sa.LargeBinary(32), primary_key=True),
        sa.Column("hits", sa.Integer, nullable=False),
        prefixes=prefixes,
    )


def downgrade():
    op.drop_table("signup_ip_buckets")
    op.drop_table("signup_day_keys")
    op.drop_table("signup_daily")
