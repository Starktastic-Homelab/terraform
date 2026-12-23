#!/usr/bin/env python3
"""Refuse a saved plan that was not made against the current state. Takes no lock and changes nothing."""
import json
from pathlib import Path
import subprocess
import sys
import zipfile

ROOTS = ('.', 'storage')


def stale(root):
    """The reason this root's saved plan must not be applied, or None. Neither state is printed: both may hold secrets."""
    try:
        subprocess.run(['terraform', 'init', '-input=false'], check=True, cwd=root)
        with zipfile.ZipFile(Path(root) / 'plan.tfplan') as archive:
            planned = json.loads(archive.read('tfstate'))
        current = json.loads(subprocess.run(['terraform', 'state', 'pull'], check=True, text=True,
                                            capture_output=True, cwd=root).stdout)
        if (planned['lineage'], planned['serial']) != (current['lineage'], current['serial']):
            return 'saved plan is stale'
    except Exception as error:  # the type only: a message could quote the state
        return 'saved plan could not be compared with the current state (%s)' % type(error).__name__


def main(every=False):
    codes = {}
    for root in ROOTS:
        try:
            codes[root] = (Path(root) / 'plan.exitcode').read_text().strip()
        except OSError:
            pass  # no saved plan in this root: maintenance_apply.py refuses that before its lock
    if all(codes.get(root) == '2' for root in ROOTS):
        raise SystemExit('Refusing apply: the saved plans change both roots; a PR changes one root (D25)')
    for root, code in codes.items():
        reason = stale(root) if every or code == '2' else None
        if reason:
            raise SystemExit('Refusing apply: %s (root %s); nothing was changed and no lock was taken' % (reason, root))


if __name__ == '__main__':
    main(every=sys.argv[1:] == ['--all'])
