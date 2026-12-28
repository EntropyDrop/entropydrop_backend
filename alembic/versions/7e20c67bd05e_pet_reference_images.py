"""Keep sanitized generation inputs separate from public pet data."""
from alembic import op
import sqlalchemy as sa

revision = "7e20c67bd05e"
down_revision = "b738e0649c25"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pet_reference_images",
        sa.Column("pet_id", sa.String(16), sa.ForeignKey("pets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("jpeg", sa.LargeBinary(), nullable=False),
    )


def downgrade():
    op.drop_table("pet_reference_images")
