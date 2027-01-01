"""Save opted-in text details with the original pet and its reference."""
from alembic import op
import sqlalchemy as sa

revision = "ced7b691ce05"
down_revision = "ebd4c1a79302"
branch_labels = None
depends_on = None


def upgrade():
    # Older clients promised a design-only save. Never backfill their prompts.
    op.add_column("pet_photo_jobs", sa.Column("retain_generation_details", sa.Boolean(),
                                             nullable=False, server_default=sa.false()))
    op.add_column("pet_reference_images", sa.Column("prompt", sa.String(300), nullable=True))


def downgrade():
    connection = op.get_bind()
    if (connection.scalar(sa.text("SELECT 1 FROM pet_reference_images WHERE prompt IS NOT NULL LIMIT 1"))
            or connection.scalar(sa.text("SELECT 1 FROM pet_photo_jobs WHERE retain_generation_details "
                                         "AND status IN ('pending', 'processing') LIMIT 1"))):
        raise RuntimeError("Text pet history exists or jobs are in flight. Keep the generation detail schema.")
    op.drop_column("pet_reference_images", "prompt")
    op.drop_column("pet_photo_jobs", "retain_generation_details")
