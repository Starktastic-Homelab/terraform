# terraform

Clones the Packer template into the K3s VMs on Proxmox (`kube-master-01`, `kube-worker-0N`); state lives
in an S3-compatible backend (`providers.tf`). Stage 2 of packer → terraform → ansible → apps; the system
overview is `../CLAUDE.md`.

## What runs live

- **Merging a PR into `main` is an apply** (`apply.yml`, `pull_request: closed`; not `pull_request_target`,
  which GitHub blocks on public repos by default since 2026-12-02). It applies the plan that
  `validate-and-plan.yml` saved for the PR's head commit (S3 `pr-<n>/<head sha>/`) and no other. That plan includes
  *all* drift, not just the diff. The plan comment names its commit: before merging, check that it is the PR's head.
  A merged PR that changes only Markdown files (`*.md`, any folder) and `docs/` applies nothing: `check-conditions`
  reads the PR's file list (old paths of renames too) and stops as for a skip marker, unless the drain or destroy
  box is ticked. Its plan still runs, so required checks report. An unreadable or over-3000 file list applies.
  `README.md`/`renovate.json`-only PRs are path-ignored and get no run at all.
- The skip marker goes in the PR title or body only, never in a commit message: GitHub may read a marker in a
  commit message itself, and then no run exists at all.
- Every PR into `main` that is closed makes an `apply.yml` run, unless it touches only the path-ignored files.
  A PR closed unmerged ends without an apply; a PR closed with a merge conflict gets no run. Anything that is
  not a dispatch and has no `true`/`false` merged flag fails `check-conditions`.
- A PR closed unmerged runs its own branch's copy of `apply.yml`, so a PR that edits `apply.yml` runs that
  edit when it is closed. `validate-and-plan.yml` already gives a branch the same trust on every push.
- Outside destroy mode only a manual dispatch makes a fresh plan; every other event needs the saved plan.
  A head commit whose plan job failed or never ran has no saved plan: its merge fails before the lock.
- A merged fork PR gets no secrets: it fails at the plan download (destroy mode: at `terraform init`, with the
  lock held).
- `cleanup` deletes `pr-<n>/`, with every head commit's plan under it, for every closed PR (merged, unmerged, skip
  marker, docs-only, destroy mode). It keeps the plans when `check-conditions` or the apply failed or was cancelled, so
  a re-run of the failed job can use them.
- A stale saved plan is refused before the lock. The step `Refuse a stale saved plan` (`scripts/apply_preflight.py`)
  compares the lineage and serial inside each saved plan that changes something, in both roots, with
  `terraform state pull`. It also refuses when it cannot compare them, and when both roots' plans change something
  (D25). Nothing has changed then and no lock was taken. A plan that could not be compared (an S3 or init error):
  re-run the failed job. A stale plan: open a new PR and delete the old prefix by hand; the new PR must change a
  file outside `*.md` and `docs/`, or its merge applies nothing, and after a stale storage rebuild it must change
  `generation` again, or its plan is `REFUSED`. A no-change plan is not compared. The PR's plan
  job runs the same compare on its fresh plans (`Self-test the stale plan check`).
- After reopening a closed PR, wait until the `apply.yml` run of the close has finished, then push once more
  (or, if `main` has not moved, re-run the plan job) before merging: that run's `cleanup` deletes whatever
  plan `pr-<n>/` holds when it runs.
- All `apply.yml` runs share one concurrency group and wait in line (`queue: max`, up to 100 waiting): a
  newer run does not cancel a waiting one. A run that only waits for the runner to do its `cleanup` holds
  the group: the line waits behind it. A waiting apply of a merged PR (outside destroy mode) uses its saved
  plan, which can be older than the applies ahead of it, and GitHub does not promise the order, so before
  merging check that no `apply.yml` run is queued or in progress.
- A saved plan is also stale when an apply wrote the state after the PR's last plan run, even if that apply
  has finished by the time of the merge. `apply.yml` refuses such a plan before the lock if it changes anything.
  To avoid that red run, look at the `apply.yml` runs before merging: if a merge or dispatch
  run that applied something (a failed or cancelled one too; when unsure, count it) finished after that plan
  run started, wait until no `apply.yml` run is queued or in progress, then push to the PR branch (Update
  branch, or an empty commit) and read the new plan. A push plans the current `main`. A re-run of the plan
  job plans the same commit as before: it is right only if `main` has not moved, because after another PR
  was merged its plan can undo that PR's change and Terraform accepts it.
- PR-body checkboxes (`.github/PULL_REQUEST_TEMPLATE.md`) pick drain or destroy mode (confirm box
  required). Destroy = `destroy -auto-approve` then `apply -auto-approve`: everything is recreated.
  A plan that replaces a k3s VM runs as drain without the box, also from a dispatch (D41,
  `scripts/k3s_replace_guard.py`; the plan comment says so). Destroy mode never drains.
  The same script refuses a plan that creates a control-plane VM and keeps a worker VM: the PR plan prints
  `REFUSED:`, saves no plan and fails the check, and `maintenance_apply.py` refuses again after the adoption gate,
  before the clone check and any drain, and releases the lock. The way out is a PR that bumps `rebuild_nonce`.
