#!/usr/bin/env python3
"""Find k3s VM replaces, which maintenance_apply.py runs in drain mode even from a normal-mode apply (D41).

The destroy of a replace is a guest shutdown, which PVE turns into a forced stop after 240 s (modules/vm/main.tf),
and after Retirement retained volumes are always staged on a worker (ADR 0017). Node retirement does not drain.
So a plan that replaces a k3s VM cordons and drains every node first: every retained volume is unstaged before
any mutation (nothing is mounted if the forced stop hits), a drain that fails stops the run before any destroy,
and the drained_nodes list is what makes ansible wait for Ready nodes and uncordon them. Destroy mode never
drains and is unchanged.

A created control-plane VM is a new cluster, and nothing joins a kept worker to it. So a plan that creates a
master_nodes VM (a create or a replace) must also create every worker VM it does not delete.

Usage: python3 k3s_replace_guard.py < plan.json   (exit 1 on a refusal)
"""
import json
import sys

K3S_PREFIXES = ('module.master_nodes[', 'module.worker_nodes[')


def k3s_replacements(plan):
    """Addresses of k3s proxmox_virtual_environment_vm changes that both delete and create (either order)."""
    return [c['address'] for c in plan.get('resource_changes', [])
            if c.get('type') == 'proxmox_virtual_environment_vm' and {'delete', 'create'} <= set(c['change']['actions'])
            and c['address'].startswith(K3S_PREFIXES)]


def new_master_keeps_workers(plan):
    """Why the plan is refused ('' when it is not): it creates a control-plane VM and keeps a worker VM."""
    vms = {c['address']: set(c['change']['actions']) for c in plan.get('resource_changes', [])
           if c.get('type') == 'proxmox_virtual_environment_vm' and c['address'].startswith(K3S_PREFIXES)}
    masters = [a for a, actions in vms.items() if a.startswith(K3S_PREFIXES[0]) and 'create' in actions]
    kept = [a for a, actions in vms.items() if a.startswith(K3S_PREFIXES[1]) and 'create' not in actions and actions != {'delete'}]
    if not (masters and kept):
        return ''
    return ('this plan creates a control-plane VM (%s) and keeps worker VMs (%s); a new control plane is a new cluster,'
            ' so replace every k3s VM together (bump rebuild_nonce)' % (', '.join(masters), ', '.join(kept)))


if __name__ == '__main__':
    plan = json.load(sys.stdin)
    hits = k3s_replacements(plan)
    print(('NOTICE: this plan replaces k3s VMs (%s), so apply drains every node first (D41).' % ', '.join(hits))
          if hits else 'No k3s VM replaces.')
    refusal = new_master_keeps_workers(plan)
    if refusal:
        print('REFUSED: ' + refusal)
        sys.exit(1)
