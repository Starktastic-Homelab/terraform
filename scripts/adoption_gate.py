#!/usr/bin/env python3
"""Allowlist gate for the k3s adoption plan (Task 5.13, D50, C1): telmate VMs forgotten, bpg VMs imported.

Adoption mode is on when any change carries `change.importing` or is a `proxmox_vm_qemu` forget. A forget of any
other type (a later `removed` block in either root) does not turn it on. Off, the plan passes untouched: every plan
after PR B deletes the import blocks. In adoption mode each change must be one of:
- `proxmox_vm_qemu` `['forget']`;
- `proxmox_virtual_environment_vm` `['no-op']` or `['update']` whose changed keys are a subset of ALLOWED_KEYS;
- `terraform_data` `generation` `['create']` or `['no-op']` (a retry lists already-created generations as no-op).
Anything else, and any action holding `delete`, is a violation.

Changed keys are the top-level keys whose `before` and `after` differ, plus every key in `after_unknown` whose
subtree holds `true`. Terraform writes known nested values there as `false`, `[]` or `{}`, so only a `true` means
the apply may still change the key.

Static rule: an `import` block in any root `*.tf` (comments stripped) or `*.tf.json` (top-level `import` key) while
the plan is not in adoption mode is a violation, so every plan between PR A and PR B is refused. Input that is not
plan JSON, a `--root` that is not a directory and a root `*.tf.json` that does not parse are violations (fail closed).

Output names addresses, action lists and keys only, never a value: plan JSON holds sensitive values in clear, and
the lines go to a public PR comment.

Usage: python3 adoption_gate.py --root <dir> < plan.json   (exit 1 on any violation)
"""
import argparse
import json
from pathlib import Path
import re
import sys

ALLOWED_KEYS = {'reboot_after_update', 'timeout_shutdown_vm', 'timeout_stop_vm', 'purge_on_destroy'}
VM = 'proxmox_virtual_environment_vm'
TELMATE = 'proxmox_vm_qemu'
# Strings first, so a `#`, `//` or `/*` inside a string literal is not taken for a comment.
# shortcut: heredocs are not parsed; an import-like line inside one counts as a block (fails closed).
TOKENS = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*|#[^\n]*', re.S)
IMPORT = re.compile(r'^\s*import\s*\{', re.M)


def import_blocks(root):
    """Root *.tf and *.tf.json files (not modules) holding an uncommented import block."""
    def strip(text):
        return TOKENS.sub(lambda m: m.group() if m.group().startswith('"') else '\n' * m.group().count('\n'), text)

    def has_import(path):
        if path.name.endswith('.tf'):
            return bool(IMPORT.search(strip(path.read_text())))
        try:
            body = json.loads(path.read_text())
        except ValueError:
            return True  # unreadable JSON counts as a block (fails closed)
        return not isinstance(body, dict) or 'import' in body
    return sorted(p.name for p in Path(root).iterdir() if p.name.endswith(('.tf', '.tf.json')) and has_import(p))


def unknown(value):
    return value is True or (isinstance(value, dict) and any(map(unknown, value.values()))) or \
        (isinstance(value, list) and any(map(unknown, value)))


def changed_keys(change):
    before, after = change.get('before') or {}, change.get('after') or {}
    keys = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    return keys | {k for k, v in (change.get('after_unknown') or {}).items() if unknown(v)}


def adoption_violations(plan, root):
    if not isinstance(plan, dict) or not ('format_version' in plan or 'resource_changes' in plan) \
            or not isinstance(plan.get('resource_changes', []), list):
        return ['input is not terraform plan JSON']
    changes = plan.get('resource_changes', [])
    adopting = any(c['change'].get('importing') is not None
                   or (c.get('type') == TELMATE and 'forget' in c['change']['actions']) for c in changes)
    if not adopting:
        if not Path(root).is_dir():
            return ['--root %s is not a directory, so its import blocks cannot be checked' % root]
        blocks = import_blocks(root)
        return ['leftover import blocks in %s: merge PR B first (C1)' % ', '.join(blocks)] if blocks else []
    found = []
    for c in changes:
        kind, actions = c.get('type'), c['change']['actions']
        keys = sorted(changed_keys(c['change'])) if kind == VM else []
        if kind == TELMATE and actions == ['forget']:
            continue
        if kind == VM and actions in (['no-op'], ['update']) and set(keys) <= ALLOWED_KEYS:
            continue
        if kind == 'terraform_data' and c.get('name') == 'generation' and actions in (['create'], ['no-op']):
            continue
        found.append('%s %s not allowed in an adoption plan' % (c.get('address'), actions)
                     + (' (changed keys: %s)' % ', '.join(keys) if keys else ''))
    return found


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', required=True, help='Terraform root whose *.tf and *.tf.json files are checked for import blocks')
    args = parser.parse_args()
    try:
        hits = adoption_violations(json.loads(sys.stdin.read()), args.root)
    except Exception as error:  # the type only: a message could quote the input
        hits = ['input is not terraform plan JSON (%s)' % type(error).__name__]
    print('\n'.join('ADOPTION GATE: ' + h for h in hits) if hits else 'Adoption gate: OK')
    sys.exit(1 if hits else 0)
