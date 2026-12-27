"""Protect public-only companions and the two pet creation paths."""
from alembic import op

revision = "f320a61ec947"
down_revision = "d71c829afb04"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("pets") as batch:
        batch.create_check_constraint("ck_pet_public_primary", "NOT is_primary OR is_public")
        batch.create_check_constraint(
            "ck_pet_source",
            "(source_type = 'human-edited' AND photo_job_id IS NULL) OR "
            "(source_type = 'image-to-pet' AND photo_job_id IS NOT NULL AND parent_id IS NULL)",
        )


def downgrade():
    with op.batch_alter_table("pets") as batch:
        batch.drop_constraint("ck_pet_source", type_="check")
        batch.drop_constraint("ck_pet_public_primary", type_="check")
