"""Unit and wiring tests for the radio-db backup bucket and its identity."""

import pytest

from oke import backups
from tests.conftest import build_config

COMPARTMENT = "ocid1.compartment.oc1..testcompartment000000000000000000"
TENANCY = "ocid1.tenancy.oc1..aaaaaaaaroot0000000000000000000000"
VAULT = "ocid1.vault.oc1.eu-stockholm-1.testvault0000000000000000000000"


class TestPolicyStatements:
    """The backup key can reach one bucket and nothing else."""

    def test_every_statement_is_scoped_to_the_bucket(self):
        statements = backups.backup_policy_statements(COMPARTMENT, "radio-db-backups")
        assert statements
        for statement in statements:
            assert statement.endswith("where target.bucket.name = 'radio-db-backups'")
            assert statement.startswith(
                f"Allow group {backups.DB_BACKUP_GROUP_NAME} to "
            )

    def test_only_objects_are_writable(self):
        # manage buckets would let a leaked key delete the bucket itself.
        statements = backups.backup_policy_statements(COMPARTMENT, "radio-db-backups")
        assert any("to manage objects" in s for s in statements)
        assert not any("manage buckets" in s for s in statements)
        assert not any("all-resources" in s for s in statements)

    def test_root_compartment_is_spelled_tenancy(self):
        statements = backups.backup_policy_statements(
            TENANCY, "radio-db-backups", TENANCY
        )
        for statement in statements:
            assert " in tenancy where " in statement
            assert TENANCY not in statement

    def test_s3_endpoint(self):
        assert backups.s3_endpoint("ns", "eu-stockholm-1") == (
            "https://ns.compat.objectstorage.eu-stockholm-1.oraclecloud.com"
        )


class TestConfig:
    """Backups are opt-in and need the tenancy for their IAM resources."""

    def test_off_by_default(self):
        assert build_config().db_backup_bucket is None
        assert backups.create_db_backup_storage(build_config()) is None

    def test_requires_tenancy(self):
        with pytest.raises(ValueError, match="tenancy-id"):
            build_config(
                db_backup_bucket="radio-db-backups",
                db_backup_user_email="ops@example.com",
            )

    @pytest.mark.parametrize("email", [None, "", "   ", "not-an-address"])
    def test_requires_an_email(self, email):
        # Identity domains reject a user without one, but only mid-apply,
        # after the bucket and group already exist.
        with pytest.raises(ValueError, match="db-backup-user-email"):
            build_config(
                tenancy_id=TENANCY,
                vault_id=VAULT,
                db_backup_bucket="radio-db-backups",
                db_backup_user_email=email,
            )

    @pytest.mark.parametrize("name", ["Radio", "ab", "radio_db", "-radio", "a.b.c"])
    def test_rejects_names_unsafe_in_an_s3_url(self, name):
        with pytest.raises(ValueError, match="db-backup-bucket"):
            build_config(
                tenancy_id=TENANCY,
                vault_id=VAULT,
                db_backup_bucket=name,
                db_backup_user_email="ops@example.com",
            )

    def test_email_without_bucket_is_rejected(self):
        with pytest.raises(ValueError, match="db-backup-user-email"):
            build_config(db_backup_user_email="ops@example.com")

    def test_accepts_a_valid_configuration(self):
        cfg = build_config(
            tenancy_id=TENANCY,
            vault_id=VAULT,
            db_backup_bucket="radio-db-backups",
            db_backup_user_email="ops@example.com",
        )
        assert cfg.db_backup_bucket == "radio-db-backups"


class TestStackWiring:
    """The program creates the backup resources only when asked to."""

    def test_absent_by_default(self, pulumi_stack):
        assert pulumi_stack.db_backup is None

    def test_created_when_configured(self, db_backup_stack):
        created = db_backup_stack.db_backup
        for key in ("bucket", "namespace", "user", "group", "policy"):
            assert created[key] is not None, f"missing {key}"

    def test_no_customer_secret_key_is_created(self):
        # Invariant 2: the key's secret half is a credential, so it is made
        # by hand and stored in Vault, never by this program.
        with open(backups.__file__, encoding="utf-8") as handle:
            source = handle.read()
        assert "CustomerSecretKey(" not in source
