#!/usr/bin/env python3
"""scripts/adoption_gate.py on hand-built `terraform show -json` plans (Task 5.13, D50, C1)."""
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
VM_TYPE = 'proxmox_virtual_environment_vm'
NODES = ['module.master_nodes[0]', 'module.worker_nodes[0]', 'module.worker_nodes[1]']
IMPORTS = '\n'.join('import {\n  to = %s.%s.vm\n  id = "pve/%d"\n}' % (m, VM_TYPE, 200 + i) for i, m in enumerate(NODES))
SENTINEL = 'SENTINEL-VALUE'


def violations(plan, root):
    # Imported here, not at the top: a missing module fails each case on its own.
    return importlib.import_module('adoption_gate').adoption_violations(plan, str(root))


def vm(module, actions, before=None, after=None, after_unknown=None, importing=True):
    before = {'name': 'kube', 'reboot_after_update': True, 'timeout_shutdown_vm': 1800, 'timeout_stop_vm': 300,
              'purge_on_destroy': True, 'disk': [{'interface': 'virtio0', 'size': 96}], 'tags': ['k3s', 'master'],
              'initialization': [{'dns': [{'servers': ['10.9.9.1']}]}], **(before or {})}
    change = {'actions': actions, 'before': before, 'after': {**before, **(after or {})},
              'after_unknown': after_unknown or {}, 'after_sensitive': {}, 'before_sensitive': {}}
    if importing:
        change['importing'] = {'id': 'pve/200'}
    return {'address': module + '.' + VM_TYPE + '.vm', 'module_address': module, 'type': VM_TYPE, 'name': 'vm',
            'change': change}


def forget(module, kind='proxmox_vm_qemu'):
    return {'address': module + '.' + kind + '.vm', 'module_address': module, 'type': kind, 'name': 'vm',
            'change': {'actions': ['forget'], 'before': {'id': 'pve/qemu/200'}, 'after': None, 'after_unknown': {}}}


def generation(module, actions=('create',)):
    return {'address': module + '.terraform_data.generation', 'module_address': module, 'type': 'terraform_data',
            'name': 'generation', 'change': {'actions': list(actions), 'before': None,
                                             'after': {'input': '["packer-k3s",null,0]'}, 'after_unknown': {'id': True}}}


def adoption(**vm_change):
    """PR A's plan: three imports with only provider-only keys changing, three forgets, three generation creates."""
    update = dict(after={'reboot_after_update': False, 'timeout_shutdown_vm': 240, 'timeout_stop_vm': 600},
                  # Known nested values show as false/empty in after_unknown; only true is unknown.
                  after_unknown={'disk': [{'speed': []}], 'tags': [False, False], 'network_device': [{}, {}]})
    changes = []
    for i, module in enumerate(NODES):
        changes += [vm(module, ['update'] if i else ['no-op'], **(update if i else {})), forget(module), generation(module)]
    if vm_change:
        changes[0] = vm(NODES[0], ['update'], **vm_change)
    return {'format_version': '1.2', 'resource_changes': changes}


def replace_plan():
    """A later packer PR: no import, no forget."""
    return {'format_version': '1.2', 'resource_changes': [
        vm(m, ['delete', 'create'], importing=False) for m in NODES] + [generation(m, ['update']) for m in NODES]}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bare = Path(tmp.name) / 'bare'
        self.imports = Path(tmp.name) / 'imports'
        for root in (self.bare, self.imports):
            (root / 'modules/vm').mkdir(parents=True)
            (root / 'main.tf').write_text('module "master_nodes" {\n  source = "./modules/vm"\n}\n')
        (self.imports / 'imports.tf').write_text(IMPORTS + '\n')

    def cli(self, plan, root):
        text = plan if isinstance(plan, str) else json.dumps(plan)
        return subprocess.run([sys.executable, '-I', str(SCRIPTS / 'adoption_gate.py'), '--root', str(root)],
                              input=text, text=True, capture_output=True)

    def assert_passes(self, plan, root):
        self.assertEqual(violations(plan, root), [])
        result = self.cli(plan, root)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'Adoption gate: OK'), result.stderr)

    def assert_fails(self, plan, root, *names):
        found = violations(plan, root)
        self.assertTrue(found)
        for name in names:
            self.assertTrue(any(name in v for v in found), (name, found))
        result = self.cli(plan, root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertTrue(lines and all(line.startswith('ADOPTION GATE:') for line in lines), result.stdout)
        for name in names:
            self.assertIn(name, result.stdout)
        return result


class AllowlistTests(Base):
    def test_allowlisted_adoption_passes(self):
        self.assert_passes(adoption(), self.imports)

    def test_purge_on_destroy_is_allowlisted(self):
        self.assert_passes(adoption(after={'purge_on_destroy': False}), self.imports)

    def test_initialization_change_fails(self):
        self.assert_fails(adoption(after={'initialization': [{'dns': [{'servers': ['1.1.1.1']}]}]}),
                          self.imports, NODES[0], 'initialization')

    def test_disk_change_fails(self):
        self.assert_fails(adoption(after={'disk': [{'interface': 'virtio0', 'size': 95}]}), self.imports,
                          NODES[0], 'disk')

    def test_after_unknown_key_fails(self):
        # Equal before and after, but planned unknown: the apply may still change it.
        self.assert_fails(adoption(after_unknown={'network_device': [{'mac_address': True}]}), self.imports,
                          NODES[0], 'network_device')

    def test_delete_fails(self):
        plan = adoption()
        plan['resource_changes'][0] = vm(NODES[0], ['delete', 'create'])
        self.assert_fails(plan, self.imports, NODES[0], 'delete')
        plan['resource_changes'][0] = vm(NODES[0], ['delete'])
        self.assert_fails(plan, self.imports, NODES[0], 'delete')

    def test_extra_resource_fails(self):
        for extra in [{'address': 'null_resource.x', 'type': 'null_resource', 'name': 'x',
                       'change': {'actions': ['create'], 'before': None, 'after': {}, 'after_unknown': {}}},
                      vm('module.canary', ['create'], importing=False),
                      generation(NODES[0], ['update'])]:
            with self.subTest(extra=extra['address'], actions=extra['change']['actions']):
                plan = adoption()
                plan['resource_changes'].append(extra)
                self.assert_fails(plan, self.imports, extra['address'])

    def test_forget_of_another_vm_type_fails_in_adoption_mode(self):
        plan = adoption()
        plan['resource_changes'].append(forget('module.x', 'terraform_data'))
        self.assert_fails(plan, self.imports, 'module.x.terraform_data.vm')

    def test_values_never_printed(self):
        # Plan JSON carries sensitive values in clear beside after_sensitive, and the lines go to a public comment.
        # The sentinel sits in a marked key on both sides (before_sensitive, after_sensitive) and in an unmarked
        # changed key (description): no mark may be what keeps a value out of the lines.
        plan = adoption(before={'initialization': [{'user_account': [{'password': SENTINEL + '-before'}]}]},
                        after={'initialization': [{'user_account': [{'password': SENTINEL}]}],
                               'description': SENTINEL})
        marked = {'initialization': [{'user_account': [{'password': True}]}]}
        plan['resource_changes'][0]['change'].update(after_sensitive=marked, before_sensitive=marked)
        found = violations(plan, self.imports)
        self.assertTrue(found)
        self.assertNotIn(SENTINEL, '\n'.join(found))
        result = self.assert_fails(plan, self.imports, 'initialization', 'description')
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)


