"""account opening: KYC application per customer, approved by an admin before the account exists

Revision ID: 0003_applications
Revises: 0002_contacts
Create Date: 2026-11-09

Aadhaar / PAN are never stored in full: last 4 characters (for display) + a keyed HMAC (to stop the same
identity opening duplicate applications). Existing customers (who already have accounts) are back-filled as
'approved' so nothing changes for them.
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_applications"
down_revision = "0002_contacts"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "customer_profiles",
        sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("account_type", sa.String(16), nullable=False, server_default="savings"),
        sa.Column("date_of_birth", sa.Date, nullable=True),
        sa.Column("gender", sa.String(16), nullable=True),
        sa.Column("father_name", sa.String(120), nullable=True),
        sa.Column("marital_status", sa.String(16), nullable=True),
        sa.Column("address_line1", sa.String(200), nullable=True),
        sa.Column("address_line2", sa.String(200), nullable=True),
        sa.Column("city", sa.String(80), nullable=True),
        sa.Column("state", sa.String(60), nullable=True),
        sa.Column("pincode", sa.String(6), nullable=True),
        sa.Column("occupation", sa.String(40), nullable=True),
        sa.Column("annual_income", sa.String(24), nullable=True),
        sa.Column("pan_last4", sa.String(4), nullable=True),
        sa.Column("pan_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("aadhaar_last4", sa.String(4), nullable=True),
        sa.Column("aadhaar_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("nominee_name", sa.String(120), nullable=True),
        sa.Column("nominee_relation", sa.String(30), nullable=True),
        sa.Column("reject_reason", sa.String(300), nullable=True),
        sa.Column("reviewed_by", sa.Uuid, nullable=True),
        sa.Column("reviewed_at", TS, nullable=True),
        sa.Column("submitted_at", TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status in ('pending','approved','rejected')", name="ck_profile_status"),
    )
    op.create_index("ix_customer_profiles_status", "customer_profiles", ["status"])
    # customers that already hold an account were opened before approvals existed
    op.execute(
        """
        INSERT INTO customer_profiles (user_id, status, account_type, reviewed_at)
        SELECT DISTINCT u.id, 'approved', 'savings', now()
        FROM users u JOIN accounts a ON a.user_id = u.id
        WHERE u.role = 'customer'
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index("ix_customer_profiles_status", table_name="customer_profiles")
    op.drop_table("customer_profiles")
