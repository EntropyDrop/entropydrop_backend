"""Keep internal diagnostics and acknowledgement on Photo to Pet receipts."""
from alembic import op
import sqlalchemy as sa

revision = "e84072da9c35"
down_revision = "6d2e1a4b97c8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pet_photo_jobs", sa.Column("monitor_failure", sa.String(40)))
    op.add_column("pet_photo_jobs", sa.Column("monitor_cleared_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("pet_photo_jobs", "monitor_cleared_at")
    op.drop_column("pet_photo_jobs", "monitor_failure")
