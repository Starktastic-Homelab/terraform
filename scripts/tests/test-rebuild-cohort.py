#!/usr/bin/env python3
"""Real provider planning of the k3s root on bpg/proxmox, synthetic local state, closed endpoint; never apply.

Terraform provider mocks omit SDK ForceNew planning, so this test uses the pinned provider with refresh off in a
temporary copy (tf_offline.py). Production backend/provider configuration and state are never used.

The VM state is seeded from fixtures/k3s-bpg-import-state.json (what bpg import + Read wrote for VMs 200-202 in
PR A, terraform#267, derived from the live capture and bpg source, never from this module), so a module that does not
mirror the live VMs shows up as a planned change. The post-adoption state (what PR A's apply wrote: the adopted VMs
plus their generations) is built from a plan of that seed.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tf_offline import ENV, TERRAFORM, prepare  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SEED = json.loads((Path(__file__).resolve().parent / 'fixtures/k3s-bpg-import-state.json').read_text())['rows']
VM_TYPE = 'proxmox_virtual_environment_vm'
MASTER = 'module.master_nodes[0].%s.vm' % VM_TYPE
WORKERS = ['module.worker_nodes[%d].%s.vm' % (i, VM_TYPE) for i in range(2)]
NODES = [MASTER, *WORKERS]
VMIDS = {MASTER: 200, WORKERS[0]: 201, WORKERS[1]: 202}
MODULE = {node: node.rsplit('.', 2)[0] for node in NODES}
GENERATION = {node: MODULE[node] + '.terraform_data.generation' for node in NODES}
BPG_PROVIDER = 'provider["registry.terraform.io/bpg/proxmox"]'
DATA_PROVIDER = 'provider["terraform.io/builtin/terraform"]'
NEW_IMAGE = '-var=base_vm_name=new-template'
NEW_MAC = 'BC:24:11:00:00:02'
FLAG_OFF = '-var=rebuild_workers_with_control_plane=false'
INDEX0 = dict(type='index', value=dict(value=0, type='number'))
PASSWORD = [dict(type='get_attr', value='initialization'), INDEX0, dict(type='get_attr', value='user_account'), INDEX0,
            dict(type='get_attr', value='password')]


def run(root, *args, success=True):
    result = subprocess.run([TERRAFORM, '-chdir=' + str(root), *args], env=ENV,
                            capture_output=True, text=True, timeout=300)
    if success and result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result


def seeded_attributes(vmid):
    """Nested state attributes from the seed rows (paths like initialization[0].ip_config[1].ipv4[0].address)."""
    attributes = {}
    for row in (r for r in SEED if r['vm'] == 'vm%d' % vmid):
        tokens = re.findall(r'([a-z0-9_]+)(?:\[(\d+)\])?', row['path'])
        current = attributes
        for position, (name, index) in enumerate(tokens):
            if not index:
                assert position == len(tokens) - 1, row['path']
                current[name] = json.loads(row['value'])
                continue
            items = current.setdefault(name, [])
            while len(items) <= int(index):
                items.append({})
            current = items[int(index)]
    assert attributes, 'no seed rows for VM %d' % vmid
    return attributes


def resource(address, provider, attributes, schema_version, sensitive=()):
    module, kind, name = address.rsplit('.', 2)
    return dict(module=module, mode='managed', type=kind, name=name, provider=provider,
                instances=[dict(schema_version=schema_version, attributes=attributes,
                                sensitive_attributes=[list(path) for path in sensitive])])


def sensitive_paths(tree, path=()):
    """State sensitive_attributes paths from a plan's after_sensitive tree, as an apply records them."""
    if tree is True:
        return [list(path)]
    steps = (tree.items() if isinstance(tree, dict) else enumerate(tree) if isinstance(tree, list) else ())
    return [found for key, value in steps for found in sensitive_paths(value, path + (
        dict(type='get_attr', value=key) if isinstance(key, str) else dict(type='index', value=dict(value=key, type='number')),))]


def find(state, address):
    return next(r['instances'][0]['attributes'] for r in state['resources']
                if r['module'] + '.' + r['type'] + '.' + r['name'] == address)


def actions(document):
    return {r['address']: r['change']['actions'] for r in document['resource_changes']}


def change(document, address):
    return next(r['change'] for r in document['resource_changes'] if r['address'] == address)


def module_declares_bpg_vm():
    text = '\n'.join(p.read_text() for p in (ROOT / 'modules/vm').glob('*.tf'))
    return re.search(r'^\s*resource\s+"%s"\s+"vm"' % VM_TYPE, text, re.M) is not None


