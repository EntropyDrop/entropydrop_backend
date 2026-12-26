"""Add unique constraint on user_likes(user_id, log_id) and remove legacy subscription sales limits."""
from alembic import op
import sqlalchemy as sa

revision = "9b3f6c2e1d4a"
down_revision = "0ea1bc4689df"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()

    # Track logs with duplicate likes before deduplicating so their likes_count can be reconciled.
    duplicate_log_ids = [
        row[0]
        for row in conn.execute(
            sa.text(
                """
                SELECT DISTINCT log_id
                FROM user_likes
                GROUP BY user_id, log_id
                HAVING COUNT(*) > 1
                """
            )
        ).fetchall()
    ]

    if duplicate_log_ids:
        conn.execute(
            sa.text(
                """
                DELETE FROM user_likes
                WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY user_id, log_id
                                   ORDER BY created_at ASC, id ASC
                               ) AS rn
                        FROM user_likes
                    ) ranked
                    WHERE rn > 1
                )
                """
            )
        )
        for log_id in duplicate_log_ids:
            conn.execute(
                sa.text(
                    """
                    UPDATE generation_logs
                    SET likes_count = (
                        SELECT COUNT(*) FROM user_likes WHERE user_likes.log_id = :log_id
                    )
                    WHERE id = :log_id
                    """
                ),
                {"log_id": log_id},
            )

    op.create_unique_constraint(
        "uq_user_likes_user_log",
        "user_likes",
        ["user_id", "log_id"],
    )

    # Remove retired legacy subscription rows from model_sales_limits (BE-BILL-1).
    conn.execute(
        sa.text("DELETE FROM model_sales_limits WHERE order_type = 'subscription'")
    )


def downgrade():
    op.drop_constraint("uq_user_likes_user_log", "user_likes", type_="unique")
