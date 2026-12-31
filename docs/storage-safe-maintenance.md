# Storage-safe maintenance

> Moved from the README on 2026-11-16. The text is unchanged.

## Storage-safe maintenance coordination

The companion Ansible maintenance PR must be merged and VM300's shared lock
bootstrap qualified before this workflow is enabled. `apply.yml` pins the same
Ansible helper used by Apps/Ansible and bind-mounts
`/var/lib/homelab-maintenance:/maintenance`. A missing runner marker blocks all
VM mutations. Normal, drain and destroy modes run under one persistent owner;
failed plan downloads cannot reach mutation. Drain and apply share a single job,
avoiding cross-job secret-output loss. Ownership is rechecked before every
infrastructure command. Successful apply releases it before Ansible dispatch
acquires its own operation. Terraform no longer waits for Kubernetes on fresh
VMs: Ansible installs k3s first, waits for inventory nodes to become Ready, then
restores scheduling before ArgoCD bootstrap. Ansible releases only on success.

Merge the companion Ansible drain-recovery receiver **before this sender**.
The `infrastructure-changed` payload carries `drained_nodes`, containing only
nodes that were schedulable before Terraform cordoned them. Ansible patches only
names still present in its current inventory; removed nodes need no recovery.
Existing intentional cordons on surviving Node objects remain held. A new Node
object after VM/cluster recreation has Kubernetes' normal scheduling defaults;
this handoff does not persist operator cordons across object deletion.
Normal/destroy operations send an empty list; old dispatches and ordinary Ansible
push/manual runs do not perform drain recovery. If dispatch fails after successful
apply/release, inspect both workflow runs and retry that failed dispatch with its
original payload; do not rerun drain/apply to reconstruct the pre-drain list.

Failure/cancellation leaves the operation record on VM300. Inspect the owning
run and exact stage, stop concurrent GUI actions, and reconcile actual VM and
writer state before explicitly releasing as the original owner. Never clear a
lock on a timer or rerun apply to take over. A lock protects participating tools;
it cannot constrain a Proxmox administrator using the GUI. Review current writer
holds and generation-retirement evidence before replacing an iSCSI worker.

### Destroy is a guest shutdown

