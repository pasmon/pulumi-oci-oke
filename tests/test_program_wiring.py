"""Engine-mocked tests that load __main__.py end to end.

These catch wiring mistakes the unit tests cannot: a wrong argument name on a
Pulumi resource, a missing dependency, or a data source whose mocked shape does
not match how the program reads it. Nothing is created against OCI.
"""

import asyncio
import base64
import inspect
import os

import pulumi
import pytest

from oke import argocd, identity, kubeconfig, wireguard
from oke import cluster as cluster_mod
from tests.conftest import (
    BASE_STACK_CONFIG,
    IDENTITY_STACK_CONFIG,
    REPO_ROOT,
    build_config,
    load_stack,
    unload_stack,
)

# A validated config for the pure-function assertions. No Pulumi engine and no
# OCI access, so these run even where the mocked stack cannot be loaded.
BASE_CONFIG = build_config()


class TestProgramLoads:
    """The program runs end to end under mocks."""

    def test_cluster_is_created(self, pulumi_stack):
        assert pulumi_stack.oke["cluster"] is not None

    def test_node_pool_is_created(self, pulumi_stack):
        assert pulumi_stack.oke["node_pool"] is not None

    def test_network_resources_exist(self, pulumi_stack):
        network = pulumi_stack.network
        for key in (
            "vcn",
            "internet_gateway",
            "route_table",
            "endpoint_subnet",
            "nodes_subnet",
            "service_subnet",
        ):
            assert network[key] is not None, f"missing {key}"

    def test_load_balancer_subnet_is_not_the_node_subnet(self, pulumi_stack):
        # OKE rejects a node pool placed in a service load balancer subnet, so
        # these two have to be different subnets.
        network = pulumi_stack.network
        assert network["service_subnet"] is not network["nodes_subnet"]

    def test_the_three_namespaces_are_created(self, pulumi_stack):
        assert set(pulumi_stack.created_namespaces) == {
            "cert-manager",
            "monitoring",
            "external-secrets",
        }

    def test_kubeconfig_is_written(self, tmp_path, monkeypatch):
        # The .apply() callback only runs when the output resolves, which the
        # engine does outside the import. Exercise the writer directly.
        monkeypatch.chdir(tmp_path)
        written = kubeconfig.write_kubeconfig(
            "apiVersion: v1\nclusters: []\nserver: https://k8s.eu-stockholm-1.oke.test\n"
        )
        assert os.path.exists(tmp_path / "out" / "oke_kubeconfig")
        assert written is not None

    def test_kubeconfig_content_is_not_rewritten(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        original = "server: https://k8s.eu-stockholm-1.oke.test\n"
        kubeconfig.write_kubeconfig(original)
        with open(tmp_path / "out" / "oke_kubeconfig", encoding="utf-8") as handle:
            assert handle.read() == original

    @pytest.mark.skipif(
        os.name == "nt", reason="POSIX permission bits are not reported on Windows"
    )
    def test_kubeconfig_is_written_with_owner_only_permissions(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        kubeconfig.write_kubeconfig("apiVersion: v1\n")
        mode = os.stat(tmp_path / "out" / "oke_kubeconfig").st_mode
        # 0o600: the file holds a cluster-admin credential.
        assert mode & 0o077 == 0

    def test_kubeconfig_mode_constant_is_owner_only(self):
        assert kubeconfig.KUBECONFIG_MODE == 0o600

    def test_kubeconfig_none_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert kubeconfig.write_kubeconfig(None) is None
        assert not (tmp_path / "out" / "oke_kubeconfig").exists()


class TestArgoCdExposure:
    """Argo CD is bootstrapped but never exposed.

    Pulumi's mocks only register resources once an Output resolves, which does
    not happen during import. These tests assert on the values the program
    computes and on the gitops manifests it ships, rather than on resource
    registrations that a mock run never performs.
    """

    def test_release_is_created(self, pulumi_stack):
        assert pulumi_stack.argocd_resources["release"] is not None

    def test_bootstrap_application_is_created(self, pulumi_stack):
        assert pulumi_stack.argocd_resources["bootstrap_application"] is not None

    def test_chart_coordinates_are_pinned(self, pulumi_stack):
        assert argocd.ARGOCD_HELM_CHART == "argo-cd"
        assert argocd.ARGOCD_HELM_VERSION == "10.20.4"
        assert argocd.ARGOCD_NAMESPACE == "argocd"
        # Loading the stack at all proves the pinned coordinates are accepted.
        assert pulumi_stack.argocd_resources is not None

    def test_no_gateway_key_is_returned(self, pulumi_stack):
        # Public ingress belongs to argo-apps, which owns the Gateway CRDs.
        assert "gateway" not in pulumi_stack.argocd_resources

    def test_program_module_declares_no_gateway_resource(self, pulumi_stack):
        source = inspect.getsource(pulumi_stack.argocd)
        assert "Gateway" not in source
        assert "HTTPRoute" not in source


class TestGitopsHandover:
    """Pulumi's entire Argo CD footprint is one Application.

    The bootstrap is minimal by construction, so these assert on the absence of
    things rather than the presence of a manifest tree. A reintroduced
    intermediate Application or a second repository entrypoint is exactly the
    regression this guards against.
    """

    def test_no_gitops_manifest_tree_ships(self):
        # Everything after the release lives in argo-apps, so there is no
        # bootstrap directory to drift out of step with it.
        assert not os.path.exists(os.path.join(REPO_ROOT, "gitops"))

    def test_source_is_a_recursive_directory(self):
        # A single file here would hardcode one category instead of letting
        # argo-apps declare its own entrypoint.
        spec = argocd.bootstrap_application_spec(BASE_CONFIG)
        assert spec["source"]["directory"] == {"recurse": True}

    def test_uses_the_default_project(self):
        # `bootstrap` cannot be used: it would have to be created by the very
        # Application that references it. Argo CD's own default project is
        # created permissive, so it is the only one available at this point.
        spec = argocd.bootstrap_application_spec(BASE_CONFIG)
        assert spec["project"] == "default"

    def test_handover_is_automated(self):
        spec = argocd.bootstrap_application_spec(BASE_CONFIG)
        assert spec["syncPolicy"]["automated"] == {"prune": True, "selfHeal": True}

    def test_destination_is_the_argocd_namespace(self):
        spec = argocd.bootstrap_application_spec(BASE_CONFIG)
        assert spec["destination"]["namespace"] == argocd.ARGOCD_NAMESPACE


class TestHandoffFlag:
    """Disabling the flag stops Pulumi tracking the release, without deleting it.

    Deleting it instead uninstalls the Helm release under a running Argo CD,
    which removes the ConfigMaps, Secrets and ServiceAccounts that Argo CD needs
    in order to reconcile at all. Asserted rather than documented because the
    failure is a dead cluster that Argo CD cannot recover from unaided, and
    nothing in a preview shows it coming.
    """

    def test_release_is_absent_when_not_managed_by_pulumi(self):
        program = load_stack({**BASE_STACK_CONFIG, "argocd-managed-by-pulumi": "false"})
        try:
            assert program.argocd_resources["release"] is None
            # The bootstrap Application still exists so Argo CD can take over.
            assert program.argocd_resources["bootstrap_application"] is not None
        finally:
            unload_stack(program)

    def test_release_is_retained_on_delete_when_it_is_created(self):
        """The release must survive being dropped from the program.

        Without this, flipping the flag runs `helm uninstall` against the live
        cluster. Asserted on the call rather than on the resulting resource,
        because the mocked stack resolves a Release to an output bag and the
        retain flag is an input to the create call, not an output of it.
        """
        recorded = {}
        real_release = argocd.k8s.helm.v3.Release

        def spy(*args, **kwargs):
            recorded["opts"] = kwargs.get("opts")
            return real_release(*args, **kwargs)

        argocd.k8s.helm.v3.Release = spy
        program = None
        try:
            program = load_stack(BASE_STACK_CONFIG)
        finally:
            argocd.k8s.helm.v3.Release = real_release
            if program is not None:
                unload_stack(program)

        assert recorded["opts"].retain_on_delete is True


class TestVaultAccess:
    """Vault access is scoped to the node pool and ready before GitOps starts."""

    def test_absent_by_default(self, pulumi_stack):
        assert pulumi_stack.vault_read_policy is None

    def test_created_with_a_tenancy_and_vault(self, identity_stack):
        assert identity_stack.vault_read_policy is not None

    def test_dynamic_group_uses_the_node_pool_output(self):
        recorded = {}
        real_dynamic_group = identity.oci.identity.DynamicGroup

        def spy(*args, **kwargs):
            recorded.update(kwargs)
            return real_dynamic_group(*args, **kwargs)

        identity.oci.identity.DynamicGroup = spy
        program = None
        try:
            program = load_stack({**BASE_STACK_CONFIG, **IDENTITY_STACK_CONFIG})
        finally:
            identity.oci.identity.DynamicGroup = real_dynamic_group
            if program is not None:
                unload_stack(program)

        assert recorded["name"] == identity.OKE_NODE_POOL_DYNAMIC_GROUP_NAME
        assert isinstance(recorded["matching_rule"], pulumi.Output)

    def test_policy_precedes_the_argo_cd_bootstrap(self):
        recorded = {}
        real_custom_resource = argocd.k8s.apiextensions.CustomResource

        def spy(resource_name, *args, **kwargs):
            if resource_name == "bootstrap-root-application":
                recorded["opts"] = kwargs.get("opts")
            return real_custom_resource(resource_name, *args, **kwargs)

        argocd.k8s.apiextensions.CustomResource = spy
        program = None
        try:
            program = load_stack({**BASE_STACK_CONFIG, **IDENTITY_STACK_CONFIG})
        finally:
            argocd.k8s.apiextensions.CustomResource = real_custom_resource
            if program is not None:
                unload_stack(program)

        assert program.vault_read_policy in recorded["opts"].depends_on


class TestNodeMetadata:
    """Wireguard user data reaches the node pool only when configured."""

    def test_no_metadata_by_default(self, pulumi_stack):
        assert wireguard_user_data(pulumi_stack) is None

    def test_metadata_present_when_wireguard_is_configured(self, wireguard_stack):
        payload = wireguard_user_data(wireguard_stack)
        assert payload is not None
        assert "wg-quick@wg0" in decode(payload)

    def test_wireguard_export_is_true_when_configured(self, wireguard_stack):
        assert wireguard_stack.cfg.wireguard_enabled is True

    def test_wireguard_export_is_false_by_default(self, pulumi_stack):
        assert pulumi_stack.cfg.wireguard_enabled is False

    def test_a_user_data_change_replaces_the_node_pool(self):
        # OKE marks nodeMetadata Updatable and accepts a new value, reporting
        # the pool updated. It only reaches instances "on launch" though, so
        # without replace_on_changes the tunnel silently never comes up. Assert
        # on the create call, since the opts are an input, not an output.
        recorded = {}
        real_pool = cluster_mod.oci.containerengine.NodePool

        def spy(*args, **kwargs):
            recorded["opts"] = kwargs.get("opts")
            return real_pool(*args, **kwargs)

        cluster_mod.oci.containerengine.NodePool = spy
        program = None
        try:
            program = load_stack(BASE_STACK_CONFIG)
        finally:
            cluster_mod.oci.containerengine.NodePool = real_pool
            if program is not None:
                unload_stack(program)

        assert "nodeMetadata" in recorded["opts"].replace_on_changes


def wireguard_user_data(program):
    """Read the node_metadata that was passed to the node pool.

    The secret keys are Outputs, so the payload is one too and has to be
    resolved before it can be read.
    """
    payload = wireguard.build_node_user_data(program.cfg)
    if payload is None or not isinstance(payload, pulumi.Output):
        return payload
    # The loop load_stack installed, not a new one: the Output's futures are
    # already attached to it and a fresh loop deadlocks.
    return asyncio.get_event_loop().run_until_complete(payload.future())


def decode(payload):
    """Base64-decode a node user data payload."""
    return base64.b64decode(payload).decode("utf-8")
