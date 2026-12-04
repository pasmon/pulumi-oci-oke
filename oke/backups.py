"""The Object Storage bucket and IAM identity that radio-db backs up to.

CloudNativePG's Barman Cloud plugin, deployed by ``argo-apps``, writes base
backups and WAL to this bucket through Object Storage's S3 compatibility API.
That API only accepts a *Customer Secret Key*, which is an access key pair that
belongs to an IAM user. An instance principal cannot sign S3 requests, so this
is the one place the cluster needs a user rather than the node identity.

This module creates the bucket, a dedicated user that can do nothing but hold
Customer Secret Keys, a group, and a policy that lets that group read and write
objects in this one bucket. It does **not** create the key itself: a Customer
Secret Key's secret half is a credential, and invariant 2 says Pulumi creates
none. The operator generates the key in the console and stores it in OCI Vault,
where External Secrets Operator picks it up. README, "Database backups",
records the steps.

Everything here fits Always Free Object Storage: the database is about 100 MB,
so even a fortnight of daily base backups plus WAL sits far below 20 GB.
"""

import pulumi
import pulumi_oci as oci

from oke.identity import statement_scope

DB_BACKUP_USER_NAME = "radio-db-backup"
DB_BACKUP_GROUP_NAME = "radio-db-backup"
DB_BACKUP_POLICY_NAME = "radio-db-backup-policy"


def backup_policy_statements(compartment_id, bucket_name, tenancy_id=None):
    """Build the IAM statements for the backup group.

    Barman checks the bucket exists before writing, which needs ``read
    buckets``; everything else is object reads, writes, lists and deletes
    (retention deletes expired backups), which ``manage objects`` covers. Both
    are scoped to the one bucket by name, so the key cannot touch anything else
    in the tenancy even if it leaks.

    Args:
        compartment_id: the compartment holding the bucket.
        bucket_name: the backup bucket's name.
        tenancy_id: the tenancy root OCID, used to detect the root compartment.

    Returns:
        The statements, ready for ``oci.identity.Policy``.
    """
    scope = statement_scope(compartment_id, tenancy_id)
    condition = f"where target.bucket.name = '{bucket_name}'"
    return [
        f"Allow group {DB_BACKUP_GROUP_NAME} to read buckets in {scope} {condition}",
        f"Allow group {DB_BACKUP_GROUP_NAME} to manage objects in {scope} {condition}",
    ]


def s3_endpoint(namespace, region):
    """The S3 compatibility endpoint for a tenancy namespace and region."""
    return f"https://{namespace}.compat.objectstorage.{region}.oraclecloud.com"


def create_db_backup_storage(cfg):
    """Create the radio-db backup bucket and the identity that writes to it.

    Args:
        cfg: the validated :class:`oke.config.Config`.

    Returns:
        A dict with ``bucket``, ``namespace``, ``user``, ``group`` and
        ``policy``, or ``None`` when ``db-backup-bucket`` is not configured.
    """
    if cfg.db_backup_bucket is None:
        return None

    namespace = oci.objectstorage.get_namespace_output(
        compartment_id=cfg.compartment_id
    ).namespace

    bucket = oci.objectstorage.Bucket(
        "radio-db-backup-bucket",
        compartment_id=cfg.compartment_id,
        namespace=namespace,
        name=cfg.db_backup_bucket,
        # Standard, not Infrequent Access or Archive: WAL is written every few
        # minutes and restores must not wait for rehydration. All three tiers
        # share the same 20 GB Always Free allowance anyway.
        storage_tier="Standard",
        access_type="NoPublicAccess",
        # Barman's retention policy decides what to delete. Versioning would
        # keep every deleted object as a billable previous version.
        versioning="Disabled",
        # The backups are the only copy of the database outside its volume.
        # Deleting the stack should never take them with it.
        opts=pulumi.ResourceOptions(protect=True),
    )

    user = oci.identity.User(
        "radio-db-backup-user",
        compartment_id=cfg.tenancy_id,
        name=DB_BACKUP_USER_NAME,
        description="Holds the S3 Customer Secret Key the radio-db backups use",
        # Identity-domain tenancies may require an email on every user.
        email=cfg.db_backup_user_email,
    )

    # The user exists only to own a Customer Secret Key. Turning off every
    # other credential type means a console password or API signing key can
    # never be added to it, so the only thing it can ever do is what the
    # policy below allows over S3.
    oci.identity.UserCapabilitiesManagement(
        "radio-db-backup-user-capabilities",
        user_id=user.id,
        can_use_api_keys=False,
        can_use_auth_tokens=False,
        can_use_console_password=False,
        can_use_customer_secret_keys=True,
        can_use_smtp_credentials=False,
    )

    group = oci.identity.Group(
        "radio-db-backup-group",
        compartment_id=cfg.tenancy_id,
        name=DB_BACKUP_GROUP_NAME,
        description="May read and write objects in the radio-db backup bucket only",
    )

    oci.identity.UserGroupMembership(
        "radio-db-backup-membership",
        group_id=group.id,
        user_id=user.id,
    )

    policy = oci.identity.Policy(
        "radio-db-backup-policy",
        # Tenancy-scoped like every IAM resource; see identity.py.
        compartment_id=cfg.tenancy_id,
        name=DB_BACKUP_POLICY_NAME,
        description="Object access to the radio-db backup bucket only",
        statements=backup_policy_statements(
            cfg.compartment_id, cfg.db_backup_bucket, cfg.tenancy_id
        ),
        opts=pulumi.ResourceOptions(depends_on=[group]),
    )

    return {
        "bucket": bucket,
        "namespace": namespace,
        "user": user,
        "group": group,
        "policy": policy,
    }
