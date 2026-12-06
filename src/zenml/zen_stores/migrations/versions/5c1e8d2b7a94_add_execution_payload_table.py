"""add execution payload table [5c1e8d2b7a94].

Revision ID: 5c1e8d2b7a94
Revises: 0.99.0
Create Date: 2026-12-06 14:00:00.000000

"""

from typing import List

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision = "5c1e8d2b7a94"
down_revision = "0.99.0"
branch_labels = None
depends_on = None

PAYLOAD_DIGEST_TYPE = sa.String(64).with_variant(
    mysql.VARCHAR(64, charset="ascii", collation="ascii_bin"),
    "mysql",
    "mariadb",
)

REFERENCE_COLUMNS = {
    "pipeline_snapshot": [
        "pipeline_configuration_payload_id",
        "client_environment_payload_id",
        "pipeline_spec_payload_id",
        "source_code_payload_id",
    ],
    "step_configuration": ["config_payload_id"],
    "step_run": ["source_code_payload_id", "docstring_payload_id"],
    "pipeline_run": ["orchestrator_environment_payload_id"],
}


def _add_reference_columns(table: str, columns: List[str]) -> None:
    """Add nullable payload reference columns to a table.

    Alembic's batch mode emits one ALTER TABLE per column on MySQL, and each
    statement adds an InnoDB instant row version, of which a table has at
    most 64. One statement per table adds one.

    Args:
        table: The table.
        columns: The names of the columns.
    """
    dialect = op.get_context().dialect
    if dialect.name in {"mysql", "mariadb"}:
        column_type = PAYLOAD_DIGEST_TYPE.compile(dialect=dialect)
        op.execute(
            f"ALTER TABLE `{table}` "
            + ", ".join(
                f"ADD COLUMN `{column}` {column_type} NULL"
                for column in columns
            )
        )
    else:
        with op.batch_alter_table(table, schema=None) as batch_op:
            for column in columns:
                batch_op.add_column(
                    sa.Column(column, PAYLOAD_DIGEST_TYPE, nullable=True)
                )


def upgrade() -> None:
    """Upgrade database schema and/or data, creating a new revision."""
    op.create_table(
        "execution_payload",
        sa.Column("sha256", PAYLOAD_DIGEST_TYPE, nullable=False),
        sa.Column(
            "payload",
            sa.LargeBinary().with_variant(mysql.LONGBLOB, "mysql", "mariadb"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("sha256"),
    )
    for table, columns in REFERENCE_COLUMNS.items():
        _add_reference_columns(table, columns)


def downgrade() -> None:
    """Downgrade database schema and/or data back to the previous revision.

    Raises:
        RuntimeError: If execution payloads are stored. Their texts exist
            nowhere else, so dropping the table would lose them.
    """
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM execution_payload LIMIT 1"))
        .first()
    ):
        raise RuntimeError(
            "Unable to downgrade: the execution_payload table stores texts "
            "that exist nowhere else. Restore the database from the backup "
            "taken before the upgrade instead."
        )
    for table, columns in REFERENCE_COLUMNS.items():
        with op.batch_alter_table(table, schema=None) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
    op.drop_table("execution_payload")
