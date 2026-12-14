"""Add model deployment tracking [eaf456cd03f8].

Revision ID: eaf456cd03f8
Revises: 4e5dedaf7e9f
Create Date: 2026-12-08 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "eaf456cd03f8"
down_revision = "4e5dedaf7e9f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Upgrade database schema and/or data, creating a new revision."""
    with op.batch_alter_table("model_version", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("producer_run_id", sa.Uuid(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_model_version_producer_run_id_pipeline_run",
            "pipeline_run",
            ["producer_run_id"],
            ["id"],
            ondelete="SET NULL",
        )

    with op.batch_alter_table("service", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("artifact_version_id", sa.Uuid(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_service_artifact_version_id_artifact_version",
            "artifact_version",
            ["artifact_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.add_column(
            sa.Column("model_deployer_id", sa.Uuid(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_service_model_deployer_id_stack_component",
            "stack_component",
            ["model_deployer_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.add_column(
            sa.Column("previous_service_id", sa.Uuid(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_service_previous_service_id_service",
            "service",
            ["previous_service_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_table(
        "model_version_stage_transition",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created", sa.DateTime(), nullable=False),
        sa.Column("updated", sa.DateTime(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("model_id", sa.Uuid(), nullable=False),
        sa.Column("model_version_id", sa.Uuid(), nullable=False),
        sa.Column("replaced_model_version_id", sa.Uuid(), nullable=True),
        sa.Column("from_stage", sa.TEXT(), nullable=True),
        sa.Column("to_stage", sa.TEXT(), nullable=True),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["project.id"],
            name="fk_model_version_stage_transition_project_id_project",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name="fk_model_version_stage_transition_user_id_user",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"],
            ["model.id"],
            name="fk_model_version_stage_transition_model_id_model",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_version_id"],
            ["model_version.id"],
            name="fk_model_version_stage_transition_model_version_id_model_version",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["replaced_model_version_id"],
            ["model_version.id"],
            name="fk_model_version_stage_transition_replaced_model_version_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    """Downgrade database schema and/or data back to the previous revision."""
    op.drop_table("model_version_stage_transition")

    with op.batch_alter_table("service", schema=None) as batch_op:
        batch_op.drop_constraint(
            "fk_service_previous_service_id_service",
            type_="foreignkey",
        )
        batch_op.drop_column("previous_service_id")
        batch_op.drop_constraint(
            "fk_service_model_deployer_id_stack_component",
            type_="foreignkey",
        )
        batch_op.drop_column("model_deployer_id")
        batch_op.drop_constraint(
            "fk_service_artifact_version_id_artifact_version",
            type_="foreignkey",
        )
        batch_op.drop_column("artifact_version_id")

    with op.batch_alter_table("model_version", schema=None) as batch_op:
        batch_op.drop_constraint(
            "fk_model_version_producer_run_id_pipeline_run",
            type_="foreignkey",
        )
        batch_op.drop_column("producer_run_id")