class ModeTests(Base):
    def test_no_import_no_forget_passes_untouched(self):
        self.assert_passes(replace_plan(), self.bare)

    def test_leftover_import_blocks_fail(self):
        # C1: after PR A every plan is refused until PR B deletes the import blocks.
        self.assert_fails(replace_plan(), self.imports, 'leftover import blocks', 'PR B')
        self.assert_fails({'format_version': '1.2', 'resource_changes': []}, self.imports, 'leftover import blocks')

    def test_import_block_in_any_root_tf_counts(self):
        (self.bare / 'imports.tf').write_text('# none here\n')
        (self.bare / 'other.tf').write_text(IMPORTS + '\n')
        self.assert_fails(replace_plan(), self.bare, 'leftover import blocks')

    def test_import_block_in_a_tf_json_file_counts(self):
        (self.bare / 'imports.tf.json').write_text(json.dumps({'import': [{'to': 'x.y', 'id': 'pve/1'}]}))
        self.assert_fails(replace_plan(), self.bare, 'leftover import blocks', 'imports.tf.json')
        (self.bare / 'imports.tf.json').write_text(json.dumps({'resource': {}}))
        self.assert_passes(replace_plan(), self.bare)

    def test_missing_or_unreadable_root_fails_closed(self):
        self.assert_fails(replace_plan(), self.bare / 'nowhere', 'root')
        (self.bare / 'broken.tf.json').write_text('{not json')
        self.assert_fails(replace_plan(), self.bare, 'broken.tf.json')

    def test_importing_plan_with_import_blocks_passes(self):
        plan = adoption()
        for change in plan['resource_changes']:
            if change['type'] == VM_TYPE:
                self.assertIn('importing', change['change'])
        self.assert_passes(plan, self.imports)

    def test_forget_only_plan_with_import_blocks_passes(self):
        # Step 10 retry: the imports went through, one telmate forget did not. A real plan also lists every
        # unchanged resource as no-op: the adopted VMs (no importing any more) and their created generations.
        unchanged = [vm(m, ['no-op'], importing=False) for m in NODES] + [generation(m, ['no-op']) for m in NODES]
        self.assert_passes({'format_version': '1.2', 'resource_changes': [forget(NODES[1])]}, self.imports)
        self.assert_passes({'format_version': '1.2', 'resource_changes': unchanged + [forget(NODES[1])]}, self.imports)

    def test_one_vm_import_retry_passes(self):
        # Step 10 retry: one import failed after its telmate forget; the other two are adopted and unchanged.
        changes = [vm(NODES[0], ['update'], after={'timeout_stop_vm': 600}), generation(NODES[0])]
        changes += [vm(m, ['no-op'], importing=False) for m in NODES[1:]] + [generation(m, ['no-op']) for m in NODES[1:]]
        self.assert_passes({'format_version': '1.2', 'resource_changes': changes}, self.imports)

    def test_commented_import_is_no_import_block(self):
        for name, text in [('hash', '\n'.join('# ' + line for line in IMPORTS.splitlines())),
                           ('slashes', '\n'.join('// ' + line for line in IMPORTS.splitlines())),
                           ('block', '/*\n' + IMPORTS + '\n*/'),
                           ('inline block', '/* import {\n  to = x.y\n  id = "pve/1"\n} */')]:
            with self.subTest(name):
                (self.bare / 'imports.tf').write_text(text + '\n')
                self.assert_passes(replace_plan(), self.bare)

    def test_forget_of_other_type_leaves_adoption_mode_off(self):
        plan = replace_plan()
        plan['resource_changes'].append(forget('module.x', 'terraform_data'))
        self.assert_passes(plan, self.bare)

    def test_empty_or_non_plan_input_fails_closed(self):
        for text in ['', 'not json', '[]']:
            with self.subTest(text=text):
                result = self.cli(text, self.bare)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertTrue(result.stdout.startswith('ADOPTION GATE:'), result.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
