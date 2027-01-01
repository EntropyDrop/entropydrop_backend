"""Keep direct text prompts on the original pet, independent of reference images."""
from alembic import op
import sqlalchemy as sa

revision = "2ac416ce75b0"
down_revision = "ced7b691ce05"
branch_labels = None
depends_on = None


def upgrade():
    # Historical image-backed prompts remain readable in place. Never infer a
    # missing prompt from a receipt or expose it to another pet sharing a job.
    op.create_table(
        "pet_text_prompts",
        sa.Column("pet_id", sa.String(16), sa.ForeignKey("pets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("prompt", sa.String(300), nullable=False),
        sa.CheckConstraint("length(prompt) BETWEEN 1 AND 300", name="ck_pet_text_prompt_length"),
    )


def downgrade():
    db = op.get_bind()
    if (db.scalar(sa.text("SELECT 1 FROM pet_text_prompts LIMIT 1"))
            or db.scalar(sa.text("SELECT 1 FROM pet_photo_jobs WHERE retain_generation_details "
                                 "AND status IN ('pending', 'processing') LIMIT 1"))):
        raise RuntimeError("Text pet history exists or jobs are in flight. Keep the prompt schema.")
    op.drop_table("pet_text_prompts")
