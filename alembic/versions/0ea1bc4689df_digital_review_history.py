"""Record operator decisions on digital checkout reviews."""
from alembic import op
import sqlalchemy as sa

revision = "0ea1bc4689df"
down_revision = "8ac4fd62310e"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("digital_checkouts", sa.Column("review_history", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("digital_checkouts", "review_history")
