"""Account-owned Voxel Pet designs and unique likes."""
from alembic import op
import sqlalchemy as sa

revision = "13e82c5a70bf"
down_revision = "c0b9a4df617e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pets",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(32), nullable=False),
        sa.Column("species", sa.String(3), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("is_public", sa.Boolean(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("species IN ('dog', 'cat')", name="ck_pet_species"),
    )
    op.create_index("ix_pet_owner_updated", "pets", ["user_id", "updated_at", "id"])
    op.create_index("ix_pet_discovery", "pets", ["is_public", "published_at", "id"])
    op.create_table(
        "pet_likes",
        sa.Column("pet_id", sa.String(16), sa.ForeignKey("pets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.String(16), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_pet_likes_user_id", "pet_likes", ["user_id"])


def downgrade():
    op.drop_table("pet_likes")
    op.drop_table("pets")
