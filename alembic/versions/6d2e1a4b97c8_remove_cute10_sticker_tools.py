"""Remove the two sticker tools from the CUTE-10cm catalog for new orders."""
from alembic import op
import sqlalchemy as sa

revision = "6d2e1a4b97c8"
down_revision = "e5748c37bd21"
branch_labels = None
depends_on = None

TOOL_NAMES = ("Tweezers", "Flat-head screwdriver")


def _update_catalog(*, restore):
    products = sa.table(
        "model_sales_limits",
        sa.column("id", sa.String(16)),
        sa.column("model_type", sa.String(100)),
        sa.column("order_type", sa.String(20)),
        sa.column("kit_specifications", sa.JSON()),
    )
    connection = op.get_bind()
    kits = connection.execute(
        sa.select(products.c.id, products.c.kit_specifications)
        .where(products.c.model_type == "Cute DIY Kit", products.c.order_type == "print")
        .with_for_update()
    ).mappings().all()
    for kit in kits:
        specs = kit["kit_specifications"]
        if not specs or specs.get("product_name") != "CUTE-10cm DIY kit":
            continue
        materials = specs.get("materials")
        if not isinstance(materials, list):
            continue
        if restore:
            present = {item["name"] for item in materials}
            updated = materials + [
                {"name": name, "quantity": 1, "description": "For sticker application."}
                for name in TOOL_NAMES if name not in present
            ]
        else:
            updated = [item for item in materials if item.get("name") not in TOOL_NAMES]
        if updated != materials:
            connection.execute(
                products.update().where(products.c.id == kit["id"])
                .values(kit_specifications={**specs, "materials": updated})
            )


def upgrade():
    _update_catalog(restore=False)


def downgrade():
    _update_catalog(restore=True)
