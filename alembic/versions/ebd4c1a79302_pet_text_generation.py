"""Distinguish pet prompts from photos without storing the text itself."""
from alembic import op
import sqlalchemy as sa

revision = "ebd4c1a79302"
down_revision = "9ac0b43d7e61"
branch_labels = None
depends_on = None


def _source_constraint(*, allow_text):
    generated = "source_type IN ('image-to-pet', 'text-to-pet')" if allow_text else "source_type = 'image-to-pet'"
    with op.batch_alter_table("pets") as batch:
        batch.drop_constraint("ck_pet_source", type_="check")
        batch.create_check_constraint(
            "ck_pet_source",
            "(source_type = 'human-edited' AND photo_job_id IS NULL) OR "
            f"({generated} AND photo_job_id IS NOT NULL AND parent_id IS NULL)",
        )


def upgrade():
    with op.batch_alter_table("pet_photo_jobs") as batch:
        batch.add_column(sa.Column("text_species", sa.String(3), nullable=True))
        batch.create_check_constraint("ck_pet_text_species", "text_species IN ('dog', 'cat')")
    _source_constraint(allow_text=True)


def downgrade():
    # Disable the feature to roll back an active release. Do not recategorize
    # a text-generated design as a user's photo or drop its receipt provenance.
    connection = op.get_bind()
    if (connection.scalar(sa.text("SELECT 1 FROM pet_photo_jobs WHERE text_species IS NOT NULL LIMIT 1"))
            or connection.scalar(sa.text("SELECT 1 FROM pets WHERE source_type = 'text-to-pet' LIMIT 1"))):
        raise RuntimeError("Text pet history exists. Disable PET_TEXT_ENABLED and keep this schema.")
    _source_constraint(allow_text=False)
    with op.batch_alter_table("pet_photo_jobs") as batch:
        batch.drop_constraint("ck_pet_text_species", type_="check")
        batch.drop_column("text_species")
