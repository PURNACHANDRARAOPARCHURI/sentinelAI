"""staff onboarding: staff accounts are requested and must be approved by an existing admin

Revision ID: 0004_staff
Revises: 0003_applications
Create Date: 2026-11-09

approval_status on users: approved | pending | rejected. Existing users are 'approved'.
A pending/rejected user can never sign in, whatever role they asked for (no self-made admins).
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_staff"
down_revision = "0003_applications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("approval_status", sa.String(16), nullable=False, server_default="approved")
    )
    op.add_column("users", sa.Column("employee_id", sa.String(20), nullable=True))
    op.add_column("users", sa.Column("requested_role", sa.String(16), nullable=True))
    op.add_column("users", sa.Column("approval_note", sa.String(300), nullable=True))
    op.create_index("ux_users_employee_id", "users", ["employee_id"], unique=True)
    op.create_check_constraint(
        "ck_users_approval", "users", "approval_status in ('approved','pending','rejected')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_approval", "users", type_="check")
    op.drop_index("ux_users_employee_id", table_name="users")
    for c in ("approval_note", "requested_role", "employee_id", "approval_status"):
        op.drop_column("users", c)
