"""Keep the pet photo license snapshot without a separate source declaration."""
from alembic import op
import sqlalchemy as sa

revision = "ac6e03c29b57"
down_revision = "f320a61ec947"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_column("pet_photo_jobs", "source_rights")


def downgrade():
    # Reconstruct the previous declaration from the immutable job license.
    op.add_column("pet_photo_jobs", sa.Column("source_rights", sa.String(16)))
    op.execute(
        "UPDATE pet_photo_jobs SET source_rights = "
        "CASE WHEN license = 'source-license' THEN 'external' ELSE 'original' END"
    )
    with op.batch_alter_table("pet_photo_jobs") as batch:
        batch.alter_column("source_rights", existing_type=sa.String(16), nullable=False)
