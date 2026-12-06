"""Load and validate the Pulumi configuration for the OKE cluster.

Every validation failure here happens at ``pulumi preview`` time. Nothing in
this module provisions a resource, which keeps the rules cheap to unit test.
"""

import ipaddress
import re

import pulumi

# Always Free allowances that this program deliberately does not exceed.
#
# Oracle halved the Always Free Ampere A1 allowance on 2026-06-15, enforced
# 2026-08-18: 1500 OCPU hours and 9000 GB hours per month, which is an
# always-on 2 OCPU / 12 GB across the whole tenancy.
ALWAYS_FREE_OCPUS = 2
ALWAYS_FREE_MEMORY_GB = 12

# Block volume Always Free allowance, boot and data volumes combined.
ALWAYS_FREE_BLOCK_VOLUME_GB = 200

# Provisioned size of the shared audio cache PVC that argo-apps creates. The
# claim requests 20Gi, but OCI Block Volume has a 50 GB minimum and rounds the
# request up rather than rejecting it, so 50 is what the tenancy is billed for.
# Budgeting the requested size instead understated usage by 30 GB.
AUDIO_CACHE_GB = 50

# Provisioned size of the radio-db CloudNativePG data volume, for the same
# reason: 50 GB is the OCI Block Volume floor, so no smaller claim is possible.
DATABASE_VOLUME_GB = 50

# Every block volume this tenancy keeps permanently provisioned. Kept together
# so the Always Free check and the README cost table cannot drift apart.
DATA_VOLUME_GB = AUDIO_CACHE_GB + DATABASE_VOLUME_GB

# Each node's tunnel address reuses the last octet of its private IP, so the
# tunnel subnet has to be wide enough for those octets to stay inside it.
MAX_WIREGUARD_PREFIXLEN = 28

# Minimum boot volume OCI accepts for a compute instance.
MIN_BOOT_VOLUME_GB = 50

DEFAULT_KUBERNETES_VERSION = None  # None means "ask OCI for the newest"
DEFAULT_NODE_SHAPE = "VM.Standard.A1.Flex"

# An OCID is "ocid1.<resource type>.<realm>[.<region>].<unique part>". The
# region segment is optional and the unique part may itself be empty, as in a
# tenancy OCID. This deliberately checks shape rather than encoding: OCI signs
# and validates the base64 payload itself.
# OCI bucket names: letters, digits, dashes, underscores and periods, 1 to 256
# characters. The S3 compatibility API is stricter in practice: barman-cloud
# addresses the bucket in an s3:// URL, so this stays to the DNS-safe subset.
BUCKET_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")

OCID_PATTERN = re.compile(r"^ocid1\.[a-z0-9]+\.[a-z0-9-]+(\.[a-z0-9-]+)?\..*$")


def _int_or_default(value, default):
    """Parse an integer config value, defaulting only when unset.

    ``value or default`` would silently turn an explicit ``0`` into the
    default, which hides a typo instead of failing validation.
    """
    if value is None or value == "":
        return default
    return int(value)


