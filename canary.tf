# A never-started bpg clone in the full worker shape, read once by qm config (ADR 0017 D50(h), Task 5.13 Step 13);
# PR C deletes this file. Tag canary only, so ansible's groups and k3s_node_retirement skip it. It takes no
# control-plane incarnation: a master replace does not rebuild it (a new image or a rebuild_nonce bump does).
module "canary" {
  source = "./modules/vm"

  vm_id   = 299
  name    = "k3s-canary"
  started = false # also on_boot = false, so a host boot never starts it on a worker's GPU

  target_node   = var.proxmox_target_node
  template_vmid = var.k3s_template_vmid
  template_name = var.base_vm_name
  rebuild_nonce = var.rebuild_nonce

  cores          = var.worker_cores
  memory         = var.worker_memory
  network_queues = var.worker_cores

  ciuser = var.username
  keys   = var.ssh_pub_keys

  # The worker NIC set, one unused address on each subnet (checked free 2026-12-09).
  network_bridges = ["vmbr0", "vmbr1", "vmbr2"]
  ip_configs = [
    { address = "10.9.9.59/24", gateway = null },
    { address = "10.9.8.59/24", gateway = "10.9.8.1" },
    { address = "10.99.2.29/24", gateway = null },
  ]
  nameserver        = var.nameserver
  cloudinit_storage = var.cloudinit_storage
  os_storage        = var.os_storage
  os_disk_size      = var.os_disk_size

  pci_mapping = "k3s-worker-gpus"

  tags = ["canary"]
}
