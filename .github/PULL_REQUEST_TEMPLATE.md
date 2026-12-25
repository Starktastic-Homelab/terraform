## Pre-apply actions

> [!WARNING]
> Selecting a destructive action requires checking the confirmation box.
> Drain and destroy are mutually exclusive.

- [ ] Drain cluster nodes before apply

A plan that replaces a k3s VM drains every node first even when the drain box is not ticked (D41).

- [ ] Destroy and recreate infrastructure before apply
- [ ] I confirm the destructive action selected above

Merging needs the label `apply-approved` (check `Apply gate`). Set it last, after reading the plan comment of the
head commit. Packer's manifest pull request passes without it.
