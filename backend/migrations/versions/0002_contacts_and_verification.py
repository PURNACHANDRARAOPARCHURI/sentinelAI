"""contacts: verified mobile number + email per user (login by phone, OTP only to registered contacts)

Revision ID: 0002_contacts
Revises: 0001_initial
Create Date: 2026-11-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_contacts"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

# demo users get demo phone numbers (fictional, +91 98765 0000x range)
DEMO_PHONES = {
    "customer@sentinel.demo": "+919876500001",
    "analyst@sentinel.demo": "+919876500002",
    "admin@sentinel.demo": "+919876500003",
}


def upgrade() -> None:
    op.add_column("users", sa.Column("phone", sa.String(16), nullable=True))
    op.add_column("users", sa.Column("phone_verified", sa.Boolean, nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("email_verified", sa.Boolean, nullable=False, server_default=sa.false()))
    op.create_index("ux_users_phone", "users", ["phone"], unique=True)
    # users created before verification existed are grandfathered as verified (they could already log in)
    op.execute("UPDATE users SET email_verified = true")
    for email, phone in DEMO_PHONES.items():
        op.execute(
            sa.text("UPDATE users SET phone = :p, phone_verified = true WHERE email = :e AND phone IS NULL").bindparams(
                p=phone, e=email
            )
        )


def downgrade() -> None:
    op.drop_index("ux_users_phone", table_name="users")
    op.drop_column("users", "email_verified")
    op.drop_column("users", "phone_verified")
    op.drop_column("users", "phone")