A hard stop loses writes that had not reached disk yet: on 2026-11-20 the old provider's hard stop left Tempo with an empty
block, which stopped its retention. The k3s VMs use bpg's `stop_on_destroy = false` with `timeout_shutdown_vm = 240`
(#245's reviewed bound, against about 95 s measured), so a replace or destroy-mode destroy first asks the guest to
shut down (`status/shutdown` with `forceStop=1`) while the agent or ACPI is on. A guest that outlasts the 240 s is
force-stopped by Proxmox and the destroy goes on (bpg #3374, source-read and unproven live). Any other destroy or
create error fails the apply, and the lock stays held. Shutdowns run per VM under Terraform's parallelism, not in
one batch, and nothing restarts a VM after a failed apply: a failed run can leave VMs stopped.

### Recovery after a failed replace (ADR 0017 D50(i))

Each VM's `terraform_data.generation` changes only after that VM's destroy has completed (apply run 48439924637,
2026-12-10). So after a failed destroy (any error other than the shutdown timeout) state holds the old generation and
the old VM, and the next plan shows that replace again: read it before any merge. Bring each step to Ben:

1. Never dispatch `apply.yml` after a failed replace.
2. Start every VM the failed run left stopped (`qm start <id>`) and wait until every node is Ready. Without this the
   next drain waits on the pods of the NotReady node and fails after the lock is taken.
3. Release the lock by ansible `docs/maintenance-lock-release.md` (section 3.4, then section 4).
4. Open a PR that bumps `rebuild_nonce` in `terraform.tfvars`, which replaces all three VMs. It carries no skip
   marker in title, body or commits. Before merging, every node must be Ready.
5. After its deploy, uncordon by hand any node still `SchedulingDisabled`: the failed run cordoned it, and the next
   run's `drained_nodes` lists only nodes that were schedulable.

This assumes the only casualty is a VM left stopped. If another VM was already destroyed or recreated, "every node
Ready" is unreachable: with the master still serving the API, delete the dead Nodes' objects first; with no API,
destroy mode is the way out. Bring either case to Ben.

### Pending size changes and drift

`reboot_after_update = false`: a CPU or memory change applies as pending, and bpg's read may already show the new
value, so the drift plan hides that the VM still runs the old size. Check `qm pending <id>`, then reboot or rebuild.
VMs 200-202 were adopted by `import`, so they drift on every attribute bpg reads; a VM rebuilt from the module
drifts only on its configured blocks.

Offline behavioral checks (with the pinned Ansible helper on `PYTHONPATH`):
`python3 scripts/tests/test-maintenance-workflow.py`. These use fake executables,
not live Terraform state; real cross-container locking remains a deployment gate.

### No out-of-band drives (ADR 0017 F10)

The k3s VMs carry no data disks: retained volumes are iSCSI from the storage VM. bpg's `disk` is a flat list, and on
any change to it bpg deletes every live drive the config does not list. Never attach a drive to a k3s VM by hand:
the next disk edit would detach it.

### Adoption gate

VMs 200-202 moved from telmate to bpg by `import` and a telmate `removed { lifecycle { destroy = false } }` block
(PR A, terraform#267); the follow-up PR (PR B) deleted both and the telmate provider, so the gate now passes every
plan untouched.
`scripts/adoption_gate.py` reads the plan JSON. While any change imports a VM or forgets a
`proxmox_vm_qemu`, it allows only those forgets, imported VMs whose changed keys are a subset of
`reboot_after_update`, `timeout_shutdown_vm`, `timeout_stop_vm` and `purge_on_destroy`, and `terraform_data`
generation creates or no-ops. While any root `*.tf` holds an `import` block, it refuses every other plan, and
destroy mode refuses before the lock. It prints addresses, action lists and key names, never values. The PR plan
step runs it (a failure leaves no saved plan in S3 and a red check), and `maintenance_apply.py` runs it again on
the saved plan before any drain or apply.

### k3s VM replace drains first (D41)

Right after the adoption gate, the new-control-plane check (below) and the clone check, from the same parsed plan,
`maintenance_apply.py` switches a normal-mode apply to drain when the plan replaces any
`module.master_nodes[*]` or `module.worker_nodes[*]` VM (`scripts/k3s_replace_guard.py`), PR merge and
dispatch alike; the lock keeps its `terraform-normal` name and `drained_nodes` is sent as in drain mode.
Retained volumes are always staged on some worker, and stopping it without a drain would skip their unstage: the
destroy is a guest shutdown that Proxmox forces after 240 s. The drain fails closed before any mutation. The
storage root (`--chdir`) never drains (its deletes pass the guard below), a delete-only change does not switch, and destroy mode never
drains. If the Kubernetes API is down, `kubectl get nodes` fails before any Terraform mutation and the
lock is kept, as for every failed drain. The PR plan comment prints the replaced VMs on a `NOTICE:` line.
Before the lock, `apply.yml`'s step `Refuse a stale saved plan` (`scripts/apply_preflight.py`) checks each saved
plan that changes something, in both roots: the lineage and serial of the state it was planned against must match
`terraform state pull`. A stale plan, or one that cannot be compared, is refused with nothing changed and no lock
taken. For a stale plan open a new PR; if the stale plan was a storage rebuild, that PR must change `generation` again
("Merged, but not rebuilt" below).

A plan that creates a control-plane VM (a create or a replace) and keeps a worker VM is refused: a new control
plane is a new cluster, and nothing joins a kept worker to it (`new_master_keeps_workers` in
`scripts/k3s_replace_guard.py`). The PR plan step prints `REFUSED:` in the plan comment, saves no plan and fails
the check. `maintenance_apply.py` refuses again, PR merge and dispatch alike, after the adoption gate and before
the clone check and any drain, and releases the lock: nothing has changed. The way out is a PR that bumps
`rebuild_nonce` in `terraform.tfvars`, which replaces all three VMs. Destroy mode and the storage root are not checked.

### Storage VM rebuild: the lift at plan time

A PR asks for a rebuild of the storage VM by changing `generation` in `storage/terraform.tfvars`. Nothing else is needed.
`prevent_destroy = true` stays in `storage/main.tf` for good and is never edited by hand; a test keeps it so.

The PR's plan job (`validate-and-plan.yml`, step `Create storage root plan`) compares `generation` with `main`, the first
parent of the merge commit it checks out. If it differs, the job copies `scripts/storage-lift.tf` to
`storage/lift_override.tf` for that one plan and removes it again. The plan comment then says
`LIFTED: generation <old> -> <new>; prevent_destroy is off in this plan only.` The saved plan carries the lift, so
`apply.yml` applies it as any other plan, behind the delete guard below. `drift.yml` never lifts.

**Merged, but not rebuilt** (the guard refused, or the apply failed): `main` asks for a generation that the real VM does
not have. While VM 101 exists, every other terraform PR that gets a plan and every `drift.yml` run are red until it is
settled; the plan comment says `REFUSED: this plan would destroy the storage VM`. The same line comes when something
else forces a replace, for example a provider update: then read the plan job's log. The ways out of an open rebuild:

- the guard refused for the drain or the cluster: act on its reason, then re-run the failed job (below);
- the guard refused for a data disk, the plan was stale, or the clone check refused: a new PR that changes `generation`
  again. Only that lifts; a PR that changes any other file is `REFUSED`;
- the apply failed, or the VM is tainted or half-created: the lock stays held in `applying`, so read the log and release
  it first (apps `docs/runbooks/storage-vm-rebuild.md`, "Undo"). Then a new PR that changes `generation` again;
- the VM was never touched and the rebuild can wait: a new PR that sets the old number back;
- VM 101 is gone from Proxmox and from the state: any storage plan creates it, with no lift. After a joint rebuild that
  stopped there, `main` names a new k3s image too, so the next PR would change both roots and is refused: a create is no
  joint rebuild. `(not rehearsed)` Open a PR that puts the old `k3s` entry back in `packer-manifest.json` (the `storage`
  entry stays new), so that only the storage root changes. If VM 101 exists on Proxmox but
  not in the state, stop: a new `generation` does not help, because the plan only creates and the VMID is taken.

A packer build that changed the storage template's name is a trap: a new `generation` still plans with the old name from
`main`'s manifest, and the packer PR is `REFUSED` while the rebuild is open. From reading only `(not rehearsed)`: set the
old number back, merge the packer PR (it replaces the k3s VMs too), then open a new rebuild PR.

Once a new PR has settled an open rebuild, never re-run the old failed job, and delete its `pr-<n>/` prefix in S3
(Ben's OK).

### Storage VM delete guard

The storage VM's destroy is a hard stop, so nothing may write to it by then. When a storage plan deletes it (a replace
or a plain delete), `maintenance_apply.py --chdir storage` asks `scripts/storage_delete_guard.py` after the clone check,
right before the apply. The delete goes on only if:

1. the plan keeps every data disk (every `disk` but `virtio0`) exactly as it is, so a plain delete is always refused;
2. every node is cordoned, and every running VM with the tag `k3s` is one of those nodes and `Ready` (a hung worker can
   lose its attachments and still write);
3. no VolumeAttachment of `org.democratic-csi.node-manual` exists, whatever its status.

If `kubectl` fails or lists no node, the delete goes on only if Proxmox shows every `k3s` VM as `stopped`: workers write
on without a control plane, so no answer proves nothing. There is no override. An error in the guard is a refusal.

A refusal (`Refusing apply: storage guard: <reason>`) changes nothing and releases the lock. The way on:

- Not drained: cordon and drain as in apps `docs/runbooks/storage-vm-rebuild.md`, then re-run the failed job. It uses the
  same saved plan (not rehearsed).
- Data disks: the plan is wrong. Open a new PR that fixes it and changes `generation` again. The PR's plan job runs this one check too: `REFUSED:` in the plan
  comment, a red check and no saved plan.
- No cluster, a node that is not `Ready`, or volumes stuck on the workers behind a dead storage VM: shut the three k3s VMs
  down (`qm stop` for one that hangs on the dead storage), then re-run the failed job (not rehearsed). The PR must be
  planned and green while those VMs still run on Proxmox, and nothing is pushed after they are off: with them off, the
  k3s root plans to start them, and that mix of both roots is refused (D25). For a new plan start them first.
- `Proxmox lists no k3s VM`: they were destroyed, or the token cannot read them. Recreate the k3s VMs or fix the token
  first.

Limits: it does not count iSCSI sessions on the storage VM (the runbook's drain gate does), it does not check a plan that
only updates the VM, and Proxmox's status can lag by some seconds, so start no k3s VM during the apply.

### Joint rebuild: the storage VM and the cluster in one run

First real run: 2026-12-31 (#300, `apply.yml` run 52668461396 attempt 2), about 29 minutes from the cordon to every app
healthy, volumes unchanged. Only the success path has run. It bumped `rebuild_nonce` on the images that already ran, so a
joint rebuild on a `packer-build-<run>` PR is `(not rehearsed)`.

A PR may change both roots only if the k3s plan replaces the control plane (the check above then
forces every worker) and the storage plan replaces the storage VM. `scripts/apply_preflight.py` decides it, in the PR's
plan job and again before the lock; every other mix is refused (D25). It is asked for by one line, `generation` + 1 in
`storage/terraform.tfvars`, on the open `packer-build-<run>` PR, which then needs the label `apply-approved`.

`apply.yml` then runs `maintenance_apply.py --joint --saved-plan` in place of its two apply steps, under one lock with
the operation `terraform-joint`:

1. Every check that reads only the plans and Proxmox, for both roots. A refusal changes nothing and frees the lock.
2. Cordon the schedulable nodes and drain the workers. A failed drain is only a warning, because the next step decides.
3. Ask the delete guard above every 10 s, for 10 minutes at most. An error counts as "not yet". Then drain the master and
   ask again: the CSI attacher runs there, so an earlier drain could leave the last volumes attached.
4. If it never passes: uncordon the nodes this run cordoned, free the lock, stop. Nothing was replaced.
5. Apply `storage/` (stage `applying`), then the k3s root (stage `applying-k3s`), then send the usual dispatch.

A failure in step 5 keeps the lock and sends nothing. ansible's deploy sees that the storage VM is new and prepares it
before any app starts. The ways out of every stop: ansible `docs/maintenance-lock-release.md` 3.11. **While the storage
VM is new and the k3s VMs are not replaced, merge nothing in terraform:** `main` already names the new image, so every
next plan replaces the k3s VMs. The operator's steps: apps `docs/runbooks/storage-vm-rebuild.md`, "Together with the k3s
VMs".

### A new control plane takes every worker

The accepted policy is to rebuild all three k3s VMs when the sole control-plane
VM is replaced. Worker-only replacements remain independent. In-place control-plane
CPU/memory changes do not require a worker rebuild. The ordinary Packer → Terraform
→ Ansible handoff remains the entry point; no Velero checkpoint or additional
per-rebuild confirmation is introduced.

Each VM's `terraform_data.generation` input holds the template name and `rebuild_nonce`, the same two values
for all three VMs, and the VM's `replace_triggered_by` names that resource. A new Packer image or a nonce bump
therefore replaces all three, and `depends_on` on the worker module destroys the workers before the control
plane and creates them after it. Nothing in the configuration replaces the control plane alone. A plan that
does so anyway (a `-replace`, a VM that is gone from Proxmox) is refused by the new-control-plane check above.
A create of the generation fires no replace (terraform v1.17.3), so adopting the VMs replaced nothing.

The existing apply workflow dispatches Ansible only after Terraform succeeds.
Packer guests have no k3s installation, so a new master cannot bootstrap its fresh
cluster before worker replacement finishes through that workflow. Failed apply
retains maintenance ownership and skips Ansible; this change does not authorize
clearing that lock, bypassing the pipeline, using targeted production applies or
reattaching storage to an unfenced old writer. Full destroy mode keeps its existing
sequence. NAS exports, external image ownership and retained disks stay outside
this VM lifecycle.

`python3 scripts/tests/test-rebuild-cohort.py` runs real pinned-provider plans in a
temporary local backend with synthetic bpg state, a closed loopback API endpoint and
refresh disabled. It never applies. Initial provider
installation may need network access. The checks cover the adopted no-op plan, the order of
workers and control plane in the apply graph, a new image that replaces all three VMs, a
control-plane-only replace that keeps the workers and is refused, and the nonce bump after a
failed destroy. Runtime power-off/deletion,
retained storage survival and the integrated Ansible handoff still
need disposable-lab qualification before activation. The paired drain handoff moves
readiness and uncordoning after Ansible installs k3s and before application bootstrap;
offline checks and a no-op production plan do not qualify a live replacement.

### Persistent CSI resource-pool membership

> History. `k3s_resource_pool` was removed with the Proxmox CSI retirement (December 2026); the VMs join no pool,
> and the `k3s-csi` pool, user, token and ACLs are deleted on the Proxmox side (migration plan Task 5.4).

`k3s_resource_pool` defaults to `null`, preserving existing VM placement. After
separately creating and qualifying the shared CSI pool with Ansible's manual
`proxmox-csi-storage.yml`, set it to that pool's name in the reviewed activation PR.
The existing Proxmox provider then assigns both control-plane and worker VMs to
the pool during creation and keeps membership on replacement. Enrollment of
existing VMs is an in-place update in the pinned provider's offline plans.

The pool itself and CSI user/token grants are external shared infrastructure;
Terraform neither creates nor destroys them. This matters because VM-specific
ACLs disappear with VM deletion, while pool grants can cover replacement VMs.
Keep the pool limited to k3s VMs and keep the reserved image-owner ID outside
all VM/container allocations. Never add NAS storage or unrelated VMs to this pool.
The pool must exist before enrollment; a source merge with the default `null`
does not activate membership or grant CSI access. Integrated permissions and
replacement behavior still need disposable-lab qualification before activation.

The provider-plan regression suite now covers pool removal instead: dropping an existing membership is an
in-place update with no replacement, and `k3s_resource_pool` is refused as an undeclared variable.
