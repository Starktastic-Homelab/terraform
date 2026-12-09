# Adopt the live k3s VMs into bpg/proxmox (ADR 0017 D50, Task 5.13 PR A). PR B deletes this file.
import {
  to = module.master_nodes[0].proxmox_virtual_environment_vm.vm
  id = "pve/200"
}

import {
  to = module.worker_nodes[0].proxmox_virtual_environment_vm.vm
  id = "pve/201"
}

import {
  to = module.worker_nodes[1].proxmox_virtual_environment_vm.vm
  id = "pve/202"
}
