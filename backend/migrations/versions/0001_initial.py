"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-07
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)
NOW = sa.text("now()")
J = pg.JSONB
EMPTY_OBJ = sa.text("'{}'::jsonb")
EMPTY_ARR = sa.text("'[]'::jsonb")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="customer"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.CheckConstraint("role in ('customer','analyst','admin')", name="ck_users_role"),
    )
    op.create_index("ix_users_email", "users", ["email"])

    op.create_table(
        "refresh_tokens",
        sa.Column("jti", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])

    op.create_table(
        "accounts",
        sa.Column("account_no", sa.String(34), primary_key=True),
        sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id")),
        sa.Column("holder_name", sa.String(120), nullable=False),
        sa.Column("balance", sa.Numeric(16, 2), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("is_blacklisted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.CheckConstraint("balance >= 0", name="ck_accounts_balance_nonneg"),
    )
    op.create_index("ix_accounts_user_id", "accounts", ["user_id"])

    op.create_table(
        "transactions",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("ts", TS, nullable=False, server_default=NOW),
        sa.Column("sender_acct", sa.String(34), nullable=False),
        sa.Column("receiver_acct", sa.String(34), nullable=False),
        sa.Column("amount", sa.Numeric(16, 2), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("location", sa.String(80)),
        sa.Column("device_id", sa.String(80)),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING_EXECUTION"),
        sa.Column("final_score", sa.Float, nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("latency_ms", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("created_by", sa.Uuid),
        sa.Column("failure_reason", sa.String(120)),
        sa.CheckConstraint("amount > 0", name="ck_txn_amount_pos"),
        sa.CheckConstraint("decision in ('APPROVE','STEP_UP','REVIEW')", name="ck_txn_decision"),
        sa.CheckConstraint("type in ('UPI','NEFT','IMPS','RTGS','CASH_OUT','TRANSFER','PAYMENT')",
                           name="ck_txn_type"),
    )
    op.create_index("ix_txn_sender_ts", "transactions", ["sender_acct", "ts"])
    op.create_index("ix_txn_receiver_ts", "transactions", ["receiver_acct", "ts"])
    op.create_index("ix_txn_decision_ts", "transactions", ["decision", "ts"])

    op.create_table(
        "account_features",
        sa.Column("account_no", sa.String(34), primary_key=True),
        sa.Column("features", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "graph_edges",
        sa.Column("src_acct", sa.String(34), primary_key=True),
        sa.Column("dst_acct", sa.String(34), primary_key=True),
        sa.Column("tx_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("amount_sum", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("first_ts", TS, nullable=False),
        sa.Column("last_ts", TS, nullable=False),
    )
    op.create_index("ix_edges_dst", "graph_edges", ["dst_acct"])
    op.create_index("ix_edges_last_ts", "graph_edges", ["last_ts"])

    op.create_table(
        "account_graph_features",
        sa.Column("account_no", sa.String(34), primary_key=True),
        sa.Column("in_degree", sa.Integer, nullable=False, server_default="0"),
        sa.Column("out_degree", sa.Integer, nullable=False, server_default="0"),
        sa.Column("fan_in_ratio", sa.Float, nullable=False, server_default="0"),
        sa.Column("unique_counterparties_24h", sa.Integer, nullable=False, server_default="0"),
        sa.Column("hops_to_blacklist", sa.Integer, nullable=False, server_default="99"),
        sa.Column("cycle_count_3", sa.Integer, nullable=False, server_default="0"),
        sa.Column("pagerank", sa.Float, nullable=False, server_default="0"),
        sa.Column("pass_through_ratio", sa.Float, nullable=False, server_default="0"),
        sa.Column("account_age_days", sa.Float, nullable=False, server_default="0"),
        sa.Column("gnn_score", sa.Float, nullable=False, server_default="0"),
        sa.Column("mule_score", sa.Float, nullable=False, server_default="0"),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "predictions",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("txn_id", sa.Uuid, sa.ForeignKey("transactions.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("model_version", sa.String(64), nullable=False),
        sa.Column("scores", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("breakdown", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("shap_top", J, nullable=False, server_default=EMPTY_ARR),
        sa.Column("features", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("degraded", J, nullable=False, server_default=EMPTY_ARR),
        sa.Column("path", sa.String(16), nullable=False, server_default="fast"),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "agent_outputs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("txn_id", sa.Uuid, sa.ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent", sa.String(16), nullable=False),
        sa.Column("score", sa.Float, nullable=False),
        sa.Column("confidence", sa.Float, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("evidence", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("duration_ms", sa.Float, nullable=False),
        sa.Column("timed_out", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("txn_id", "agent", name="uq_agent_outputs_txn_agent"),
        sa.CheckConstraint("agent in ('behavioral','context','rag','network')", name="ck_agent_name"),
    )

    op.create_table(
        "explanations",
        sa.Column("txn_id", sa.Uuid, sa.ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("model", sa.String(80)),
        sa.Column("guardrail", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "review_cases",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("txn_id", sa.Uuid, sa.ForeignKey("transactions.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("priority", sa.Float, nullable=False),
        sa.Column("assigned_to", sa.Uuid),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
    )
    op.create_index("ix_cases_status_priority", "review_cases", ["status", "priority"])

    op.create_table(
        "analyst_labels",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("case_id", sa.Uuid, sa.ForeignKey("review_cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("txn_id", sa.Uuid, nullable=False),
        sa.Column("analyst_id", sa.Uuid, nullable=False),
        sa.Column("label", sa.String(16), nullable=False),
        sa.Column("comment", sa.Text),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.CheckConstraint("label in ('fraud','legit','escalate')", name="ck_label"),
    )
    op.create_index("ix_analyst_labels_txn_id", "analyst_labels", ["txn_id"])

    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Uuid),
        sa.Column("txn_id", sa.Uuid),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("is_read", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.UniqueConstraint("txn_id", "channel", "subject", name="uq_notification_once"),
    )
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])

    op.create_table(
        "rules",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(80), nullable=False, unique=True),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("params", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("action", sa.String(16), nullable=False, server_default="REVIEW"),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
        sa.CheckConstraint("kind in ('sender_blacklist','receiver_blacklist','device_blacklist',"
                           "'velocity','amount_cap','type_amount_cap')", name="ck_rule_kind"),
        sa.CheckConstraint("action in ('APPROVE','STEP_UP','REVIEW')", name="ck_rule_action"),
    )

    op.create_table(
        "settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "policy_docs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("url", sa.String(500)),
        sa.Column("version", sa.String(40), nullable=False, server_default="1"),
        sa.Column("checksum", sa.String(64), nullable=False, unique=True),
        sa.Column("chunk_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("ingested_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "model_registry",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("hf_repo", sa.String(200)),
        sa.Column("hf_revision", sa.String(80)),
        sa.Column("metrics", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("stage", sa.String(16), nullable=False, server_default="staging"),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("promoted_at", TS),
        sa.UniqueConstraint("name", "version", name="uq_model_name_version"),
        sa.CheckConstraint("stage in ('staging','production','archived')", name="ck_model_stage"),
    )
    # at most one production model per name
    op.create_index("uq_model_one_production", "model_registry", ["name"], unique=True,
                    postgresql_where=sa.text("stage = 'production'"))

    op.create_table(
        "audit_log",
        sa.Column("seq", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("ts", TS, nullable=False, server_default=NOW),
        sa.Column("actor", sa.String(80), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("entity", sa.String(120), nullable=False),
        sa.Column("details", J, nullable=False, server_default=EMPTY_OBJ),
        sa.UniqueConstraint("action", "entity", "actor", "ts", name="uq_audit_dedupe"),
    )
    op.create_index("ix_audit_log_ts", "audit_log", ["ts"])
    op.create_index("ix_audit_log_action", "audit_log", ["action"])
    op.execute("CREATE INDEX ix_audit_details_gin ON audit_log USING gin (details jsonb_path_ops)")

    op.create_table(
        "outbox_dead_letter",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("payload", J, nullable=False, server_default=EMPTY_OBJ),
        sa.Column("error", sa.Text, nullable=False),
        sa.Column("ts", TS, nullable=False, server_default=NOW),
    )

    # ---- insert-only audit log: trigger blocks UPDATE/DELETE even for the owner
    op.execute("""
        CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'audit_log is insert-only (% blocked)', TG_OP;
        END; $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trg_audit_log_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_log
        FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();
    """)
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM PUBLIC")

    # ---- least-privilege roles (best effort: Neon/managed plans may not allow CREATE ROLE here;
    #      in that case create them in the Neon console and run the GRANTs from README).
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sentinel_app') THEN
            CREATE ROLE sentinel_app NOLOGIN;
          END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sentinel_readonly') THEN
            CREATE ROLE sentinel_readonly NOLOGIN;
          END IF;
          GRANT USAGE ON SCHEMA public TO sentinel_app, sentinel_readonly;
          GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO sentinel_app;
          REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM sentinel_app;
          GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sentinel_app;
          GRANT SELECT ON ALL TABLES IN SCHEMA public TO sentinel_readonly;
        EXCEPTION WHEN insufficient_privilege THEN
          RAISE NOTICE 'skipping role creation: insufficient privilege';
        END $$;
    """)

    # ---- retraining dataset view (feedback loop): analyst labels joined with features
    op.execute("""
        CREATE VIEW v_retraining_dataset AS
        SELECT DISTINCT ON (l.txn_id)
               l.txn_id, t.ts, t.amount, t.type, t.sender_acct, t.receiver_acct,
               p.features, p.scores, p.model_version,
               CASE WHEN l.label = 'fraud' THEN 1 ELSE 0 END AS is_fraud,
               l.label, l.created_at AS labelled_at
        FROM analyst_labels l
        JOIN transactions t ON t.id = l.txn_id
        LEFT JOIN predictions p ON p.txn_id = l.txn_id
        WHERE l.label IN ('fraud','legit')
        ORDER BY l.txn_id, l.created_at DESC;
    """)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_retraining_dataset")
    op.execute("DROP TRIGGER IF EXISTS trg_audit_log_immutable ON audit_log")
    op.execute("DROP FUNCTION IF EXISTS audit_log_immutable()")
    for t in ["outbox_dead_letter", "audit_log", "model_registry", "policy_docs", "settings", "rules",
              "notifications", "analyst_labels", "review_cases", "explanations", "agent_outputs",
              "predictions", "account_graph_features", "graph_edges", "account_features",
              "transactions", "accounts", "refresh_tokens", "users"]:
        op.drop_table(t)
