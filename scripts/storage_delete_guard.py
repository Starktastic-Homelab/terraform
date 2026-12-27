#!/usr/bin/env python3
"""Refuse to delete the storage VM (a replace or a plain delete) while the k3s nodes can still write to it.

The destroy is a hard stop (storage/main.tf) and the storage step never drains, so the volumes must already be
detached (ADR 0017, Disposable). maintenance_apply.py asks this guard under the lock, right before the apply.
It only checks: it never cordons, drains or uncordons. It does not count iSCSI sessions on the storage VM; the drain
gate of the rebuild runbook does.

Reasons name nodes, VMs, volumes and disk interfaces only, never a plan value.

Usage: python3 storage_delete_guard.py < plan.json   (the disk check only; exit 1 on a refusal)
"""
import json
import re
import subprocess
import sys

VM = 'proxmox_virtual_environment_vm'
DRIVER = 'org.democratic-csi.node-manual'
ROOT_DISK = 'virtio0'


def storage_deletes(plan):
    """The change of every VM the storage root's plan deletes, whatever its address."""
    return [c['change'] for c in plan.get('resource_changes', [])
            if c.get('type') == VM and 'delete' in c['change']['actions']]


def disk_refusal(plan):
    """Why the plan is refused ('' when it is not): a data disk of the deleted VM is not in the new VM as it is now."""
    def disks(vm):
        # An unset string (file_id, import_from) is '' in the state and null in the plan: the same value.
        return {d['interface']: {k: None if v == '' else v for k, v in d.items()}
                for d in (vm or {}).get('disk') or [] if d['interface'] != ROOT_DISK}

    lost = set()
    for change in storage_deletes(plan):
        before, after = disks(change.get('before')), disks(change.get('after'))
        lost |= {interface for interface, disk in before.items() if after.get(interface) != disk}
    return 'the plan does not keep data disk %s as it is' % ', '.join(sorted(lost)) if lost else ''


def cluster_refusal(kubectl, vms):
    """Why the delete is refused ('' when it is not): something in the cluster may still write.

    kubectl(*args) returns parsed JSON; vms is Proxmox's cluster/resources?type=vm. A VM's name is its node's name.
    """
    k3s = [row for row in vms if 'k3s' in re.split('[;, ]', row.get('tags') or '') and row.get('template') != 1]
    if not k3s:
        return 'Proxmox lists no k3s VM, so nothing proves that they are off'
    running = {row['name'] for row in k3s if row.get('status') != 'stopped'}
    try:
        # Nodes first: once all are cordoned no new volume arrives, so the volume read after it stays true.
        nodes = {n['metadata']['name']: n for n in kubectl('get', 'nodes')['items']}
        attachments = [a['spec'] for a in kubectl('get', 'volumeattachments')['items'] if a['spec']['attacher'] == DRIVER]
    except subprocess.CalledProcessError:
        nodes = {}
    if not nodes:
        # No answer does not mean no writer: workers write on without a control plane. Only powered-off VMs prove it.
        return ('the cluster does not answer and these k3s VMs are not stopped: ' + ', '.join(sorted(running))
                if running else '')
    schedulable = sorted(name for name, n in nodes.items() if not n.get('spec', {}).get('unschedulable', False))
    if schedulable:
        return 'nodes not cordoned: ' + ', '.join(schedulable)
    if running - set(nodes):
        return 'running k3s VMs that are not nodes: ' + ', '.join(sorted(running - set(nodes)))
    # A hung node can be force-detached: no attachment is left, but it may still write over its iSCSI session.
    ready = {name for name, n in nodes.items() for c in n.get('status', {}).get('conditions', [])
             if c['type'] == 'Ready' and c['status'] == 'True'}
    if running - ready:
        return 'nodes of running k3s VMs that are not Ready: ' + ', '.join(sorted(running - ready))
    if attachments:
        return 'volumes still attached: ' + ', '.join(sorted(
            '%s on %s' % (a['source'].get('persistentVolumeName'), a['nodeName']) for a in attachments))
    return ''


if __name__ == '__main__':
    plan = json.load(sys.stdin)
    refusal = disk_refusal(plan)
    if refusal:
        print('REFUSED: ' + refusal)
        sys.exit(1)
    print('NOTICE: this plan deletes the storage VM; apply refuses unless every node is cordoned and no volume is attached.'
          if storage_deletes(plan) else 'No storage VM delete.')
