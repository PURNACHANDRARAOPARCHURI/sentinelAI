"""renumber customer accounts opened before the 12-character format (2 letters + 10 digits)

Revision ID: 0005_acct_format
Revises: 0004_staff
Create Date: 2026-11-09

Early self-registration created 'SB' + 12 digits (14 chars). Payments now validate ^[A-Z]{2}\\d{10}$, so those
customers could not select their own account as the sender. Each such account gets
prefix + last 10 digits (or a fresh random number on collision), applied to every table that stores account
numbers (no FKs exist on them). The mapping is written to the audit log.
"""

import json
import re
import secrets

import sqlalchemy as sa
from alembic import op

revision = "0005_acct_format"
down_revision = "0004_staff"
branch_labels = None
depends_on = None

OK = re.compile(r"^[A-Z]{2}\d{10}$")
REFS = [
    ("transactions", "sender_acct"),
    ("transactions", "receiver_acct"),
    ("graph_edges", "src_acct"),
    ("graph_edges", "dst_acct"),
    ("account_features", "account_no"),
    ("account_graph_features", "account_no"),
]


def upgrade() -> None:
    conn = op.get_bind()
    existing = {r[0] for r in conn.execute(sa.text("SELECT account_no FROM accounts"))}
    rows = conn.execute(sa.text("SELECT account_no FROM accounts WHERE user_id IS NOT NULL")).fetchall()
    mapping: dict[str, str] = {}
    for (old,) in rows:
        if OK.match(old):
            continue
        prefix = old[:2] if old[:2].isalpha() else "SB"
        digits = re.sub(r"\D", "", old)
        new = prefix + digits[-10:].rjust(10, "0")
        while new in existing:
            new = prefix + "".join(secrets.choice("0123456789") for _ in range(10))
        existing.add(new)
        mapping[old] = new
    for old, new in mapping.items():
        conn.execute(sa.text("UPDATE accounts SET account_no = :n WHERE account_no = :o"), {"n": new, "o": old})
        for table, col in REFS:
            conn.execute(sa.text(f"UPDATE {table} SET {col} = :n WHERE {col} = :o"), {"n": new, "o": old})  # noqa: S608 - fixed identifiers
    if mapping:
        conn.execute(
            sa.text(
                "INSERT INTO audit_log (actor, action, entity, details) "
                "VALUES ('system:migration', 'accounts_renumbered', 'accounts', CAST(:d AS jsonb))"
            ),
            {"d": json.dumps({"mapping": mapping, "reason": "12-character account number format"})},
        )


def downgrade() -> None:
    pass  # renumbering is not reversed (the audit log keeps the old -> new mapping)
