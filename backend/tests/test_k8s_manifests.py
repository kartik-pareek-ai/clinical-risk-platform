"""Kubernetes manifest validation — every deploy/k8s YAML must parse
and carry the hardening baseline (non-root, read-only rootfs, probes,
resource limits)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

K8S_DIR = Path(__file__).resolve().parents[2] / "deploy" / "k8s"


def _docs() -> list[dict]:
    docs = []
    for f in sorted(K8S_DIR.glob("*.yaml")):
        if f.name in {"secret.example.yaml", "kustomization.yaml"}:
            continue  # template / kustomize config, not applied directly
        for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
            if doc:
                docs.append(doc)
    return docs


@pytest.fixture(scope="module")
def manifests():
    return _docs()


def _kind(docs, kind):
    return [d for d in docs if d.get("kind") == kind]


def test_manifests_parse_and_have_expected_kinds(manifests):
    kinds = {d["kind"] for d in manifests}
    assert {"Namespace", "ConfigMap", "Deployment", "Service",
            "PersistentVolumeClaim", "NetworkPolicy"} <= kinds


def test_all_namespaced_objects_target_namespace(manifests):
    for d in manifests:
        if d["kind"] in {"Namespace", "NetworkPolicy"}:
            continue
        assert d["metadata"].get("namespace") == "clinical-risk", (
            f"{d['kind']}/{d['metadata']['name']} missing namespace"
        )


def test_deployments_run_as_non_root(manifests):
    for dep in _kind(manifests, "Deployment"):
        psc = dep["spec"]["template"]["spec"].get("securityContext", {})
        assert psc.get("runAsNonRoot") is True, dep["metadata"]["name"]
        for c in dep["spec"]["template"]["spec"]["containers"]:
            csc = c.get("securityContext", {})
            assert csc.get("allowPrivilegeEscalation") is False
            assert csc.get("readOnlyRootFilesystem") is True
            assert "ALL" in csc.get("capabilities", {}).get("drop", [])


def test_http_services_have_probes_and_resources(manifests):
    for dep in _kind(manifests, "Deployment"):
        for c in dep["spec"]["template"]["spec"]["containers"]:
            res = c.get("resources", {})
            assert res.get("requests") and res.get("limits"), (
                f"{dep['metadata']['name']}/{c['name']} missing resources"
            )
            ports = c.get("ports") or []
            if ports:  # HTTP services must probe
                assert c.get("readinessProbe"), (
                    f"{dep['metadata']['name']}/{c['name']} missing readinessProbe"
                )
                assert c.get("livenessProbe"), (
                    f"{dep['metadata']['name']}/{c['name']} missing livenessProbe"
                )


def test_api_probe_paths_exist(manifests):
    api = next(d for d in _kind(manifests, "Deployment")
               if d["metadata"]["name"] == "api")
    container = api["spec"]["template"]["spec"]["containers"][0]
    assert container["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    assert container["livenessProbe"]["httpGet"]["path"] == "/health"


def test_secret_example_is_not_applied(manifests):
    # No Secret resource may ship in the applied manifests — credentials
    # are provisioned out-of-band.
    assert not _kind(manifests, "Secret")


def test_kustomization_resources_exist():
    kust = yaml.safe_load(
        (K8S_DIR / "kustomization.yaml").read_text(encoding="utf-8")
    )
    for res in kust["resources"]:
        path = K8S_DIR / res
        # Resources may be files or kustomize bases (directories with
        # their own kustomization.yaml, e.g. ../../backend/db/init).
        assert path.exists(), res
        if path.is_dir():
            assert (path / "kustomization.yaml").exists(), res


def test_no_secret_in_applied_manifests():
    """Credentials are provisioned out-of-band — verify against the
    kustomization resource list itself so a file skipped by the test
    loader cannot smuggle a Secret into the applied set."""
    kust = yaml.safe_load(
        (K8S_DIR / "kustomization.yaml").read_text(encoding="utf-8")
    )
    assert "secret.example.yaml" not in kust["resources"]
    # And no applied file may itself define a Secret.
    for res in kust["resources"]:
        path = K8S_DIR / res
        files = [path] if path.is_file() else sorted(path.glob("*.yaml"))
        for f in files:
            for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if doc:
                    assert doc.get("kind") != "Secret", f"{f}: Secret applied"
