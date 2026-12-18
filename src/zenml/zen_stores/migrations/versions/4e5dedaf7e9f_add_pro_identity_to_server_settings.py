"""Add ZenML Pro identity to server settings [4e5dedaf7e9f].

Revision ID: 4e5dedaf7e9f
Revises: 0.99.0
Create Date: 2026-11-30 19:30:00.000000

"""

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision = "4e5dedaf7e9f"
down_revision = "0.99.0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Upgrade database schema and/or data, creating a new revision."""
    with op.batch_alter_table("server_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("pro_workspace_id", sa.Uuid(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("pro_organization_id", sa.Uuid(), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "pro_organization_name",
                sqlmodel.sql.sqltypes.AutoString(),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "pro_workspace_name",
                sqlmodel.sql.sqltypes.AutoString(),
                nullable=True,
            )
        )


def downgrade() -> None:
    """Downgrade database schema and/or data back to the previous revision."""
    with op.batch_alter_table("server_settings", schema=None) as batch_op:
        batch_op.drop_column("pro_workspace_name")
        batch_op.drop_column("pro_organization_name")
        batch_op.drop_column("pro_organization_id")
        batch_op.drop_column("pro_workspace_id")