class Config:
    """Validated view of the stack configuration."""

    def __init__(self, config=None):
        self.config = config or pulumi.Config()

        self.compartment_id = self.config.require("compartment-id")
        self.ssh_public_key_path = self.config.require("ssh-public-key-path")

        # Network
        self.vcn_cidr = self.config.get("vcn-cidr") or "10.10.0.0/16"
        self.endpoint_subnet_cidr = (
            self.config.get("endpoint-subnet-cidr") or "10.10.0.0/24"
        )
        self.nodes_subnet_cidr = self.config.get("nodes-subnet-cidr") or "10.10.1.0/24"
        # OKE rejects a subnet that is both a service load balancer subnet and a
        # node pool subnet, so the load balancers need one of their own.
        self.service_subnet_cidr = (
            self.config.get("service-subnet-cidr") or "10.10.2.0/24"
        )
        self.vcn_dns_label = self.config.get("vcn-dns-label") or "radiooke"

        # Kubernetes
        self.pods_cidr = self.config.get("pods-cidr") or "10.244.0.0/16"
        self.services_cidr = self.config.get("services-cidr") or "10.96.0.0/16"
        self.kubernetes_version = (
            self.config.get("kubernetes-version") or DEFAULT_KUBERNETES_VERSION
        )
        # "x or default" would turn an explicit 0 into the default, so these
        # default only on None.
        self.node_count = _int_or_default(self.config.get("node-count"), 2)
        self.node_ocpus = _int_or_default(self.config.get("node-ocpus"), 2)
        self.node_memory_gbs = _int_or_default(self.config.get("node-memory-gbs"), 12)
        self.boot_volume_size_gbs = _int_or_default(
            self.config.get("boot-volume-size-gbs"), MIN_BOOT_VOLUME_GB
        )
        self.ssh_from_anywhere = (
            str(self.config.get("ssh-from-anywhere") or "false").lower() == "true"
        )
        self.idle_guard = (
            str(self.config.get("idle-guard") or "false").lower() == "true"
        )

        # Argo CD / GitOps
        self.argocd_repo_url = self.config.require("argocd-repo-url")
        self.argocd_repo_target_revision = (
            self.config.get("argocd-repo-target-revision") or "main"
        )
        self.argocd_repo_path = self.config.get("argocd-repo-path") or "app-of-apps"
        self.argocd_repo_username = self.config.get("argocd-repo-username")
        self.argocd_repo_password = self.config.get_secret("argocd-repo-password")
        self.argocd_repo_ssh_private_key = self.config.get_secret(
            "argocd-repo-ssh-private-key"
        )
        self.argocd_github_app_id = self.config.get("argocd-github-app-id")
        self.argocd_github_app_installation_id = self.config.get(
            "argocd-github-app-installation-id"
        )
        self.argocd_github_app_private_key = self.config.get_secret(
            "argocd-github-app-private-key"
        )
        self.argocd_managed_by_pulumi = (
            str(self.config.get("argocd-managed-by-pulumi") or "true").lower() == "true"
        )

        # Vault access for External Secrets Operator. ESO authenticates as an
        # instance principal, so this program needs the tenancy to own the IAM
        # policy and the vault the policy is scoped to. The policy is optional:
        # without it ESO has no access and the ClusterSecretStore stays NotReady,
        # which is a legitimate state before the vault exists.
        self.tenancy_id = self.config.get("tenancy-id")
        self.vault_id = self.config.get("vault-id")

        # radio-db backups. Setting the bucket name creates the bucket and the
        # IAM user whose Customer Secret Key the Barman Cloud plugin signs with;
        # see oke/backups.py. The email is required with the bucket: a tenancy
        # with identity domains rejects a user without one, and the rejection
        # only arrives part-way through an apply, after the bucket exists.
        self.db_backup_bucket = self.config.get("db-backup-bucket")
        self.db_backup_user_email = self.config.get("db-backup-user-email")

        # Wireguard
        self.wireguard_peer_endpoint = self.config.get("wireguard-peer-endpoint")
        self.wireguard_peer_public_key = self.config.get("wireguard-peer-public-key")
        self.wireguard_preshared_key = self.config.get_secret("wireguard-preshared-key")
        self.wireguard_subnet_cidr = (
            self.config.get("wireguard-subnet-cidr") or "10.99.0.0/24"
        )
        self.wireguard_listen_port = _int_or_default(
            self.config.get("wireguard-listen-port"), 51820
        )
        self.wireguard_allowed_cidrs = (
            self.config.get_object("wireguard-allowed-cidrs") or []
        )

        self.validate()

    # ------------------------------------------------------------------ #
    # Derived values
    # ------------------------------------------------------------------ #
    @property
    def node_total_ocpus(self):
        """Total OCPUs across the node pool."""
        return self.node_ocpus * self.node_count

    @property
    def node_total_memory_gbs(self):
        """Total memory across the node pool, in GB."""
        return self.node_memory_gbs * self.node_count

    @property
    def total_block_volume_gb(self):
        """Boot volumes plus every permanently provisioned data volume."""
        return (self.boot_volume_size_gbs * self.node_count) + DATA_VOLUME_GB

    @property
    def wireguard_enabled(self):
        """Whether a Wireguard tunnel to the home router is configured."""
        return self.wireguard_peer_endpoint is not None

    @property
    def wireguard_router_address(self):
        """The router's tunnel address, the first usable address in the subnet."""
        network = ipaddress.ip_network(self.wireguard_subnet_cidr, strict=False)
        return f"{network.network_address + 1}/{network.prefixlen}"

    # ------------------------------------------------------------------ #
    # Validation
    # ------------------------------------------------------------------ #
    def validate(self):
        """Reject invalid configuration before any resource is created."""
        self._validate_cidrs()
        self._validate_nodes()
        self._validate_wireguard()
        self._validate_ocids()
        self._validate_db_backup()

    def _validate_cidrs(self):
        """Validate every CIDR and reject any overlap between them.

        The VCN is a container for the two subnets, so it is excluded from the
        pairwise overlap check; the subnets are checked against each other.
        """
        named = {
            "endpoint-subnet-cidr": self.endpoint_subnet_cidr,
            "nodes-subnet-cidr": self.nodes_subnet_cidr,
            "service-subnet-cidr": self.service_subnet_cidr,
            "pods-cidr": self.pods_cidr,
            "services-cidr": self.services_cidr,
        }
        try:
            vcn = ipaddress.ip_network(self.vcn_cidr, strict=True)
        except ValueError as error:
            raise ValueError(f"Invalid vcn-cidr {self.vcn_cidr!r}: {error}") from error

        networks = {}
        for name, cidr in named.items():
            try:
                networks[name] = ipaddress.ip_network(cidr, strict=True)
            except ValueError as error:
                raise ValueError(f"Invalid {name} {cidr!r}: {error}") from error

        for name in (
            "endpoint-subnet-cidr",
            "nodes-subnet-cidr",
            "service-subnet-cidr",
        ):
            if not networks[name].subnet_of(vcn):
                raise ValueError(
                    f"{name} {networks[name]} is not inside vcn-cidr {vcn}"
                )

        # Pod and service ranges must sit outside the VCN entirely, otherwise
        # node-to-pod traffic and the tunnel would collide with VNIC addresses.
        for name in ("pods-cidr", "services-cidr"):
            if networks[name].overlaps(vcn):
                raise ValueError(
                    f"{name} {networks[name]} overlaps vcn-cidr {vcn}; "
                    "pods and services must be routable on the pod network, not inside the VCN"
                )

        for index, (left_name, left) in enumerate(networks.items()):
            for right_name, right in list(networks.items())[index + 1 :]:
                if left.overlaps(right):
                    raise ValueError(
                        f"{left_name} {left} overlaps {right_name} {right}"
                    )

        if networks["endpoint-subnet-cidr"] == networks["nodes-subnet-cidr"]:
            raise ValueError("endpoint-subnet-cidr and nodes-subnet-cidr must differ")

    def _validate_nodes(self):
        """Warn about Always Free overage and reject impossible boot volumes."""
        if self.node_count < 1:
            raise ValueError("node-count must be at least 1")
        if self.node_ocpus < 1:
            raise ValueError("node-ocpus must be at least 1")
        if self.boot_volume_size_gbs < MIN_BOOT_VOLUME_GB:
            raise ValueError(
                f"boot-volume-size-gbs must be at least {MIN_BOOT_VOLUME_GB}, "
                f"got {self.boot_volume_size_gbs}"
            )

        # The allowance is an inclusive ceiling and the defaults land exactly on
        # it, so this is `>=` rather than `>`. Reaching the ceiling is not
        # rejected: a tenancy sitting at 200 GB is still inside Always Free,
        # and refusing to preview it would make the configuration unusable.
        # What matters is that there is no headroom left, which is a cost
        # decision rather than an impossible configuration. It therefore warns,
        # like the node pool overage below, rather than raising.
        if self.total_block_volume_gb >= ALWAYS_FREE_BLOCK_VOLUME_GB:
            print(
                "\n"
                "  ================================================================\n"
                "   COST WARNING: block volumes leave no Always Free headroom\n"
                "  ================================================================\n"
                f"   boot volumes     : {self.boot_volume_size_gbs * self.node_count} GB "
                f"({self.node_count} x {self.boot_volume_size_gbs} GB)\n"
                f"   audio cache      : {AUDIO_CACHE_GB} GB\n"
                f"   radio database   : {DATABASE_VOLUME_GB} GB\n"
                f"   total            : {self.total_block_volume_gb} GB\n"
                f"   Always Free allows: {ALWAYS_FREE_BLOCK_VOLUME_GB} GB per tenancy\n"
                "\n"
                "   This is still inside Always Free, but nothing else fits. Both data\n"
                "   volumes are already at the 50 GB OCI Block Volume minimum, so they\n"
                "   cannot be made smaller, and expanding either one bills immediately.\n"
                "   This also rules out volumeSnapshot backups for the database, which\n"
                "   draw on the same allowance. To create headroom, drop a node:\n"
                "\n"
                "       pulumi config set node-count 1\n"
                "\n"
            )

        if (
            self.node_total_ocpus > ALWAYS_FREE_OCPUS
            or self.node_total_memory_gbs > ALWAYS_FREE_MEMORY_GB
        ):
            print(
                "\n"
                "  ================================================================\n"
                "   COST WARNING: the node pool exceeds the Always Free allowance\n"
                "  ================================================================\n"
                f"   node-count        : {self.node_count}\n"
                f"   per node          : {self.node_ocpus} OCPU / {self.node_memory_gbs} GB\n"
                f"   total             : {self.node_total_ocpus} OCPU / {self.node_total_memory_gbs} GB\n"
                f"   Always Free allows: {ALWAYS_FREE_OCPUS} OCPU / {ALWAYS_FREE_MEMORY_GB} GB per tenancy\n"
                "\n"
                "   Oracle reduced this allowance on 2026-06-15 and began enforcing it\n"
                "   on 2026-08-18. A tenancy that exceeds it will be billed for the\n"
                "   overage on Pay-As-You-Go, or have its instances terminated on Free\n"
                "   Tier. To stay inside Always Free:\n"
                "\n"
                "       pulumi config set node-ocpus 1\n"
                "       pulumi config set node-memory-gbs 6\n"
                "\n"
            )

    def _validate_wireguard(self):
        """Require the Wireguard peer fields to be set together, or not at all."""
        if not self.wireguard_enabled:
            return

        if self.wireguard_peer_public_key is None:
            raise ValueError(
                "Set wireguard-peer-endpoint and wireguard-peer-public-key "
                "together, or omit them all."
            )
        if self.wireguard_preshared_key is None:
            raise ValueError(
                "Set wireguard-preshared-key when wireguard-peer-endpoint is configured."
            )

        try:
            tunnel = ipaddress.ip_network(self.wireguard_subnet_cidr, strict=False)
        except ValueError as error:
            raise ValueError(f"Invalid wireguard-subnet-cidr: {error}") from error

        # The tunnel must not collide with any cluster network.
        others = {
            "vcn-cidr": self.vcn_cidr,
            "pods-cidr": self.pods_cidr,
            "services-cidr": self.services_cidr,
        }
        for name, cidr in others.items():
            other = ipaddress.ip_network(cidr, strict=False)
            if tunnel.overlaps(other):
                raise ValueError(
                    f"wireguard-subnet-cidr {tunnel} overlaps {name} {other}"
                )

        # The derived address reuses the node's private IP last octet, so the
        # tunnel subnet must be large enough that a node with a high host
        # address still lands inside it. A /28 or larger is the practical floor.
        if tunnel.prefixlen > MAX_WIREGUARD_PREFIXLEN:
            raise ValueError(
                f"wireguard-subnet-cidr {tunnel} is too small; use a /{MAX_WIREGUARD_PREFIXLEN} "
                "or larger so every node's derived address lands inside the tunnel subnet"
            )

        for cidr in self.wireguard_allowed_cidrs:
            try:
                ipaddress.ip_network(cidr, strict=False)
            except ValueError as error:
                raise ValueError(
                    f"Invalid wireguard-allowed-cidrs entry {cidr!r}: {error}"
                ) from error

    def _validate_ocids(self):
        """Reject values that are not shaped like OCIDs.

        A wrong tenancy or vault here produces an opaque OCI policy failure much
        later, so it is worth catching at preview time.
        """
        for name in ("tenancy-id", "vault-id"):
            value = getattr(self, name.replace("-", "_"))
            if value is not None and not OCID_PATTERN.match(value):
                raise ValueError(f"{name} {value!r} does not look like an OCID")

        # The policy is created in the tenancy root and scoped to the vault, so
        # neither half works alone.
        if (self.tenancy_id is None) != (self.vault_id is None):
            missing = "vault-id" if self.vault_id is None else "tenancy-id"
            raise ValueError(f"Set {missing} together with tenancy-id and vault-id")

    def _validate_db_backup(self):
        """Require the tenancy, an email and a usable bucket name for backups.

        The backup user, group and policy are IAM resources and live in the
        tenancy root, so without ``tenancy-id`` the apply would fail part-way.
        The email is required for the same reason: identity domains, which
        every new tenancy has, refuse to create a user without a primary email
        (``primaryEmailNotSpecified``), and nothing at plan time can tell an
        identity-domain tenancy from a legacy one.
        """
        if self.db_backup_bucket is None:
            if self.db_backup_user_email is not None:
                raise ValueError(
                    "db-backup-user-email has no effect without db-backup-bucket"
                )
            return
        if not BUCKET_NAME_PATTERN.match(self.db_backup_bucket):
            raise ValueError(
                f"db-backup-bucket {self.db_backup_bucket!r} must be 3-63 lowercase "
                "letters, digits or dashes, so it is valid in an s3:// URL"
            )
        if self.tenancy_id is None:
            raise ValueError(
                "Set tenancy-id with db-backup-bucket: the backup user, group and "
                "policy are created in the tenancy root"
            )
        email = (self.db_backup_user_email or "").strip()
        if "@" not in email:
            raise ValueError(
                "Set db-backup-user-email with db-backup-bucket: identity domains "
                "refuse to create the backup user without a primary email"
            )
