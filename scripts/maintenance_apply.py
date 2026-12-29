#!/usr/bin/env python3
"""Run one Terraform operation under the external runner's persistent lock."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
import check_clone_source
from maintenance_lock import acquire, verify, release, advance
from apply_preflight import joint
from adoption_gate import adoption_violations, import_blocks
from k3s_replace_guard import k3s_replacements, new_master_keeps_workers
from storage_delete_guard import cluster_refusal, disk_refusal, storage_deletes


DRAIN = ('--ignore-daemonsets', '--delete-emptydir-data', '--disable-eviction', '--timeout=120s')


def drain_order(nodes):
    """The worker names, the master names, and the names that are schedulable now."""
    workers = []; masters = []
    for node in nodes:
        labels = node['metadata'].get('labels', {})
        group = masters if any(k in labels for k in ('node-role.kubernetes.io/master', 'node-role.kubernetes.io/control-plane')) else workers
        group.append(node['metadata']['name'])
    return workers, masters, [n['metadata']['name'] for n in nodes if not n.get('spec', {}).get('unschedulable', False)]


def write_handoff(changed, drained_nodes):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
            stream.write('has_changes=' + str(changed).lower() + '\n')
            stream.write('drained_nodes=' + json.dumps(drained_nodes, separators=(',', ':')) + '\n')


def plan_refusal(plan, workdir):
    """Why this root's plan must not be applied ('' when it may be). Reads PVE, never the cluster."""
    try:
        gate = adoption_violations(plan, workdir or '.')
    except Exception as error:  # the type only: a message could quote the plan
        gate = ['plan unreadable (%s)' % type(error).__name__]
    if gate:
        return 'adoption gate: ' + '; '.join(gate)
    refusal = '' if workdir else new_master_keeps_workers(plan)
    if refusal:
        return refusal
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
            return ('clone source %s is missing, not a template, misnamed or unreadable,'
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
            return (f'clone source {vmid} is missing, not a template, misnamed or'
                    ' unreadable, or the plan lacks its template VMID, template name or virtio0 root disk')
    return ''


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
            refusal = plan_refusal(plan, workdir)
            if refusal:
                release(root, owner, nonce)  # nothing has changed yet, so the refusal holds no lock
                raise SystemExit('Refusing apply: ' + refusal)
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
            workers, masters, drained_nodes = drain_order(nodes)
            names = workers + masters
            for name in names:
                run('kubectl', 'cordon', name)
            for name in names:
                run('kubectl', 'drain', name, *DRAIN)
        advance(root, owner, nonce, 'acquired', 'applying')
        if mode == 'destroy':
            run('terraform', 'destroy', '-auto-approve')
        run('terraform', 'apply', '-auto-approve' if mode == 'destroy' else 'plan.tfplan')
        advance(root, owner, nonce, 'applying', 'recovering')
    release(root, owner, nonce)
    # Fresh guests do not run k3s yet. Ansible recovers scheduling after install.
    # Failed mutations retain ownership and never publish a success handoff.
    if not workdir:
        write_handoff(changed, drained_nodes)
    elif os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
            stream.write('changed=' + str(changed).lower() + '\n')
    return changed


def execute_joint(root=Path('/maintenance')):
    """Replace the storage VM and every k3s VM in one run, storage first, from the two saved plans (ADR 0017).

    Until the storage apply starts nothing is replaced, so every stop before it uncordons what this run cordoned and
    releases the lock. From then on a failure keeps the lock and publishes nothing.
    """
    for plans in (Path('.'), Path('storage')):
        try:
            ready = (plans / 'plan.exitcode').read_text().strip() == '2' and (plans / 'plan.tfplan').is_file()
        except OSError:
            ready = False
        if not ready:
            raise ValueError('PR plan or its successful exit status is missing, or a root has no changes')
    owner = os.environ['MAINTENANCE_OWNER']
    nonce = acquire(root, 'terraform-joint', owner)
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        print('::add-mask::' + nonce, flush=True)

    def run(*args, capture=False, workdir=None):
        verify(root, owner, nonce)
        return subprocess.run(list(args), check=True, text=True, capture_output=capture, cwd=workdir)

    def kubectl(*args):
        return json.loads(run('kubectl', *args, '-o', 'json', '--request-timeout=30s', capture=True).stdout)

    def refuse(reason):
        release(root, owner, nonce)
        raise SystemExit('Refusing apply: ' + reason)

    plans = {}
    try:
        for workdir in (None, 'storage'):
            run('terraform', 'init', workdir=workdir)
            plans[workdir] = json.loads(run('terraform', 'show', '-json', 'plan.tfplan', capture=True, workdir=workdir).stdout)
        refusal = ('' if joint(plans[None], plans['storage']) else 'the saved plans are not a joint rebuild') \
            or plan_refusal(plans[None], None) or plan_refusal(plans['storage'], 'storage') or disk_refusal(plans['storage'])
    except Exception as error:  # the type only: a message could quote the plan
        refusal = 'the saved plans could not be checked (%s)' % type(error).__name__
    if refusal:
        refuse(refusal)
    try:
        workers, masters, schedulable = drain_order(kubectl('get', 'nodes')['items'])
    except Exception as error:
        refuse('the nodes could not be read (%s)' % type(error).__name__)

    cordoned = []
    refusal = ''
    try:
        for name in schedulable:
            cordoned.append(name)  # first: a cordon that fails may still have reached the API
            run('kubectl', 'cordon', name)
    except subprocess.CalledProcessError:
        refusal = 'could not cordon ' + cordoned[-1]
    limit = None
    # The workers first, until every volume is detached: the CSI attacher that detaches them runs on the master.
    for group in (workers, masters):
        if refusal:
            break
        for name in group:
            try:
                run('kubectl', 'drain', name, *DRAIN)
            except subprocess.CalledProcessError:
                print('::warning::drain of %s failed; the volume check decides' % name, flush=True)
        limit = limit or time.monotonic() + 600  # one limit for both checks
        while True:
            verify(root, owner, nonce)  # outside the try: a lost lock stops the run at once
            try:
                refusal = cluster_refusal(kubectl, check_clone_source.get('cluster/resources?type=vm'))
            except Exception as error:
                refusal = 'could not be checked (%s)' % type(error).__name__
            refusal = refusal and 'storage guard: ' + refusal
            if not refusal or time.monotonic() >= limit:
                break
            print('Waiting for the drain: ' + refusal, flush=True)
            time.sleep(10)
    if refusal:
        stuck = []
        for name in cordoned:
            try:
                run('kubectl', 'uncordon', name)
            except subprocess.CalledProcessError:
                stuck.append(name)
        if stuck:
            raise RuntimeError('%s; nothing was replaced, but these nodes are still cordoned: %s; the lock stays held'
                               % (refusal, ', '.join(stuck)))
        refuse(refusal + '; nothing was replaced, nodes uncordoned')

    advance(root, owner, nonce, 'acquired', 'applying')
    run('terraform', 'apply', 'plan.tfplan', workdir='storage')
    advance(root, owner, nonce, 'applying', 'applying-k3s')
    run('terraform', 'apply', 'plan.tfplan')
    advance(root, owner, nonce, 'applying-k3s', 'recovering')
    release(root, owner, nonce)
    write_handoff(True, cordoned)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['normal', 'drain', 'destroy'])
    parser.add_argument('--saved-plan', action='store_true')
    parser.add_argument('--chdir', help='Terraform root to apply its saved plan in (normal mode only; no dispatch outputs)')
    parser.add_argument('--joint', action='store_true', help='Replace the storage VM and every k3s VM from both saved plans')
    args = parser.parse_args()
    if args.joint:
        if args.mode or args.chdir or not args.saved_plan:
            parser.error('--joint takes --saved-plan and nothing else')
        execute_joint()
        raise SystemExit
    if not args.mode:
        parser.error('--mode is required without --joint')
    execute(args.mode, args.saved_plan, workdir=args.chdir)
