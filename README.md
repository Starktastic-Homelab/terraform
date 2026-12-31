<p align="center">
  <img src="docs/diagrams/banner.svg" alt="terraform, stage 2 of 4 of Starktastic Homelab: three K3s VMs on Proxmox with 16 vCPU and 60 GB of memory, cloned from the template and applied on merge by six workflows.">
</p>

<p align="center">
  <a href="https://github.com/Starktastic-Homelab/terraform/actions/workflows/apply.yml"><img src="https://github.com/Starktastic-Homelab/terraform/actions/workflows/apply.yml/badge.svg" alt="Terraform apply"></a>
  <a href="https://github.com/Starktastic-Homelab/terraform/actions/workflows/drift.yml"><img src="https://github.com/Starktastic-Homelab/terraform/actions/workflows/drift.yml/badge.svg" alt="Drift detection"></a>
  <a href="https://github.com/Starktastic-Homelab/terraform/actions/workflows/validate-and-plan.yml"><img src="https://github.com/Starktastic-Homelab/terraform/actions/workflows/validate-and-plan.yml/badge.svg" alt="Validate and plan"></a>
</p>

This repository owns the three virtual machines the homelab's K3s cluster runs on: one control plane and
two workers, cloned on Proxmox VE from the Debian template that packer builds. Applies run in CI: a pull
request saves a plan, merging it applies that plan under a maintenance lock, and a successful apply tells
ansible to install K3s on the result.

## Where it sits

<p align="center">
  <img src="docs/diagrams/chain.svg" alt="Delivery chain of packer, terraform, ansible and apps, with terraform highlighted: it takes in the manifest pull request from packer and hands over three K3s VMs, then a dispatch to ansible.">
</p>

