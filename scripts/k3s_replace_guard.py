#!/usr/bin/env python3
"""Find k3s VM replaces, which maintenance_apply.py runs in drain mode even from a normal-mode apply (D41).

Normal mode hard-stops the old VM, and after Retirement retained volumes are always staged on a worker
(ADR 0017): a hard stop skips their clean NodeUnstage, and Node retirement does not drain. So a plan that
replaces a k3s VM cordons and drains every node first. Destroy mode never drains and is unchanged.

Usage: python3 k3s_replace_guard.py < plan.json   (report only, exit 0)
"""
import json
import sys

K3S_PREFIXES = ('module.master_nodes[', 'module.worker_nodes[')


def k3s_replacements(plan):
    """Addresses of k3s proxmox_virtual_environment_vm changes that both delete and create (either order)."""
    return [c['address'] for c in plan.get('resource_changes', [])
            if c.get('type') == 'proxmox_virtual_environment_vm' and {'delete', 'create'} <= set(c['change']['actions'])
            and c['address'].startswith(K3S_PREFIXES)]


if __name__ == '__main__':
    hits = k3s_replacements(json.load(sys.stdin))
    print(('NOTICE: this plan replaces k3s VMs (%s), so apply drains every node first (D41).' % ', '.join(hits))
          if hits else 'No k3s VM replaces.')