- `workflow_dispatch` on `apply.yml` plans and applies that unreviewed plan (the adoption gate applies) and always
  dispatches Ansible. Packer's `packer-build-<run>` PRs replace every VM, so they drain first (D41).
- **A PR may change one root**: the plan fails when both the k3s root and `storage/` plan changes, and the apply
  checks it again before the lock (`scripts/apply_preflight.py`). One exception, a joint rebuild: the k3s plan replaces
  the control plane and the storage plan replaces the storage VM. Then `maintenance_apply.py --joint --saved-plan` does
  both under one lock, storage first (`docs/storage-safe-maintenance.md`, "Joint rebuild"). `storage/` applies from its own saved plan (S3 `pr-<n>/<head sha>/storage/`) in
  normal mode only, after the k3s step, through `maintenance_apply.py --chdir storage` under the same lock; never on
  dispatch or in destroy mode, and it never dispatches Ansible. A PR that changes `generation` in
  `storage/terraform.tfvars` asks for a rebuild: its plan job lifts `prevent_destroy` for that one plan, so never edit
  `prevent_destroy` by hand (`docs/storage-safe-maintenance.md`). A plan that deletes the storage VM is refused, and the
  lock released, unless its data disks stay and the cluster is drained (`docs/storage-safe-maintenance.md`, "Storage VM
  delete guard"). Without `storage/terraform.tfvars` its plan, apply
  and drift steps do nothing.
- Branch protection on `main`: required checks `Terraform validate and plan`, `Format Terraform, YAML and JSON
  files`, `maintenance-tests`, `Offline cluster rebuild policy` and `Apply gate`; branch up to date; linear history;
  no force pushes; 0 approvals; admins can bypass. A PR that touches only `README.md` or `renovate.json` gets no
  plan and no test checks, so it merges only with `--admin`.
- **Apply gate** (`apply-gate.yml`, check `Apply gate`): it passes for a packer-class PR (changed files exactly
  `packer-manifest.json`, head branch `packer-build-*`, same repo) or with the label `apply-approved`. A push or a
  reopen removes the label. The person who merges sets the label after reading the plan comment of that head
  commit, and sets it last: when every other check of the head is done and the comment names that commit. An agent
  sets it only after Ben's OK for that PR and that head. A docs-only PR applies nothing and still needs the label.
  A re-run of the plan job saves a new plan under the same commit and keeps the label: once the plan has been read,
  re-run no job of that plan run; push instead. If `storage_hold_fence` is 0 and the plan replaces a k3s VM or
  VM 101: add `hold_fence` first, remove it last (apps `docs/runbooks/storage-vm-fencing.md`). The gate runs the
  PR's own copy of the workflow and admins can bypass it, so it guards against mistakes, not against a hostile PR.
  An edit of the PR's title, body (the mode boxes) or base removes the label too, as a push does.

## Commands

```sh
terraform fmt -check -recursive .
terraform init -backend=false && terraform validate   # writes .terraform/ and an unignored lockfile
python3 scripts/tests/test-rebuild-cohort.py          # temp copy, no backend, never applies; needs
                                                      # terraform (TERRAFORM=) + providers (COHORT_PLUGIN_DIR=)
PYTHONPATH=<ansible@main>/scripts python3 scripts/tests/test-maintenance-workflow.py  # PyYAML
python3 scripts/tests/test-adoption-gate.py
python3 scripts/tests/test-storage-ci.py               # workflow wiring + step scripts under sh (check-conditions and the apply gate under bash); PyYAML
python3 scripts/check-readme-images.py
```

A real `terraform plan` needs `S3_ACCESS_KEY`/`S3_SECRET_KEY`/`S3_ENDPOINT` (as `AWS_*`), `PM_API_URL`,
`PM_API_TOKEN_ID`, `PM_API_TOKEN_SECRET`, `TF_VAR_SSH_PUB_KEY`, and `TF_VAR_base_vm_name` from
`packer-manifest.json`, then `. scripts/bpg_env.sh`; copy the plan step in `validate-and-plan.yml`.

## Safe vs ask first

- Safe: everything under Commands, and `terraform plan`.
- Ask first: `terraform apply`/`destroy`/`import`/`taint`/`state`, any `-target`, backend
  `-migrate-state`/`-reconfigure`, merging PRs, `gh workflow run`, and `kubectl` against the cluster.

## Before calling a change done

Run the fmt check, isolated validate and both test suites (always the cohort test for VM or provider
changes), plus a plan if credentials exist. Report which VMs would be replaced and what Ansible will do
next. Never commit `.terraform/`, `.terraform.lock.hcl` or `*.tfplan`.

## Gotchas and past decisions

- A new control plane takes every worker. Each VM's generation holds the template name and `rebuild_nonce`,
  so a new Packer image or a nonce bump replaces all three VMs (workers destroyed first and created last,
  `depends_on` in `main.tf`), and `scripts/k3s_replace_guard.py` refuses a plan that creates a master and
  keeps a worker.
- Worker IPs/VMIDs are offset by `master_count` (`main.tf`); NIC 0 (`ipconfig0`) is Ansible's address.
- The k3s VMs carry no data disks and join no pool: retained volumes are iSCSI from the storage VM (apps ADR
  0017; Proxmox CSI and pool `k3s-csi` retired December 2026). Never add Terraform-managed SCSI disks.
- Never attach a drive to a k3s VM out of band: on any disk change bpg detaches every drive the config does
  not list (ADR 0017 F10).
- VMs 200-202 were adopted from telmate by `import` and a telmate `removed` block (ADR 0017 D50, PR A
  terraform#267); PR B removed that scaffolding and the telmate provider. `scripts/adoption_gate.py` stays: it
  refuses an adoption plan with any change beyond `reboot_after_update`, `timeout_shutdown_vm`,
  `timeout_stop_vm` and `purge_on_destroy` (plan check, and `maintenance_apply.py` before the lock moves), and
  refuses every other plan while a root `import` block is left over. An imported VM drifts on every attribute;
  a rebuilt one only on its configured blocks.
- The canary VM 299 (ADR 0017 D50(h), terraform#268) proved the first bpg clone of 901 read-only and was
  destroyed by its follow-up PR.
- Maintenance lock (`docs/storage-safe-maintenance.md`): failed runs keep the lock. Never
  clear it on a timer or rerun apply to take it over; if only the dispatch failed, retry it with its
  original payload. No targeted production applies.
- Drain cordons every node, then drains workers before masters with `--disable-eviction`; one-at-a-time
  draining caused a rescheduling storm and lost etcd leadership
  (`docs/superpowers/specs/2026-09-01-k3s-drain-rescheduling-design.md`). Ansible uncordons (#228).
  A normal-mode apply switches to drain when the plan replaces a k3s VM (D41: retained volumes are always
  staged on a worker, and a VM stop skips their unstage; the destroy is a guest shutdown that PVE forces after
  240 s, and the drain fails closed before any mutation), so it needs the Kubernetes API.
- `bpg/proxmox` is pinned to `0.127.0`, the same as `storage/`; a bump changes how the imported VMs are read,
  so re-run the cohort test and read the plan (Renovate groups it, no automerge). GPU VFs keep `pcie = false`
  (enabling it was reverted, #182).
- A destroy (replace or destroy mode) is a guest shutdown, `stop_on_destroy = false` with
  `timeout_shutdown_vm = 240`, while the agent or ACPI is on (a hard stop tore Tempo blocks on 11-20). A
  guest that outlasts it is force-stopped by PVE and the destroy goes on (bpg #3374, unproven live). Any
  other destroy error fails the apply with the lock held, and VMs may be left stopped.
- After a failed replace, never dispatch: `terraform_data.generation` changes only after the VM's destroy, so
  the next plan shows that replace again. Start the stopped VMs, release the lock by ansible
  `docs/maintenance-lock-release.md`, then open a PR that bumps `rebuild_nonce` (ADR 0017 D50(i);
  `docs/storage-safe-maintenance.md`).
- `reboot_after_update = false`: a CPU or memory change applies as pending, and bpg's read may already show
  the new value, so drift hides that the VM still runs the old size. Check `qm pending <id>`, then reboot or
  rebuild.
- No backend state locking: the `terraform-apply` concurrency group and the maintenance lock serialize.
- `drift.yml` keeps its timeout: self-hosted jobs never time out while the runner is down.

## Contracts

Changing a contract means changing both sides together; see `../CLAUDE.md`.

- Image ← packer: `packer-manifest.json`; the `k3s` entry's `custom_data.vm_name` is read by name (`apply.yml`,
  `validate-and-plan.yml`, `drift.yml`) into `var.base_vm_name` (`variables.tf`).
- Dispatch → ansible: `trigger-ansible` job in `apply.yml`; payload from `scripts/maintenance_apply.py` (its
  k3s step or its joint step).
- Inventory → ansible: VM `tags` and `ipconfig0` in `main.tf`.
- Maintenance lock ↔ ansible: helper checked out from ansible `main` in `apply.yml` and
  `validate-and-plan.yml` (the test in `scripts/tests/test-maintenance-workflow.py` holds it there).
- Proxmox credentials: bpg (both roots, `check_clone_source.py`) reads `PROXMOX_VE_*`, mapped from the same
  `PM_*` secrets and `TF_VAR_SSH_PUB_KEY` by `scripts/bpg_env.sh`.
- Storage template ← packer: the `storage` entry of `packer-manifest.json` (`scripts/storage_template_env.sh`); the
  clone check refuses when the template at that VMID is missing, has another name or another root disk.
- `KUBECONFIG_RAW` ← ansible (org secret; used by drain mode and the storage VM delete guard).
- CSI driver name ← apps `infrastructure/system/democratic-csi/manifests/values.yaml` (`csiDriver.name`): read by
  `scripts/storage_delete_guard.py`, which also needs the tag `k3s` and VM name = node name (`main.tf`).

## Git

Commit only in this repo. Never push or open PRs unless asked. Never commit secrets, state or plans.
