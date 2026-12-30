# Kubernetes deployment: one shared storage node

These manifests run the authenticated API, durable Arq workers, and Redis.
All API and capture-worker pods run on **exactly one labeled Linux amd64 node**
and mount the same filesystem. This is the Kubernetes equivalent of the
single-host topology in [compose.workers.yaml](../compose.workers.yaml).

This example provides pod restart recovery and shared artifact access. It does
not provide multi-node high availability. SQLite WAL requires readers and writers
on the same host, and the capture-capacity registry uses operating-system file
locks. Do not use NFS or another network filesystem for the application database.
See the [SQLite WAL restrictions](https://www.sqlite.org/wal.html) and
[Kubernetes volume access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes).

## Runtime and storage contract

Both application Deployments load the complete mdwb-config ConfigMap and
mdwb-secrets Secret. Secret entries override ConfigMap entries when a key appears
in both. The selected settings are:

| Setting | Value |
| --- | --- |
| MDWB_JOB_BACKEND | redis |
| REDIS_URL | redis://mdwb-redis:6379/0 |
| MDWB_SERVER_WORKERS | 1 per API pod |
| RUNS_DB_PATH | /app/data/runs.db |
| CACHE_ROOT | /app/data/cache |
| WARNING_LOG_PATH | /app/data/ops/warnings.jsonl |
| QUEUE_MAX_JOBS / MAX_CONCURRENT_BROWSERS | 4 / 4 |
| MDWB_OCR_BACKEND | tesseract, which is in the image and needs no account |

The mdwb-data PVC contains the database, WAL files, durable event/crawl state,
runs.db.worker-capacity lock directory, artifacts, and warning logs. API and worker
pods mount it at /app/data, so artifacts produced by a worker are visible to
every API pod. Both run as UID/GID group 1000 through the pod security context.

The application PVC requests ReadWriteOnce with Filesystem volume mode.
ReadWriteOnce permits multiple pods on the same node; it is not
ReadWriteOncePod. Choose a block-backed or local filesystem StorageClass that
supports SQLite WAL, shared mmap files, and POSIX advisory locks. The sample
omits storageClassName; use the cluster default only after checking those
properties, or set a suitable class explicitly in the PVC.

Redis has a separate mdwb-redis-data PVC, append-only persistence, and a Recreate
update strategy. Its AOF uses every-second fsync; this is not a zero-loss backup
guarantee. SQLite admission/crawl records and Redis persistence are both part of
recovery. Back up both volumes consistently for your operational requirements.

The blocklist comes from the image's /app/config/blocklist.json. No separately
created mdwb-blocklist ConfigMap is required. If you deliberately override it,
mount a real ConfigMap containing blocklist.json into both application pods.

## Fresh installation

1. Build and push the repository Dockerfile to a registry reachable by the
   cluster. Set the same immutable image reference in deployment.yaml and
   deployment-worker.yaml. The current image installs the pinned Chrome for
   Testing build for Linux amd64 and fmd for HTML and PDF exports. Optional focr
   and native remote-transport binaries must be included in a derived image or
   provided explicitly; they are not installed by these manifests.

2. Select one Linux amd64 node with enough allocatable resources for the pod
   requests, configured capture concurrency, and rolling-update headroom.
   Label **exactly one node**:

   ~~~bash
   kubectl label node YOUR_STORAGE_NODE mdwb-storage=true
   kubectl get nodes -l mdwb-storage=true -o name
   ~~~

   The second command must list exactly one node before applying the workloads.
   A label matching several nodes does not enforce the required topology.
   Check node labels again before enabling HPA or changing scheduling.
   [nodeSelector](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/#nodeselector)
   constrains both application Deployments to this node.

3. Select compatible StorageClasses in deployment.yaml and redis.yaml.
   Review their capacity requests and the application's pod resource budgets.
   Local PVs must have node affinity matching the selected application node;
   your CSI driver must support multiple mounts of the application PVC on that
   same node.

4. Create the namespace and configuration. Copy the secret template only when
   no populated secret file already exists, then edit it locally:

   ~~~bash
   kubectl apply -f k8s/namespace.yaml
   test -e k8s/secret.yaml || cp k8s/secret.yaml.template k8s/secret.yaml
   # Set WEBHOOK_SECRET in k8s/secret.yaml to the output of: openssl rand -hex 32
   kubectl apply -f k8s/secret.yaml
   kubectl apply -f k8s/configmap.yaml
   ~~~

   Do not commit the populated secret file. For an external Redis service, add
   REDIS_URL to the Secret, including URL-encoded credentials and rediss:// when
   appropriate. REDIS_HOST, REDIS_PORT, and REDIS_PASSWORD are not read by the
   current queue configuration.

5. Start Redis, then the applications:

   ~~~bash
   kubectl apply -f k8s/redis.yaml
   kubectl rollout status deployment/mdwb-redis -n mdwb
   kubectl apply -f k8s/deployment.yaml
   kubectl apply -f k8s/deployment-worker.yaml
   kubectl apply -f k8s/service.yaml
   kubectl rollout status deployment/mdwb-worker -n mdwb
   kubectl rollout status deployment/mdwb-web -n mdwb
   ~~~

   Web liveness uses /health/live and readiness uses /health/ready.
   Worker probes execute python -m scripts.run_worker --check, which checks Arq
   heartbeats for every configured priority. Check both deployments: a live API
   endpoint alone does not prove that workers or OCR providers are usable.

6. Create an API key in the shared database and open a local connection:

   ~~~bash
   kubectl exec -n mdwb deployment/mdwb-web -- \
     python -m scripts.manage_api_keys create production --owner operator
   kubectl port-forward -n mdwb service/mdwb-web 8000:80
   ~~~

   Keep the generated key securely and supply it through the client's MDWB_API_KEY
   environment variable. Use mdwb agent capture with --api-base
   http://127.0.0.1:8000 for a capture, then retrieve its status and artifact
   through the API. Verify the returned artifact from another API pod when using
   more than one replica. Hosted OCR requires valid configured credentials;
   these repository checks do not replace a real cluster/provider capture.

## Scaling and updates

The defaults are one API pod and one worker pod. Optional hpa.yaml allows up to
two API pods and three worker pods, still on the same selected node. It requires
the cluster metrics API. Additional worker pods do not multiply the shared
capture limit; the database-adjacent capacity locks enforce the configured
limit across participating workers.

~~~bash
kubectl apply -f k8s/hpa.yaml
kubectl get hpa -n mdwb
~~~

Pod count is not a throughput guarantee. Size the selected node and storage
before raising replicas or changing capture limits. When changing the shared
capacity value, stop all existing capture workers before starting workers with
a different value; live workers reject conflicting capacity registrations.
Preserve queue/database state during that coordinated update.

Application pods receive a 90-second termination grace period for cancellation
and draining. Redis updates recreate its single process against the same PVC.
Moving the application to another node requires a coordinated stop, compatible
volume attachment, label reassignment, and restart of all API/worker pods.
Running old and new storage nodes concurrently is unsupported.

## Existing installations

These are fresh-install defaults. Do not blindly apply the PVC declaration over
an existing claim with different accessModes or storageClassName; those fields
cannot simply be changed in place. Keep existing claims, snapshots, and data
until an operator has verified compatible storage or completed an explicit copy
to a newly provisioned compatible volume. The manifests perform no migration,
pruning, or automatic deletion.

The application claim keeps the existing mdwb-data name and root runs.db path.
Older manifests put artifacts in per-pod emptyDir volumes and logs on mdwb-ops.
Before replacing those pods, preserve their artifact directories and copy them
into the chosen shared cache location. Existing database rows record artifact
paths; changing CACHE_ROOT does not rewrite those rows. Migrate their path
references deliberately, or mount the preserved shared cache at the original
absolute path and configure both workloads consistently. Keep old log volumes
until any desired log migration is complete.

Older Redis manifests used emptyDir and no AOF. Preserve or drain that instance's
pending work before replacing it with the persistent deployment. Creating the
new PVC does not recover data from a deleted ephemeral volume.

## Troubleshooting and verification limits

Check node placement, claim binding, queue connectivity, and worker health:

~~~bash
kubectl get pods -n mdwb -o wide
kubectl get pvc -n mdwb
kubectl logs -n mdwb deployment/mdwb-worker
kubectl exec -n mdwb deployment/mdwb-worker -- python -m scripts.run_worker --check
kubectl exec -n mdwb deployment/mdwb-web -- \
  python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health/ready').status)"
~~~

A Pending pod can mean a missing single-node label, incompatible PV node affinity,
insufficient node resources, or an unavailable volume. A queue connection to
localhost usually means the complete ConfigMap was not loaded or REDIS_URL was
overridden incorrectly. Missing artifacts usually indicate mismatched shared
mounts or unmigrated historical paths.

Repository tests parse these manifests, resolve their environment into the actual
queue configuration, and exercise shared filesystem/database/lock behavior using
the same path layout. They do not deploy Kubernetes, validate a particular CSI
driver, exercise a hosted OCR service, or establish multi-node availability.
