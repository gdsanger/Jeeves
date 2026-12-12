from django.db import migrations

FORWARD = """
CREATE OR REPLACE FUNCTION jeeves_audit_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit log is append-only (% blocked)', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER jeeves_audit_no_update_delete
    BEFORE UPDATE OR DELETE ON jeeves_audit_auditentry
    FOR EACH ROW EXECUTE FUNCTION jeeves_audit_append_only();

CREATE TRIGGER jeeves_audit_no_truncate
    BEFORE TRUNCATE ON jeeves_audit_auditentry
    FOR EACH STATEMENT EXECUTE FUNCTION jeeves_audit_append_only();
"""

REVERSE = """
DROP TRIGGER IF EXISTS jeeves_audit_no_truncate ON jeeves_audit_auditentry;
DROP TRIGGER IF EXISTS jeeves_audit_no_update_delete ON jeeves_audit_auditentry;
DROP FUNCTION IF EXISTS jeeves_audit_append_only();
"""


class Migration(migrations.Migration):
    """Enforce append-only at database level, not only in Python."""

    dependencies = [("jeeves_audit", "0001_initial")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
