"""Exercise deployment command boundaries without accessing a cluster or Docker."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CORE_MANIFESTS = (
    "configmap.yaml",
    "redis.yaml",
    "deployment.yaml",
    "deployment-worker.yaml",
    "service.yaml",
)
COMMAND_STUB = r"""
import json
import os
import sys
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ["MDWB_LAUNCHER_TEST_LOG"]).open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
if name == "kubectl":
    if args[:2] == ["get", "nodes"]:
        print(os.environ.get("MDWB_LAUNCHER_TEST_NODES", "storage\tlinux\tamd64"))
    elif args[:2] == ["get", "secret"]:
        print(os.environ.get("MDWB_LAUNCHER_TEST_MISSING", ""))
    elif args[:2] == ["get", "pvc"]:
        print(os.environ.get("MDWB_LAUNCHER_TEST_PVC", ""))
    elif args[:1] == ["kustomize"]:
        # Rendering itself is kubectl's responsibility; retain its inputs for
        # assertions, and let the launcher route this stand-in output unchanged.
        print("apiVersion: v1\nkind: List\nitems: []")
    elif args[:3] == ["rollout", "status", "deployment/mdwb-worker"]:
        if os.environ.get("MDWB_LAUNCHER_TEST_ROLLOUT_FAIL"):
            sys.exit(1)
"""


@pytest.fixture
def launcher(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copy2(ROOT / "deploy.sh", checkout / "deploy.sh")
    manifests = checkout / "k8s"
    manifests.mkdir()
    for filename in CORE_MANIFESTS:
        shutil.copy2(ROOT / "k8s" / filename, manifests / filename)
    # Both operator files must survive every invocation untouched.
    (manifests / "secret.yaml").write_text("operator-owned secret fixture\n")
    (checkout / ".env").write_text("operator-owned environment fixture\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("kubectl", "docker"):
        path = binaries / name
        path.write_text(f"#!{sys.executable}\n{COMMAND_STUB}")
        path.chmod(0o755)
    temporary = tmp_path / "rendered"
    temporary.mkdir()
    log = tmp_path / "commands.jsonl"
    env = os.environ | {
        "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(temporary),
        "MDWB_LAUNCHER_TEST_LOG": str(log),
    }

    def invoke(*args: str, overrides: dict[str, str] | None = None):
        result = subprocess.run(
            ["bash", str(checkout / "deploy.sh"), *args],
            cwd=tmp_path,
            env=env | (overrides or {}),
            capture_output=True,
            text=True,
            timeout=20,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        assert (manifests / "secret.yaml").read_text() == "operator-owned secret fixture\n"
        assert (checkout / ".env").read_text() == "operator-owned environment fixture\n"
        assert not (manifests / "production").exists()
        for filename in CORE_MANIFESTS:
            assert (manifests / filename).read_bytes() == (ROOT / "k8s" / filename).read_bytes()
        return result, calls, temporary

    return invoke


@pytest.mark.parametrize("action", ["deploy", "update"])
def test_launcher_uses_durable_core_and_same_selected_image_for_api_and_worker(launcher, action):
    result, calls, _ = launcher(
        "--registry",
        "registry.example:5000/team",
        "--tag",
        "v1.2.3",
        "--namespace",
        "capture-prod",
        action,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    render_call = next(call for call in calls if call[:2] == ["kubectl", "kustomize"])
    directory = Path(render_call[2])
    overlay = yaml.safe_load((directory / "kustomization.yaml").read_text())
    assert overlay["namespace"] == "capture-prod"
    assert set(overlay["resources"]) == set(CORE_MANIFESTS)
    assert all(
        (directory / name).read_bytes() == (ROOT / "k8s" / name).read_bytes()
        for name in CORE_MANIFESTS
    )
    image = "registry.example:5000/team/markdown-web-browser:v1.2.3"
    selected = {}
    for entry in overlay["patches"]:
        patch = yaml.safe_load(entry["patch"])
        container = patch["spec"]["template"]["spec"]["containers"][0]
        selected[entry["target"]["name"]] = (container["name"], container["image"])
    assert selected == {"mdwb-web": ("web", image), "mdwb-worker": ("worker", image)}
    assert ["docker", "build", "--platform", "linux/amd64", "-t", image, "."] in calls
    assert ["docker", "push", image] in calls
    assert [
        "kubectl",
        "apply",
        "-f",
        str(directory / "rendered.yaml"),
        "-n",
        "capture-prod",
    ] in calls
    rollouts = [call[3] for call in calls if call[:3] == ["kubectl", "rollout", "status"]]
    assert rollouts == ["deployment/mdwb-redis", "deployment/mdwb-worker", "deployment/mdwb-web"]
    assert calls.index(render_call) < next(i for i, call in enumerate(calls) if call[0] == "docker")


@pytest.mark.parametrize("node_rows", ["", "a\tlinux\tamd64\nb\tlinux\tamd64", "a\tlinux\tarm64"])
def test_launcher_rejects_missing_ambiguous_or_incompatible_storage_node_before_mutation(
    launcher,
    node_rows,
):
    result, calls, _ = launcher("deploy", overrides={"MDWB_LAUNCHER_TEST_NODES": node_rows})
    assert result.returncode != 0
    assert "storage node" in (result.stdout + result.stderr).lower()
    assert calls and all(call[:2] == ["kubectl", "get"] for call in calls)


@pytest.mark.parametrize(
    "override",
    [
        {"MDWB_LAUNCHER_TEST_MISSING": "WEBHOOK_SECRET "},
        {"MDWB_LAUNCHER_TEST_PVC": "ReadWriteMany"},
    ],
)
def test_launcher_rejects_missing_secret_or_incompatible_existing_claim_before_mutation(
    launcher,
    override,
):
    result, calls, _ = launcher("deploy", overrides=override)
    assert result.returncode != 0
    assert calls and all(call[:2] == ["kubectl", "get"] for call in calls)


@pytest.mark.parametrize("action", ["deploy", "update", "rollback", "stop", "clean"])
def test_every_kubernetes_dry_run_is_local_and_non_mutating(launcher, action):
    result, calls, _ = launcher("--dry-run", action)
    assert result.returncode == 0, result.stdout + result.stderr
    assert all(call[:2] == ["kubectl", "kustomize"] for call in calls)
    assert "DRY RUN:" in result.stdout


def test_compose_update_dry_run_does_not_build_push_or_restart(launcher):
    result, calls, _ = launcher("--compose", "--dry-run", "update")
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == []
    assert "docker compose" in result.stdout


def test_failed_worker_rollout_does_not_report_success(launcher):
    result, calls, _ = launcher("deploy", overrides={"MDWB_LAUNCHER_TEST_ROLLOUT_FAIL": "1"})
    assert result.returncode != 0
    assert not any(
        call[:4] == ["kubectl", "rollout", "status", "deployment/mdwb-web"] for call in calls
    )
    assert "Deployment Complete!" not in result.stdout
