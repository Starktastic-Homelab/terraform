#!/usr/bin/env python3
"""Run one Terraform operation under the external runner's persistent lock."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import check_clone_source
from maintenance_lock import acquire, verify, release, advance
from adoption_gate import adoption_violations, import_blocks
from k3s_replace_guard import k3s_replacements, new_master_keeps_workers
from storage_delete_guard import cluster_refusal, disk_refusal, storage_deletes


def execute(mode, saved_plan, root=Path('/maintenance'), workdir=None):
    """root is the lock root; workdir is the Terraform root, which applies a saved plan in normal mode only."""
    if mode not in ('normal', 'drain', 'destroy'):
        raise ValueError('Unknown apply mode')
    if workdir and (mode != 'normal' or not saved_plan):
        raise ValueError('--chdir applies a saved plan in normal mode only')
    plans = Path(workdir or '.')
    changed = True
    if saved_plan and mode != 'destroy':
        try:
            code = (plans / 'plan.exitcode').read_text().strip()
            if code not in ('0', '2') or not (plans / 'plan.tfplan').is_file():
                raise ValueError()
        except (OSError, ValueError):
            raise ValueError('PR plan or its successful exit status is missing') from None
        changed = code == '2'
    if mode == 'destroy' and import_blocks('.'):
        # C1: after the destroy, a leftover import of pve/200 fails the recreate with the cluster gone and the lock held.
        raise SystemExit('Refusing destroy: leftover import blocks in the root; merge PR B first')
    owner = os.environ['MAINTENANCE_OWNER']
    nonce = acquire(root, 'terraform-' + (workdir + '-' if workdir else '') + mode, owner)
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        print('::add-mask::' + nonce, flush=True)

    def check_lock():
        verify(root, owner, nonce)

    def run(*args, capture=False):
        check_lock()
        return subprocess.run(list(args), check=True, text=True, capture_output=capture, cwd=workdir)

    drained_nodes = []
    plan = None
    if changed:
        run('terraform', 'init')
        if mode == 'destroy':
            # No saved plan here: the recreate clones the merged checkout's template, by the manifest name (I6).
            vmid = 'unknown'
            try:
                vmid = int(re.search(r'^k3s_template_vmid\s*=\s*(\d+)\s*$', Path('terraform.tfvars').read_text(), re.M)[1])
                name = os.environ['TF_VAR_base_vm_name']
                ok = bool(name) and check_clone_source.main(vmid, name=name) == 0
            except Exception:
                ok = False
            if not ok:
                release(root, owner, nonce)
                raise SystemExit(f'Refusing destroy: clone source {vmid} is missing, not a template, misnamed or unreadable,'
                                 ' or terraform.tfvars lacks k3s_template_vmid or TF_VAR_base_vm_name is unset')
        else:
            # Inspect exactly what will be applied, before any drain or mutation.
            if not saved_plan:
                run('terraform', 'plan', '-out=plan.tfplan')
            plan = json.loads(run('terraform', 'show', '-json', 'plan.tfplan', capture=True).stdout)
            try:
                gate = adoption_violations(plan, workdir or '.')
            except Exception as error:  # the type only: a message could quote the plan
                gate = ['plan unreadable (%s)' % type(error).__name__]
            if gate:
                release(root, owner, nonce)  # nothing has changed yet, so the refusal holds no lock
                raise SystemExit('Refusing apply: adoption gate: ' + '; '.join(gate))
            refusal = '' if workdir else new_master_keeps_workers(plan)
            if refusal:
                release(root, owner, nonce)  # nothing has changed yet, so the refusal holds no lock
                raise SystemExit('Refusing apply: ' + refusal)
            creates = [c for c in plan.get('resource_changes', []) if c.get('type') == 'proxmox_virtual_environment_vm'
                       and 'create' in c['change']['actions']]
            if creates and workdir is None:
                # k3s: every create clones the manifest's template; the clone grows virtio0, so no root-disk comparison.
                vmids = 'unknown'
                try:
                    vmids = sorted({int(c['change']['after']['clone'][0]['vm_id']) for c in creates})
                    name = plan['variables']['base_vm_name']['value']
                    ok = bool(name) and all(check_clone_source.main(v, name=name) == 0 for v in vmids)
                except Exception:
                    ok = False
                if not ok:
                    release(root, owner, nonce)
                    raise SystemExit('Refusing apply: clone source %s is missing, not a template, misnamed or unreadable,'
                                     ' or a create lacks its clone VMID or the plan its base_vm_name'
                                     % (', '.join(map(str, vmids)) if isinstance(vmids, list) else vmids))
            elif creates:
                create = creates[0]
                # From the saved plan, not the checkout: no HCL parser here, and the checkout commit is unverified.
                vmid = 'unknown'
                try:
                    vmid = int(plan['variables']['storage_template_vmid']['value'])
                    root_disk = next(((d['datastore_id'], d['size']) for d in (create['change'].get('after') or {}).get('disk') or []
                                      if d.get('interface') == 'virtio0'), None)
                    name = plan['variables']['storage_template_name']['value']
                    # No planned root disk or template name would skip that comparison, so it refuses (fail closed).
                    ok = root_disk is not None and bool(name) and check_clone_source.main(vmid, root_disk, name=name) == 0
                except Exception:
                    ok = False
                if not ok:
                    release(root, owner, nonce)
                    raise SystemExit(f'Refusing apply: clone source {vmid} is missing, not a template, misnamed or'
                                     ' unreadable, or the plan lacks its template VMID, template name or virtio0 root disk')
            if workdir and storage_deletes(plan):
                def kubectl(*args):
                    return json.loads(run('kubectl', *args, '-o', 'json', '--request-timeout=30s', capture=True).stdout)
                try:
                    refusal = disk_refusal(plan) or cluster_refusal(
                        kubectl, check_clone_source.get('cluster/resources?type=vm'))
                except Exception as error:  # the type only: a message could quote the plan
                    refusal = 'could not be checked (%s)' % type(error).__name__
                if refusal:
                    release(root, owner, nonce)  # nothing has changed yet, so the refusal holds no lock
                    raise SystemExit('Refusing apply: storage guard: ' + refusal)
            # shortcut: drains on any k3s replace without reading VolumeAttachments; after Retirement retained volumes are
            # always staged. Read node-manual VolumeAttachments if that ever stops holding.
            replaces = k3s_replacements(plan) if mode == 'normal' and not workdir else []
            if replaces:
                print('::notice::k3s VM replace: draining first (D41): ' + ', '.join(replaces), flush=True)
                mode = 'drain'  # the lock keeps its terraform-normal name
        if mode == 'drain':
            nodes = json.loads(run('kubectl', 'get', 'nodes', '-o', 'json', capture=True).stdout)['items']
            workers = []; masters = []
            for node in nodes:
                labels = node['metadata'].get('labels', {})
                group = masters if any(k in labels for k in ('node-role.kubernetes.io/master', 'node-role.kubernetes.io/control-plane')) else workers
                group.append(node['metadata']['name'])
                if not node.get('spec', {}).get('unschedulable', False):
                    drained_nodes.append(node['metadata']['name'])
            for name in workers + masters:
                run('kubectl', 'cordon', name)
            for name in workers + masters:
                run('kubectl', 'drain', name, '--ignore-daemonsets', '--delete-emptydir-data', '--disable-eviction', '--timeout=120s')
        advance(root, owner, nonce, 'acquired', 'applying')
        if mode == 'destroy':
            run('terraform', 'destroy', '-auto-approve')
        run('terraform', 'apply', '-auto-approve' if mode == 'destroy' else 'plan.tfplan')
        advance(root, owner, nonce, 'applying', 'recovering')
    release(root, owner, nonce)
    # Fresh guests do not run k3s yet. Ansible recovers scheduling after install.
    # Failed mutations retain ownership and never publish a success handoff.
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
            if workdir:
                stream.write('changed=' + str(changed).lower() + '\n')
            else:
                stream.write('has_changes=' + str(changed).lower() + '\n')
                stream.write('drained_nodes=' + json.dumps(drained_nodes, separators=(',', ':')) + '\n')
    return changed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', required=True, choices=['normal', 'drain', 'destroy'])
    parser.add_argument('--saved-plan', action='store_true')
    parser.add_argument('--chdir', help='Terraform root to apply its saved plan in (normal mode only; no dispatch outputs)')
    args = parser.parse_args()
    execute(args.mode, args.saved_plan, workdir=args.chdir)