Packer's build opens a pull request here that rewrites `packer-manifest.json`. The template name in that
file becomes `var.base_vm_name`, so merging the pull request replaces all three VMs with clones of the new
image. When an apply changes anything, this repository sends the `repository_dispatch` event
`infrastructure-changed` to ansible, which finds the VMs by their `k3s` tags and installs the cluster; the
[organization profile](https://github.com/Starktastic-Homelab) shows the whole chain.

## How it works

### What Terraform creates

<p align="center">
  <img src="docs/diagrams/cluster-topology.svg" alt="Cluster topology: the Debian 13 template VM 901 is cloned into kube-master-01, kube-worker-01 and kube-worker-02 ; each VM has an address on bridges vmbr0 and vmbr1, each worker gets a GPU virtual function, and all three VMs are recreated together when the template name or rebuild_nonce changes.">
</p>

| VM | ID | Tags | Size | `vmbr0` (management) | `vmbr1` (services) | PCI device |
|---|---|---|---|---|---|---|
| `kube-master-01` | 200 | `k3s,master` | 4 vCPU, 12 GB, 96 GB disk | `10.9.9.50` | `10.9.8.50` | none |
| `kube-worker-01` | 201 | `k3s,worker` | 6 vCPU, 24 GB, 96 GB disk | `10.9.9.51` | `10.9.8.51` | GPU virtual function |
| `kube-worker-02` | 202 | `k3s,worker` | 6 vCPU, 24 GB, 96 GB disk | `10.9.9.52` | `10.9.8.52` | GPU virtual function |

`main.tf` calls one module, `modules/vm`, once for the control plane and once per worker. The module
wraps a single `bpg/proxmox` `proxmox_virtual_environment_vm` resource: a q35 machine with SeaBIOS and the host CPU type, a virtio
disk with discard and an I/O thread, and a cloud-init drive that sets the `debian` user, the SSH key, the
static addresses and the DNS server.

- **Nothing is numbered by hand.** VM IDs count up from 200, and every address is
  `cidrhost(base_cidr, start_offset + index)` with an offset of 50. Workers continue after the control
  plane, so IDs and addresses stay contiguous. Only `vmbr1` sets a gateway (`10.9.8.1`); the first NIC is
  the address ansible connects to.
- **The GPU comes from a Proxmox resource mapping.** Each worker asks for one device from the PCI mapping
  `k3s-worker-gpus`, so no host PCI address appears in this repository.
- **A new control plane takes every worker.** A replaced control plane starts a fresh cluster, and the retained
  CSI volumes require the old workers to disappear with it. Each VM's `terraform_data.generation` holds
  the template name and `rebuild_nonce`, the same two values for all three VMs, and `replace_triggered_by`
  replaces the VM when it changes. So a new image or a nonce bump rebuilds all three: the workers are destroyed
  before the control plane and created after it (`depends_on`). A plan that creates a control-plane VM and keeps
  a worker is refused, in the pull request and again before the apply (`scripts/k3s_replace_guard.py`).
  Worker-only changes stay independent.
  The generation changes only after the VM's destroy, so after a failed destroy the next plan shows the replace
  again: bump `rebuild_nonce` in a pull request instead of dispatching (`docs/storage-safe-maintenance.md`).
- **No data disks on the k3s VMs.** Retained volumes live on the storage VM and reach the workers over
  iSCSI (apps ADR 0017), so the module manages only the boot disk and the cloud-init drive, and the VMs
  join no Proxmox resource pool. Proxmox CSI and its pool `k3s-csi` were retired in December 2026.
  On any disk change bpg detaches every drive the config does not list, so never attach a drive to a k3s VM
  by hand (ADR 0017 F10).
- **Adopted, not recreated.** The VMs moved from `telmate/proxmox` to `bpg/proxmox` by `import` and a telmate
  `removed` block that forgot them without a destroy (terraform#267); the follow-up pull request removed both and
  the telmate provider. `scripts/adoption_gate.py` lets such a plan through only when it changes nothing but
  provider-only settings, in the plan check and again before the apply. An imported VM drifts on every
  attribute; a rebuilt one only on its configured blocks.
- **Destroy is a guest shutdown.** A replace or destroy asks the guest to shut down (240 s, while the agent
  or ACPI is on); a guest that outlasts it is force-stopped by Proxmox and the destroy goes on. Any other
  destroy error fails the apply and keeps the lock.
- **Size changes wait for a reboot.** `reboot_after_update = false`: a CPU or memory change applies as
  pending, and the drift plan may already read the new size. Check `qm pending <id>`, then reboot or
  rebuild.

### From pull request to dispatch

<p align="center">
  <img src="docs/diagrams/apply-flow.svg" alt="Apply flow: a pull request runs validate-and-plan.yml, which tests, plans and saves the plan to S3; after a person merges, apply.yml picks a mode, applies under the maintenance lock, dispatches ansible if something changed and deletes the saved plan; drift.yml plans every day and keeps one drift issue up to date.">
</p>

**On a pull request**, `validate-and-plan.yml` runs three jobs side by side. Two are offline test suites:
one runs the locked apply against fake tools, the other plans with the real pinned provider against
synthetic state to prove which changes recreate which VMs. The third validates and plans against the live
state, and a fourth job posts that plan as a sticky comment that names its commit. The plan file holds prior
state, so it goes to an S3 bucket under `pr-<n>/<head sha>/` instead of a workflow artifact that anyone could
download. Before the upload the plan job runs the apply's stale-plan check on its own fresh plans.

**A merge is an apply.** `apply.yml` reads the mode from the checkboxes in the pull request body:

| Mode | Selected by | What runs |
|---|---|---|
| normal | nothing ticked | The saved plan |
| drain | the drain box and the confirm box, or a plan that replaces a k3s VM (also from a dispatch) | Cordon every node, drain the workers and then the control plane, then the saved plan |
| destroy | the destroy box and the confirm box | `terraform destroy`, then a fresh `terraform apply` with no saved plan |

Ticking drain or destroy without the confirm box fails the run, and so does ticking both. A skip pattern
such as `[skip ci]` in the pull request title or body ends the run without an apply. Keep the marker out
of commit messages: `check-conditions` reads the last one too, but GitHub may then start no run at all.
Drain mode cordons everything first because draining one node at a time made the evicted pods pile onto
the next node to be drained. A plan that replaces a k3s VM drains even with no box ticked. The destroy is a guest
shutdown that Proxmox forces after 240 s, so the drain unstages the retained volumes on every worker first, and
a drain that fails stops the run before anything is destroyed; the plan comment says so before the merge.
Destroy mode never drains.

**Only the plan of the merged commit, and only a fresh one.** `apply.yml` downloads the plan that was saved for
the pull request's head commit and no other. Before it takes the lock, `scripts/apply_preflight.py` compares each
saved plan that changes something with the current state. It refuses a stale plan, a plan it cannot compare, and
a pair of plans that change both roots. A refusal changes nothing and takes no lock.

**A merge needs an approval.** The required check `Apply gate` passes for packer's manifest pull request (only
`packer-manifest.json`, from a `packer-build-*` branch of this repository) and otherwise only with the label
`apply-approved`. The person who merges sets the label after reading the plan comment of that head commit; a new
push, a reopen or an edit of the title, body or base removes it. A pull request that changes only documentation
applies nothing and still needs the label. The check runs the pull request's own copy of the workflow and admins
can bypass it: it catches mistakes, not a hostile change.

**The apply holds a lock.** The `apply` job runs `scripts/maintenance_apply.py` on the self-hosted runner
with the runner's `/var/lib/homelab-maintenance` directory mounted. The lock helper comes from the
ansible repository at `main`, and ansible's deploy takes the same lock. The script acquires the
lock as `terraform-<mode>`, verifies ownership before every `kubectl` and `terraform` command, moves the
lock through `applying` and `recovering`, and releases it at the end. A failed command leaves the lock
held: nothing else can start, no dispatch is sent, and a person has to reconcile and release it. The
backend has no state locking, so this lock and the workflow's `terraform-apply` concurrency group are what
keep two applies apart.

**Ansible hears about changes only.** A saved plan with no changes takes and releases the lock and stops
there. Otherwise `trigger-ansible` sends `infrastructure-changed` with the payload `drained_nodes`: the
nodes that were schedulable before the cordon, or an empty list outside drain mode. Terraform never
uncordons. Ansible does that after K3s is back, for the nodes on that list. `cleanup` then deletes
the saved plan. It runs for every closed pull request, merged or not, and keeps the plan when
`check-conditions` or the apply failed or was cancelled, so that a re-run can still use it.

Starting `apply.yml` by hand makes a fresh plan of the branch it is started on (normally `main`), applies
that plan file, and always dispatches. The run still takes the lock. `-auto-approve` is destroy mode only.

**Drift becomes an issue.** Every day at 08:00 UTC, `drift.yml` plans against the live state. If the plan
has changes it opens an issue labelled `drift`, or comments on the one already open. When a later plan
comes back clean it comments and closes the issue.

## What is in the repo

| Path | What it holds |
|---|---|
| `main.tf` | The two module calls, the address arithmetic and the order of workers and control plane |
| `modules/vm/` | The `proxmox_virtual_environment_vm` resource and its `terraform_data.generation`: disk, NICs, cloud-init, the PCI mapping, lifecycle rules |
| `variables.tf`, `terraform.tfvars` | Counts, sizes, bridges and `rebuild_nonce` |
| `providers.tf` | The S3 backend and the pinned `bpg/proxmox` provider |
| `outputs.tf` | IDs, names and addresses of the nodes |
| `packer-manifest.json` | Written by packer's pull request; the `k3s` entry's `custom_data.vm_name` is read, by name |
| `scripts/maintenance_apply.py` | The locked drain and apply that `apply.yml` runs |
| `scripts/apply_preflight.py` | Refuses a stale saved plan before the lock |
| `scripts/adoption_gate.py` | Refuses an adoption plan that changes more than provider-only settings |
| `scripts/tests/` | The two offline suites that `validate-and-plan.yml` runs |
| `.github/workflows/` | The six workflows below |
| `.github/actions/s3-cp/` | Composite action that copies the plan to and from the bucket |
| `.github/PULL_REQUEST_TEMPLATE.md` | The mode checkboxes |
| `docs/` | The maintenance runbook and the diagrams on this page |

## Workflows

| Workflow | Runs on | What it does |
|---|---|---|
| `validate-and-plan.yml` | pull request | Runs the two test suites, validates, plans, saves the plan file and comments the plan on the pull request |
| `apply.yml` | pull request closed, manual | Applies the saved plan of a merged pull request under the maintenance lock, dispatches ansible if anything changed, deletes the saved plan |
| `drift.yml` | daily 08:00 UTC, manual | Plans against the live state; opens, comments on or closes the drift issue |
| `format.yml` | pull request, manual | Runs `terraform fmt` and Prettier on YAML and JSON, and commits the result |
| `readme-images.yml` | pull request that touches Markdown or `docs/diagrams/` | Checks that every image a Markdown file references exists |
| `apply-gate.yml` | pull request opened, pushed to, reopened, edited, labelled or unlabelled | The required check `Apply gate`: passes for packer's manifest pull request or with the label `apply-approved`, and removes the label on a push, a reopen or an edit |

`validate-and-plan.yml` and `apply.yml` ignore changes to `README.md` and `renovate.json` only. A merged pull
request that changes nothing but Markdown files and `docs/` still gets its plan and an `apply.yml` run, but
`check-conditions` sees the file list and applies nothing, unless the drain or destroy box is ticked. It still
needs the label `apply-approved`. Any other merged pull request is an apply.

## Run it

Everything that changes infrastructure runs in CI. These checks are safe on a workstation:

```sh
terraform fmt -check -recursive .
terraform init -backend=false && terraform validate

# Rebuild cohort: real provider plans in a temporary copy, never an apply
python3 scripts/tests/test-rebuild-cohort.py

# Locked apply against fake tools; needs PyYAML and the lock helper from ansible main
PYTHONPATH=<ansible checkout>/scripts python3 scripts/tests/test-maintenance-workflow.py

# Adoption gate on hand-built plan JSON
python3 scripts/tests/test-adoption-gate.py
```

A real plan needs the same environment as the plan step in `validate-and-plan.yml`:

```sh
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... AWS_ENDPOINT_URL=...   # the S3 backend
export PM_API_URL=... PM_API_TOKEN_ID=... PM_API_TOKEN_SECRET=...             # the Proxmox API token
export TF_VAR_ssh_pub_key="ssh-ed25519 ..."
export TF_VAR_base_vm_name="$(jq -er '[.builds[] | select(.name=="k3s")] | last | .custom_data.vm_name' packer-manifest.json)"
. scripts/bpg_env.sh                                                          # maps PM_* and the key onto bpg's PROXMOX_VE_*

terraform init
terraform plan
```

To change the cluster, open a pull request, read the plan comment for its head commit, tick a mode if the
change needs one, add the label `apply-approved`, and merge.

## Operations

- [Storage-safe maintenance](docs/storage-safe-maintenance.md): the maintenance lock, the `drained_nodes`
  hand-off, recovery after a failed run and the rule that a new control plane takes every worker. The CSI
  sections are history since the Proxmox CSI retirement (December 2026).
- [Security policy](SECURITY.md): how to report a vulnerability.

---

<p align="center">
  Part of <a href="https://github.com/Starktastic-Homelab"><b>Starktastic Homelab</b></a>:
  <a href="https://github.com/Starktastic-Homelab/packer">packer</a> ·
  <a href="https://github.com/Starktastic-Homelab/terraform">terraform</a> ·
  <a href="https://github.com/Starktastic-Homelab/ansible">ansible</a> ·
  <a href="https://github.com/Starktastic-Homelab/apps">apps</a><br>
  <sub>Product logos in the diagrams are trademarks of their owners and are used only to label the components.</sub>
</p>
