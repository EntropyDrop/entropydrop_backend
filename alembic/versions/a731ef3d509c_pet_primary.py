"""An optional private Space companion for each pet owner."""
from alembic import op
import sqlalchemy as sa

revision = "a731ef3d509c"
down_revision = "13e82c5a70bf"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pets", sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("uq_pet_primary_owner", "pets", ["user_id"], unique=True,
                    postgresql_where=sa.text("is_primary"), sqlite_where=sa.text("is_primary"))


def downgrade():
    op.drop_index("uq_pet_primary_owner", table_name="pets")
    op.drop_column("pets", "is_primary")
