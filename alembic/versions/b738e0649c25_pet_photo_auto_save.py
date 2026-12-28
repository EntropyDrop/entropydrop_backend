"""Opt in to saving new photo results without publishing existing receipts."""
from alembic import op
import sqlalchemy as sa

revision = "b738e0649c25"
down_revision = "7b45e6765391"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("pet_photo_jobs") as batch:
        batch.add_column(sa.Column("auto_save", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("saved_pet_id", sa.String(16), nullable=True))
        batch.create_foreign_key("fk_pet_photo_saved_pet", "pets", ["saved_pet_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_pet_photo_jobs_saved_pet_id", ["saved_pet_id"])


def downgrade():
    with op.batch_alter_table("pet_photo_jobs") as batch:
        batch.drop_index("ix_pet_photo_jobs_saved_pet_id")
        batch.drop_constraint("fk_pet_photo_saved_pet", type_="foreignkey")
        batch.drop_column("saved_pet_id")
        batch.drop_column("auto_save")
