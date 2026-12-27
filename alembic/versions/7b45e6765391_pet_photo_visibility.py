"""Remember the owner's preferred visibility when saving a generated pet."""
from alembic import op
import sqlalchemy as sa

revision = "7b45e6765391"
down_revision = "ac6e03c29b57"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pet_photo_jobs", sa.Column("is_public", sa.Boolean(), nullable=True))


def downgrade():
    op.drop_column("pet_photo_jobs", "is_public")
