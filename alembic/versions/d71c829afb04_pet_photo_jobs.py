"""Private, idempotent image-to-pet generation receipts."""
from alembic import op
import sqlalchemy as sa

revision = "d71c829afb04"
down_revision = "b926d31ce7a4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pet_photo_jobs",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("source_rights", sa.String(16), nullable=False),
        sa.Column("license", sa.String(64), nullable=False),
        sa.Column("pro_priority", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("credits_charged", sa.Integer(), nullable=False),
        sa.Column("credits_refunded", sa.Boolean(), nullable=False),
        sa.Column("result", sa.JSON(none_as_null=True)),
        sa.Column("error", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "request_id", name="uq_pet_photo_request"),
    )
    op.create_index("ix_pet_photo_active", "pet_photo_jobs", ["status", "created_at"])


def downgrade():
    op.drop_table("pet_photo_jobs")
