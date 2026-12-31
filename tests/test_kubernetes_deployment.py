"""Check Kubernetes manifests against the actual queue, storage and lock contracts."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from app.queue import JobQueue, QueueConfig, get_redis_settings
from app.settings import get_settings
from app.store import StorageConfig, Store
from app.worker_capacity import SharedResourceCapacity

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "namespace.yaml",
    "configmap.yaml",
    "secret.yaml.template",
    "deployment.yaml",
    "deployment-worker.yaml",
    "redis.yaml",
    "service.yaml",
    "hpa.yaml",
)


@pytest.fixture
def resources() -> dict[tuple[str, str], dict]:
    result = {}
    for filename in FILES:
        for document in yaml.safe_load_all((ROOT / "k8s" / filename).read_text()):
            if document is not None:
                key = (document["kind"], document["metadata"]["name"])
                assert key not in result, f"Duplicate resource identity: {key}"
                result[key] = document
    return result


def _pod(resources, deployment: str) -> dict:
    return resources[("Deployment", deployment)]["spec"]["template"]["spec"]


def _environment(resources, deployment: str) -> dict[str, str]:
    container = _pod(resources, deployment)["containers"][0]
    values: dict[str, str] = {}
    for source in container.get("envFrom", []):
        if "configMapRef" in source:
            config = resources[("ConfigMap", source["configMapRef"]["name"])]
            values.update(config["data"])
        else:
            secret = resources[("Secret", source["secretRef"]["name"])]
            values.update(secret["stringData"])
    for entry in container.get("env", []):
        values[entry["name"]] = entry["value"]
    assert all(isinstance(value, str) for value in values.values())
    return values


def _backing_path(resources, deployment: str, path: str) -> tuple[str, Path]:
    pod = _pod(resources, deployment)
    volumes = {item["name"]: item for item in pod["volumes"]}
    mounts = pod["containers"][0]["volumeMounts"]
    selected = [mount for mount in mounts if Path(path).is_relative_to(Path(mount["mountPath"]))]
    assert selected, f"{deployment}: {path} is not persisted"
    mount = max(selected, key=lambda item: len(item["mountPath"]))
    assert not mount.get("readOnly") and not mount.get("subPath")
    volume = volumes[mount["name"]]
    assert "persistentVolumeClaim" in volume and "emptyDir" not in volume
    return volume["persistentVolumeClaim"]["claimName"], Path(path).relative_to(mount["mountPath"])


def test_manifests_select_the_actual_redis_queue_backend(resources, monkeypatch, tmp_path):
    configurations = []
    for deployment in ("mdwb-web", "mdwb-worker"):
        values = _environment(resources, deployment)
        with monkeypatch.context() as scoped:
            for name, value in values.items():
                scoped.setenv(name, value)
            # Past the cache, which holds the settings of the test environment.
            settings = get_settings.__wrapped__(str(tmp_path / "absent.env"))
            assert settings.ocr.backend == "tesseract", "The image needs no OCR account"
            assert not values["WEBHOOK_SECRET"], "deploy.sh must refuse an unfilled template"
            queue = JobQueue.for_api(settings)
            assert queue is not None, "The API must dispatch work to Arq, not local tasks"
            config = QueueConfig.from_env(settings)
            redis = get_redis_settings(config)
            endpoint = urlsplit(values["REDIS_URL"])
            assert redis.host == endpoint.hostname == "mdwb-redis"
            assert redis.port == endpoint.port == 6379
            assert redis.database == 0
            assert config.max_jobs == config.max_browsers == 4
            assert values["REQUIRE_API_KEY"] == "true"
            assert values["MDWB_SERVER_WORKERS"] == "1"
            assert not {"REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD"} & values.keys()
            configurations.append(config)
    assert configurations[0] == configurations[1]
    service = resources[("Service", "mdwb-redis")]
    assert service["spec"]["ports"][0]["port"] == configurations[0].redis_port


def test_api_and_workers_share_one_node_and_every_durable_path(resources):
    web, worker = (_pod(resources, name) for name in ("mdwb-web", "mdwb-worker"))
    assert (
        web["nodeSelector"]
        == worker["nodeSelector"]
        == {
            "mdwb-storage": "true",
            "kubernetes.io/os": "linux",
            "kubernetes.io/arch": "amd64",
        }
    )
    for pod in (web, worker):
        assert pod["securityContext"]["runAsNonRoot"] is True
        assert pod["securityContext"]["runAsUser"] == 1000
        assert pod["securityContext"]["fsGroup"] == 1000
        assert pod["terminationGracePeriodSeconds"] >= 60
    values = _environment(resources, "mdwb-web")
    assert values == _environment(resources, "mdwb-worker")
    expected = {
        "RUNS_DB_PATH": Path("runs.db"),
        "CACHE_ROOT": Path("cache"),
        "WARNING_LOG_PATH": Path("ops/warnings.jsonl"),
    }
    for name, relative in expected.items():
        for deployment in ("mdwb-web", "mdwb-worker"):
            assert _backing_path(resources, deployment, values[name]) == ("mdwb-data", relative)
    claim = resources[("PersistentVolumeClaim", "mdwb-data")]["spec"]
    assert claim["accessModes"] == ["ReadWriteOnce"]
    assert claim["volumeMode"] == "Filesystem"
    # No undeclared ConfigMap may hide the image's bundled blocklist.
    for pod in (web, worker):
        for volume in pod["volumes"]:
            if "configMap" in volume:
                assert ("ConfigMap", volume["configMap"]["name"]) in resources
    assert values["BLOCKLIST_PATH"] == "/app/config/blocklist.json"
    assert "COPY config ./config" in (ROOT / "Dockerfile").read_text()


def test_manifest_layout_makes_worker_artifacts_and_capacity_visible_to_api(resources, tmp_path):
    values = _environment(resources, "mdwb-web")
    volume = tmp_path / "mdwb-data"

    def mapped(name: str) -> Path:
        claim, relative = _backing_path(resources, "mdwb-web", values[name])
        assert claim == "mdwb-data"
        return volume / relative

    storage = StorageConfig(cache_root=mapped("CACHE_ROOT"), db_path=mapped("RUNS_DB_PATH"))
    worker, api = Store(storage), Store(storage)
    first = SharedResourceCapacity(storage.db_path, 4)
    second = SharedResourceCapacity(storage.db_path, 4)
    leases = []
    try:
        worker.allocate_run(
            job_id="from-worker",
            url="https://example.com/docs",
            started_at=datetime.now(timezone.utc),
        )
        worker.write_markdown(job_id="from-worker", content="# Shared\nCaptured by a worker.\n")
        assert api.read_markdown("from-worker") == "# Shared\nCaptured by a worker.\n"
        assert api.fetch_run("from-worker") is not None
        assert first.directory == second.directory == volume / "runs.db.worker-capacity"
        for capacity in (first, second, first, second):
            lease = capacity.try_acquire()
            assert lease is not None
            leases.append(lease)
        assert first.try_acquire() is None
        assert second.try_acquire() is None
        leases.pop().close()
        available = second.try_acquire()
        assert available is not None
        leases.append(available)
    finally:
        for lease in leases:
            lease.close()
        first.close()
        second.close()
        worker.engine.dispose()
        api.engine.dispose()


def test_health_probes_match_public_routes_and_worker_entrypoint(resources):
    tree = ast.parse((ROOT / "app/main.py").read_text())
    public_routes = {
        decorator.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "get"
        and decorator.args
        and isinstance(decorator.args[0], ast.Constant)
    }
    web = _pod(resources, "mdwb-web")["containers"][0]
    assert web["livenessProbe"]["httpGet"]["path"] == "/health/live"
    assert web["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    for name in ("startupProbe", "livenessProbe", "readinessProbe"):
        assert web[name]["httpGet"]["path"] in public_routes
    worker = _pod(resources, "mdwb-worker")["containers"][0]
    assert worker["command"] == ["python", "-m", "scripts.run_worker"]
    for name in ("startupProbe", "livenessProbe", "readinessProbe"):
        assert worker[name]["exec"]["command"] == [*worker["command"], "--check"]


def test_redis_persists_queue_and_hpa_stays_within_single_node_example(resources):
    redis = resources[("Deployment", "mdwb-redis")]
    assert redis["spec"]["strategy"]["type"] == "Recreate"
    assert redis["spec"]["replicas"] == 1
    command = _pod(resources, "mdwb-redis")["containers"][0]["command"]
    assert command[command.index("--appendonly") + 1] == "yes"
    assert command[command.index("--appendfsync") + 1] == "everysec"
    directory = command[command.index("--dir") + 1]
    claim, relative = _backing_path(resources, "mdwb-redis", directory)
    assert claim == "mdwb-redis-data" and relative == Path(".")
    pvc = resources[("PersistentVolumeClaim", claim)]["spec"]
    assert pvc["accessModes"] == ["ReadWriteOnce"] and pvc["volumeMode"] == "Filesystem"
    for name, maximum in (("mdwb-web-hpa", 2), ("mdwb-worker-hpa", 3)):
        hpa = resources[("HorizontalPodAutoscaler", name)]["spec"]
        assert hpa["minReplicas"] == 1 and hpa["maxReplicas"] == maximum
        target = hpa["scaleTargetRef"]["name"]
        assert _pod(resources, target)["nodeSelector"]["mdwb-storage"] == "true"
