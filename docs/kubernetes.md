# Running on Kubernetes

An example Deployment with the Multica daemon and the web shell in one pod. Adjust names, storage
classes and secrets; the GitOps version for the `nixos-ai` cluster lives in that repo.

## Requirements per Docker mode

| | rootless (preferred) | rootful (fallback) |
|---|---|---|
| `hostUsers` | `false` (user namespace, needs Kubernetes ≥ 1.33 + containerd ≥ 2.0) | `true` (privileged pods cannot use user namespaces) |
| `runAsUser` | `0` (root inside the user namespace: the entrypoint fits `/etc/subuid`, then drops to 1000) | `0` (starts dockerd, drops to 1000) |
| `privileged` | no | **yes**: Docker access then equals root on the node |
| `allowPrivilegeEscalation` | `true` (setuid `newuidmap`) | `true` |
| `capabilities.add` | `[SYS_ADMIN]`: in the bounding set for `newuidmap` (the agent has no effective caps; with `hostUsers: false` it only applies inside the pod's user namespace) | (implied) |
| `seccompProfile` / `appArmorProfile` | `Unconfined` | (implied) |
| `procMount` | `Unmasked` (requires `hostUsers: false`) | (implied) |
| `/dev/net/tun` | required (rootlesskit network), from a device plugin (e.g. [generic-device-plugin](https://github.com/squat/generic-device-plugin): `resources.limits: {squat.ai/tun: 1}`). A `hostPath` volume does **not** work with `hostUsers: false`: containerd idmap-mounts volumes and devtmpfs refuses (`failed to set MOUNT_ATTR_IDMAP on /dev/net/tun`) | (implied) |
| env | `DIND_MODE=rootless` (or `auto`) | `DIND_MODE=rootful` |

Inside a user-namespaced pod only 65536 ids exist, so the agent gets subordinate ids `1001:64535`:
nested images with files owned by uid ≥ 64535 (e.g. `nobody`, 65534) can fail to unpack. idmapped
volume mounts are needed for PVCs (OpenZFS ≥ 2.2, ext4/xfs: yes).

generic-device-plugin args for `/dev/net/tun` (shared, every `open()` gets its own interface):

```yaml
args:
  - --device
  - |
    name: tun
    groups:
      - count: 100
        paths:
          - path: /dev/net/tun
```

GPU: start the container as root (`runAsUser: 0`, as for rootless Docker): the NVIDIA hook mounts a file
over `/proc/driver/nvidia/params`, which blocks `/proc` for every nested container until the entrypoint
removes it. GPU: `runtimeClassName: nvidia` (and `NVIDIA_VISIBLE_DEVICES` / a GPU resource, depending on how
the cluster exposes GPUs) with the `cuda` image. Several pods can share one GPU this way (no VRAM limit). `doctor --gpu` verifies nested GPU containers.

## Volumes

| Mount | Volume | Notes |
|---|---|---|
| `/home/agent` | PVC, ~5 Gi | logins (Claude Code, Codex, Pi, Oh My Pi), CLI config: back it up |
| `/data` | PVC, large | workspaces, Docker data, caches; must be a real volume (no nested overlay) |
| `/run/agent` | `emptyDir` | Docker socket shared by `app` and `shell` |
| `/dev/shm` | `emptyDir` `medium: Memory`, `sizeLimit: 2Gi` | Chrome |
| `/tmp` | `emptyDir` | scratch |

With `AGENT_SANDBOX=on` the per-agent homes live in `/data/agent-homes` (session state and caches, no
backup needed; the logins stay in `/home/agent`). The sandbox needs no other pod settings than rootless
Docker (user namespaces, unmasked `/proc`, seccomp/AppArmor `Unconfined`). Set
`AGENT_SANDBOX_PASS_ENV` to the secrets tasks need, e.g. `CLAUDE_CODE_OAUTH_TOKEN,LLM_API_KEY`; see
the README.

## Example (rootless)

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: multica-runner
spec:
  replicas: 1
  strategy:
    type: Recreate            # RWO volumes, one daemon id
  selector:
    matchLabels: {app: multica-runner}
  template:
    metadata:
      labels: {app: multica-runner}
    spec:
      hostUsers: false
      # the webui sees the daemon's tasks (processes, task locks); without it only mtimes are left
      shareProcessNamespace: true
      automountServiceAccountToken: false
      enableServiceLinks: false
      terminationGracePeriodSeconds: 60
      securityContext:
        fsGroup: 1000
        fsGroupChangePolicy: OnRootMismatch
      containers:
        - name: app
          image: ghcr.io/niki-on-github/multica-agent-runtime:v0.8.0-cpu-<sha7>@sha256:<digest>
          args: ["daemon"]
          env:
            - {name: DIND_MODE, value: rootless}
            - {name: MULTICA_SERVER_URL, value: "http://multica-backend.multica.svc.cluster.local:8080"}
            - {name: MULTICA_APP_URL, value: "https://multica.example.com"}
            - {name: MULTICA_DAEMON_ID, value: multica-runner}
            - {name: MULTICA_DAEMON_DEVICE_NAME, value: multica-runner}
            - {name: MULTICA_AGENT_RUNTIME_NAME, value: "Cluster Runner"}
            - {name: MULTICA_DAEMON_MAX_CONCURRENT_TASKS, value: "4"}
            # caches (optional)
            - name: NIX_CONFIG
              value: |
                extra-substituters = https://ncps.example.lan?priority=1&trusted=1
                extra-trusted-public-keys = ncps.example.lan:...
            - {name: PIP_INDEX_URL, value: "https://proxpi.example.lan/index/"}
            - {name: UV_DEFAULT_INDEX, value: "https://proxpi.example.lan/index/"}
            - {name: HF_ENDPOINT, value: "https://olah.example.lan"}
            - {name: HF_HUB_DISABLE_XET, value: "1"}
            - {name: DOCKER_REGISTRY_MIRRORS, value: ""}
            - {name: SSL_CERT_FILE, value: /etc/ssl/trust-bundle/ca-bundle.pem}
          envFrom:
            # MULTICA_TOKEN, GH_TOKEN, GITEA_URL, GITEA_TOKEN, CLAUDE_CODE_OAUTH_TOKEN (optional),
            # OPENAI_API_KEY, LLM_API_KEY, GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL
            - secretRef: {name: multica-runner}
          securityContext:
            runAsUser: 0
            runAsGroup: 0
            allowPrivilegeEscalation: true
            capabilities:
              add: [SYS_ADMIN]
            procMount: Unmasked
            seccompProfile: {type: Unconfined}
            appArmorProfile: {type: Unconfined}
          resources:
            requests: {cpu: 500m, memory: 2Gi}
            limits: {cpu: "8", memory: 24Gi, squat.ai/tun: 1}   # /dev/net/tun from the device plugin
          volumeMounts: &mounts
            - {name: home, mountPath: /home/agent}
            - {name: data, mountPath: /data}
            - {name: run, mountPath: /run/agent}
            - {name: shm, mountPath: /dev/shm}
            - {name: tmp, mountPath: /tmp}
        # web terminal for the TUI logins; uses the app container's Docker, starts none itself
        - name: shell
          image: ghcr.io/niki-on-github/multica-agent-runtime:v0.8.0-cpu-<sha7>@sha256:<digest>
          args: ["shell"]
          ports:
            - {name: http, containerPort: 7681}
          envFrom:
            - secretRef: {name: multica-runner}
          securityContext:
            runAsUser: 1000
            runAsGroup: 1000
            allowPrivilegeEscalation: false
          resources:
            requests: {cpu: 10m, memory: 64Mi}
            limits: {cpu: "2", memory: 2Gi}
          volumeMounts: *mounts
        # management UI: agent tasks, resources, workspace cleanup, browser terminals
        # (built from this fork; the published images do not have the webui command yet)
        - name: webui
          image: <your registry>/multica-agent-runtime:webui
          args: ["webui"]
          ports:
            - {name: webui, containerPort: 8090}
          env:
            # WEBUI_AUTH=user:password; without it the server refuses a non-loopback bind
            - {name: WEBUI_AUTH, valueFrom: {secretKeyRef: {name: multica-webui, key: auth}}}
            - {name: MULTICA_DAEMON_PORT, value: "19514"}   # daemon status, same pod
            - {name: MULTICA_WORKSPACES_ROOT, value: /data/workspaces}
          envFrom:
            - secretRef: {name: multica-runner}   # tokens for the terminal's shells
          securityContext:
            runAsUser: 1000
            runAsGroup: 1000
            allowPrivilegeEscalation: false
          resources:
            requests: {cpu: 10m, memory: 64Mi}
            limits: {cpu: "2", memory: 2Gi}   # the terminal runs real work
          volumeMounts: *mounts
      volumes:
        - {name: home, persistentVolumeClaim: {claimName: multica-runner-home}}
        - {name: data, persistentVolumeClaim: {claimName: multica-runner-data}}
        - {name: run, emptyDir: {}}
        - {name: shm, emptyDir: {medium: Memory, sizeLimit: 2Gi}}
        - {name: tmp, emptyDir: {}}
```

Expose the shell (port 7681, WebSocket) only behind an authenticating reverse proxy (OIDC at the
gateway, oauth2-proxy, ...; see [Web shell](../README.md#web-shell)): ttyd has no login and the shell
gives access to every token in the pod and to Docker. Restrict it with a NetworkPolicy to the gateway.

Instead of the `webui` container, `WEBUI_EMBEDDED=1` (+ `WEBUI_AUTH` and a `containerPort: 8090`) on
the `app` container runs the UI next to the daemon: no `shareProcessNamespace` needed, and its Nix
garbage collection cleans the store the agents actually use (each container has its own `/nix`).

The management UI (`webui`, port 8090) has its own login (`WEBUI_AUTH`), but it deletes data and opens
shells: expose it through the same proxy and NetworkPolicy, or only via `kubectl port-forward`. Without
`WEBUI_AUTH` it refuses to listen on `0.0.0.0`. Containers of a pod have separate PID namespaces unless
`shareProcessNamespace: true` is set: without it the UI cannot see the daemon's processes and task
locks, shows a warning, and treats everything changed within `WEBUI_BLIND_GRACE` (6 h) as in use while
the daemon runs tasks. `shareProcessNamespace` also makes the processes of every container visible to
the others (and `/proc/<pid>/environ` of same-uid processes readable) — all containers here run the
same agent user with the same secret, so that changes little. See
[Management web UI](../README.md#management-web-ui).

Several runners (e.g. one `cpu`, one `cuda` with the GPU): one Deployment each, with its own
`MULTICA_DAEMON_ID` / `MULTICA_DAEMON_DEVICE_NAME` / `MULTICA_AGENT_RUNTIME_NAME`, its own PVCs and its
own shell hostname. They can share the secret.

Restart the `app` container after a new CLI login in the shell: the Multica daemon detects CLIs and
their models at start.

## Declarative env profiles

[Env profiles](../README.md#declarative-profiles-configmap--secret) (variables and MCP servers) can be
defined in Git instead of the web UI: a ConfigMap for the definitions, a Secret for the tokens, both in
one projected volume at `/etc/multica-agent-runtime/profiles` of the `app` and `webui` containers.
Files of the same profile are merged (`gitea.json` + `gitea.secret.json`); the web UI shows the
entries locked.

```yaml
apiVersion: v1
kind: ConfigMap
metadata: {name: multica-profiles}
data:
  gitea.json: |
    {"description": "Gitea tools",
     "vars": {"GITEA_HOST": "https://git.example.lan"},
     "mcp": {"gitea": {"command": "gitea-mcp", "args": ["-t", "stdio", "-host", "${GITEA_HOST}"],
                       "env": {"GITEA_ACCESS_TOKEN": "${GITEA_TOKEN}"}}}}
  docs.json: |
    {"mcp": {"docs": {"type": "http", "url": "https://docs.example.lan/mcp",
                      "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}}}
---
apiVersion: v1
kind: Secret
metadata: {name: multica-profiles-secret}
stringData:
  gitea.secret.json: '{"vars": {"GITEA_TOKEN": "..."}}'
  docs.secret.json: '{"vars": {"DOCS_TOKEN": "..."}}'
```

```yaml
      containers:
        - name: app
          volumeMounts:
            - {name: profiles, mountPath: /etc/multica-agent-runtime/profiles, readOnly: true}
        - name: webui
          volumeMounts:
            - {name: profiles, mountPath: /etc/multica-agent-runtime/profiles, readOnly: true}
      volumes:
        - name: profiles
          projected:
            defaultMode: 0440            # readable by the agent user (fsGroup / runAsGroup 1000)
            sources:
              - configMap: {name: multica-profiles}
              - secret: {name: multica-profiles-secret}
```

An agent selects it with `AGENT_ENV_PROFILE=gitea` (or `gitea,docs`) in its custom env in Multica.
Changes reach new tasks after the kubelet's volume sync (about a minute); no restart. Do not mount
single files with `subPath`: those are not updated. `runtime-doctor` lists the profiles it reads and
any broken file.

## Rootful variant

Replace the `app` security context with `privileged: true`, `runAsUser: 0`, drop `hostUsers: false`,
`procMount` and the `squat.ai/tun` resource, and set `DIND_MODE=rootful`.

## Kata Containers (pod in a microVM)

Untested here: notes for a spike. With a Kata `RuntimeClass` the whole pod runs in its own lightweight
VM (Cloud Hypervisor or QEMU). The settings this image needs (unconfined seccomp/AppArmor, unmasked
`/proc`, `SYS_ADMIN`, or `privileged` for rootful Docker) then apply to the guest kernel, not the node's.
The task sandbox (`AGENT_SANDBOX`) stays: all tasks of the pod share one VM, and bubblewrap still keeps
them apart inside it. No change to the image is needed.

Cluster setup (k3s): install [kata-deploy](https://github.com/kata-containers/kata-containers/tree/main/tools/packaging/kata-deploy)
with the k3s option (it writes the runtimes into k3s's `config.toml.tmpl` and creates the
`RuntimeClass`es). Use `kata-clh` or `kata-qemu`; `kata-fc` (Firecracker) needs the devmapper
snapshotter and has no virtio-fs. The nodes need `/dev/kvm`: bare metal, or nested virtualization
enabled when the nodes are VMs. The containerd runtime entry must have
`privileged_without_host_devices = true`, otherwise a privileged pod gets the node's devices.

Changes to the [rootless example](#example-rootless):

| Now (runc) | Under Kata |
|---|---|
| — | `runtimeClassName: kata-clh` |
| `hostUsers: false` | Remove it. Kata and pod user namespaces do not combine reliably, and the VM is the boundary now. |
| `SYS_ADMIN`, `procMount: Unmasked`, `Unconfined` seccomp/AppArmor | Only apply inside the guest, so they are harmless there. Simpler: `privileged: true` (with `privileged_without_host_devices = true`, see above): privileged inside its own VM only, no host devices passed in. |
| `squat.ai/tun` from generic-device-plugin | Probably not needed: the guest kernel has its own tun. Passing a host char device into Kata is unreliable: test it. |
| `DIND_MODE: rootless` | Can become `rootful` (the [rootful variant](#rootful-variant)): dockerd as root of the guest is simpler and faster, and no longer root on the node. |
| `AGENT_SANDBOX: required` | Should work, the Kata guest kernel has user namespaces. Check with `runtime-doctor` and `tests/sandbox.sh` in the pod. |
| NetworkPolicy (e.g. Cilium) | Stays in force: Kata connects the VM's tap device to the pod veth, and the CNI enforces policy on the host side of that veth. |
| Memory | VM size = Kata's `default_memory` + the containers' limits: a 12Gi limit is about 14Gi. The guest does not give freed memory back by default: enable `reclaim_guest_freed_memory` in the Kata config. On ZFS nodes watch the ARC, which competes for the same RAM. |
| ResourceQuota | The `RuntimeClass` `overhead.podFixed` counts against the namespace quota: raise it. |

Still open (test these first):

- **Docker data on `/data`.** Kata passes PVCs into the guest over virtio-fs, and overlay2 cannot use
  virtio-fs as its upper dir: dockerd falls back to `vfs` (slow, full copies per layer).
  `runtime-doctor` prints the storage driver. Ways out: a guest-local `emptyDir` for Docker's data
  (loses the image cache on restart), or a block volume (`volumeMode: Block`, which the entrypoint
  cannot format and mount yet).
- **GPU.** `runtimeClassName: nvidia` and Kata do not mix; GPUs in Kata need VFIO passthrough (one whole
  GPU per pod, no sharing). Keep the `cuda` runner on runc and move only the `cpu` runner.
- **Web UI stats.** The "host" figures (`/proc/stat`, `/proc/meminfo`) show the VM, not the node.
