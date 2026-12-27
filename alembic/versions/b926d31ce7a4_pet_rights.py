"""Record pet provenance and rights without inferring grants on old public saves."""
from alembic import op
import sqlalchemy as sa

revision = "b926d31ce7a4"
down_revision = "a731ef3d509c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("pets", sa.Column("source_type", sa.String(16), nullable=False, server_default="human-edited"))
    op.add_column("pets", sa.Column("parent_id", sa.String(16)))
    op.add_column("pets", sa.Column("photo_job_id", sa.String(64)))
    op.add_column("pets", sa.Column("license", sa.String(64), nullable=False, server_default="unknown"))
    op.add_column("pets", sa.Column("public_license", sa.String(64)))
    op.add_column("pets", sa.Column("license_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("pets", sa.Column("license_granted_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE pets SET is_primary = false WHERE is_primary AND NOT is_public")


def downgrade():
    for name in ("license_granted_at", "license_version", "public_license", "license",
                 "photo_job_id", "parent_id", "source_type"):
        op.drop_column("pets", name)