class Cohort(unittest.TestCase):
    root = None

    def setUp(self):
        # Each case fails for the reason that matters, before any terraform run against a module without the bpg VM.
        self.assertTrue(module_declares_bpg_vm(),
                        'modules/vm declares no resource "%s" "vm": the k3s root is not on bpg' % VM_TYPE)
        if Cohort.root is None:
            Cohort.setup_root()

    @classmethod
    def setup_root(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='terraform-cohort-')
        root = Path(cls.tmp.name)
        prepare(ROOT, root, os.environ.get('COHORT_PLUGIN_DIR'))
        # The real tfvars, so the seeded live state is compared with the production configuration.
        shutil.copy(ROOT / 'terraform.tfvars', root / 'terraform.tfvars')
        builds = json.loads((ROOT / 'packer-manifest.json').read_text())['builds']
        keys = seeded_attributes(200)['initialization'][0]['user_account'][0]['keys']
        (root / 'fixture.auto.tfvars.json').write_text(json.dumps(dict(
            base_vm_name=[b for b in builds if b['name'] == 'k3s'][-1]['custom_data']['vm_name'], ssh_pub_keys=keys)))
        schemas = json.loads(run(root, 'providers', 'schema', '-json').stdout)['provider_schemas']
        cls.version = schemas['registry.terraform.io/bpg/proxmox']['resource_schemas'][VM_TYPE]['version']
        cls.state_file = root / 'terraform.tfstate'
        Cohort.root = root

    @classmethod
    def tearDownClass(cls):
        if Cohort.root is not None:
            cls.tmp.cleanup()
            Cohort.root = None

    def plan(self, state, *args):
        self.state_file.write_text(json.dumps(state))
        stdout = run(self.root, 'plan', '-refresh=false', '-input=false', '-no-color', '-out=case.tfplan', *args).stdout
        self.summary = next((line for line in stdout.splitlines() if line.startswith(('Plan:', 'No changes.'))), None)
        return json.loads(run(self.root, 'show', '-json', 'case.tfplan').stdout)

    def seed_state(self, disk_size=None):
        """The three bpg VMs as import wrote them; no terraform_data."""
        resources = []
        for node in NODES:
            attributes = seeded_attributes(VMIDS[node])
            if disk_size is not None and node == MASTER:
                attributes['disk'][0]['size'] = disk_size
            resources.append(resource(node, BPG_PROVIDER, attributes, self.version, [PASSWORD]))
        return dict(version=4, serial=1, lineage=str(uuid.uuid4()), outputs={}, resources=resources)

    def post_adoption_state(self, *args):
        """State after PR A's apply: the adopted VMs as planned, the created generations."""
        state = self.seed_state()
        document = self.plan(state, *args)
        for node in NODES:
            planned = change(document, node)
            find(state, node).update(planned['after'])
            next(r for r in state['resources'] if r['module'] == MODULE[node])['instances'][0]['sensitive_attributes'] = \
                sensitive_paths(planned['after_sensitive'])
            state['resources'].append(resource(GENERATION[node], DATA_PROVIDER,
                                               dict(id=str(uuid.uuid4()), triggers_replace=None), 0))
            self.set_generation(state, document, node)
        return state

    def set_generation(self, state, document, node):
        """Store the generation input a plan computed, as its apply would."""
        planned = change(document, GENERATION[node])
        self.assertFalse(planned['after_unknown'].get('input'), 'generation input unknown in this plan: ' + node)
        value = dict(value=planned['after']['input'], type='string')
        find(state, GENERATION[node]).update(input=value, output=value)

    def assert_vms(self, document, expected):
        self.assertEqual({node: actions(document).get(node) for node in NODES}, expected,
                         'all changes: %s' % actions(document))

    def test_module_mirrors_the_adopted_vms(self):
        # What PR A's import wrote plans only provider-only settings (U1: a generation create replaces nothing).
        from adoption_gate import ALLOWED_KEYS, adoption_violations, changed_keys
        document = self.plan(self.seed_state())
        got = actions(document)
        for node in NODES:
            self.assertIn(got.get(node), (['no-op'], ['update']), node)
            self.assertLessEqual(set(changed_keys(change(document, node))), ALLOWED_KEYS, node)
            self.assertEqual(got.get(GENERATION[node]), ['create'], node)
        self.assertEqual(len(got), 6, got)
        # No import block is left, so the gate passes every plan untouched (D50(j)).
        self.assertEqual(adoption_violations(document, str(self.root)), [])

    def test_seed_fixture_bites(self):
        from adoption_gate import changed_keys
        document = self.plan(self.seed_state(disk_size=95))
        self.assertIn('disk', changed_keys(change(document, MASTER)))

    def test_post_adoption_plan_is_empty(self):
        # The state PR A's apply wrote plus this config: nothing to do, and no gate or guard objects.
        from adoption_gate import adoption_violations
        from k3s_replace_guard import k3s_replacements
        document = self.plan(self.post_adoption_state())
        self.assertEqual(actions(document), {a: ['no-op'] for node in NODES for a in (node, GENERATION[node])})
        # No resource line at all: the seeded state has no root outputs, so only output changes print.
        self.assertIsNone(self.summary)
        self.assertEqual(adoption_violations(document, str(self.root)), [])
        self.assertEqual(k3s_replacements(document), [])

    def test_workers_follow_the_master_in_the_apply_graph(self):
        # terraform graph -plan: "a" -> "b" means a waits for b. Creates are ordered by the config (depends_on); destroys
        # by the dependencies an apply stored, which this refresh-off harness must seed (a real plan merges the config's).
        state = self.post_adoption_state()
        for item in state['resources']:
            if item['module'].startswith('module.worker_nodes'):
                item['instances'][0]['dependencies'] = ['module.master_nodes.%s.vm' % VM_TYPE,
                                                        'module.master_nodes.terraform_data.generation']
        self.plan(state, NEW_IMAGE)
        edges = {}
        for a, b in re.findall(r'"\[root\] ([^"]+)" -> "\[root\] ([^"]+)"', run(self.root, 'graph', '-plan=case.tfplan').stdout):
            edges.setdefault(a, set()).add(b)

        def waits_for(node, seen=None):
            seen = set() if seen is None else seen
            for target in edges.get(node, ()):
                if target not in seen:
                    seen.add(target)
                    waits_for(target, seen)
            return seen
        for worker in WORKERS:
            self.assertIn(MASTER, waits_for(worker), 'create order')
            self.assertIn(worker + ' (destroy)', waits_for(MASTER + ' (destroy)'), 'destroy order')

    def test_new_image_replaces_all(self):
        document = self.plan(self.post_adoption_state(), NEW_IMAGE)
        self.assert_vms(document, {node: ['delete', 'create'] for node in NODES})
        for node in NODES:
            # The replacement create comes from the unignored config (node_resource_abstract_instance.go:1219-1231).
            self.assertEqual(change(document, node)['after']['clone'][0]['vm_id'], 901, node)
            # Live ciupgrade: 0. Unset, bpg sends nothing on create and PVE upgrades on first boot (vm.go:3765-3771).
            self.assertIs(change(document, node)['after']['initialization'][0].get('upgrade'), False, node)

    def test_master_replace_replaces_workers(self):
        document = self.plan(self.post_adoption_state(), '-replace=' + MASTER)
        self.assert_vms(document, {node: ['delete', 'create'] for node in NODES})
        # U7: the new master's incarnation (its first MAC) is unknown until it exists.
        self.assertTrue(change(document, MASTER)['after_unknown']['network_device'][0].get('mac_address'))

    def test_interrupted_apply_retry_still_replaces_workers(self):
        state = self.post_adoption_state()
        find(state, MASTER)['network_device'][0]['mac_address'] = NEW_MAC  # the master was replaced, then the run stopped
        document = self.plan(state)
        self.assert_vms(document, {MASTER: ['no-op'], WORKERS[0]: ['delete', 'create'], WORKERS[1]: ['delete', 'create']})
        self.set_generation(state, document, WORKERS[0])  # then worker 0 was replaced too
        self.assert_vms(self.plan(state), {MASTER: ['no-op'], WORKERS[0]: ['no-op'], WORKERS[1]: ['delete', 'create']})

    def test_failed_destroy_retry_needs_nonce_bump(self):
        # D50(i): the generations moved to the new image, the destroys failed, the VMs are the old ones.
        state = self.post_adoption_state()
        self.set_generation(state, self.plan(state, NEW_IMAGE), MASTER)
        document = self.plan(state, NEW_IMAGE)  # the master keeps its MAC, so the worker inputs are known now
        for node in WORKERS:
            self.set_generation(state, document, node)
        self.assert_vms(self.plan(state, NEW_IMAGE), {node: ['no-op'] for node in NODES})  # the loss, asserted
        self.assert_vms(self.plan(state, NEW_IMAGE, '-var=rebuild_nonce=1'),
                        {node: ['delete', 'create'] for node in NODES})

    def test_no_rebuild_flag_keeps_workers(self):
        document = self.plan(self.post_adoption_state(FLAG_OFF), FLAG_OFF, '-replace=' + MASTER)
        self.assert_vms(document, {MASTER: ['delete', 'create'], WORKERS[0]: ['no-op'], WORKERS[1]: ['no-op']})


if __name__ == '__main__':
    unittest.main(verbosity=2)
