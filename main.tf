locals {
  network_bridges = [for nic in var.network_interfaces : nic.bridge]

  subnet_masks = [for nic in var.network_interfaces : split("/", nic.base_cidr)[1]]

  master_ip_configs = [
    for idx in range(var.master_count) : [
      for i, nic in var.network_interfaces : {
        address = "${cidrhost(nic.base_cidr, nic.start_offset + idx)}/${local.subnet_masks[i]}"
        gateway = nic.gateway
      }
    ]
  ]

  worker_ip_configs = [
    for idx in range(var.worker_count) : [
      for i, nic in var.network_interfaces : {
        address = "${cidrhost(nic.base_cidr, nic.start_offset + idx + var.master_count)}/${local.subnet_masks[i]}"
        gateway = nic.gateway
      }
    ]
  ]
}

module "master_nodes" {
  source = "./modules/vm"
  count  = var.master_count

  vm_id = var.start_vm_id + count.index
  name  = "${var.name_prefix}-master-${format("%02d", count.index + 1)}"

  target_node   = var.proxmox_target_node
  template_vmid = var.k3s_template_vmid
  template_name = var.base_vm_name
  rebuild_nonce = var.rebuild_nonce

  cores  = var.master_cores
  memory = var.master_memory

  ciuser = var.username
  keys   = var.ssh_pub_keys

  network_bridges   = local.network_bridges
  ip_configs        = local.master_ip_configs[count.index]
  nameserver        = var.nameserver
  cloudinit_storage = var.cloudinit_storage
  os_storage        = var.os_storage
  os_disk_size      = var.os_disk_size

  tags = ["k3s", "master"]
}

module "worker_nodes" {
  # Order only: the workers are destroyed before the control plane and created after it (Step 15).
  depends_on = [module.master_nodes]

  # Persist the control-plane incarnation in each worker's own generation, so a mismatch remains after an
  # interrupted apply. one(...).incarnation fails the plan unless there is exactly one control-plane VM.
  control_plane_incarnation = var.rebuild_workers_with_control_plane ? one(module.master_nodes).incarnation : null

  source = "./modules/vm"
  count  = var.worker_count

  vm_id = var.start_vm_id + var.master_count + count.index
  name  = "${var.name_prefix}-worker-${format("%02d", count.index + 1)}"

  target_node   = var.proxmox_target_node
  template_vmid = var.k3s_template_vmid
  template_name = var.base_vm_name
  rebuild_nonce = var.rebuild_nonce

  cores  = var.worker_cores
  memory = var.worker_memory

  # One virtio queue per vCPU on every NIC, so receive work is not pinned to one guest CPU.
  network_queues = var.worker_cores

  ciuser = var.username
  keys   = var.ssh_pub_keys

  # The storage NIC goes last, so ipconfig0 stays Ansible's address; its subnet is never routed (no gateway).
  network_bridges = concat(local.network_bridges, var.storage_nic == null ? [] : [var.storage_nic.bridge])
  ip_configs = concat(local.worker_ip_configs[count.index], var.storage_nic == null ? [] : [{
    address = "${cidrhost(var.storage_nic.base_cidr, var.storage_nic.start_offset + count.index)}/${split("/", var.storage_nic.base_cidr)[1]}"
    gateway = null
  }])
  nameserver        = var.nameserver
  cloudinit_storage = var.cloudinit_storage
  os_storage        = var.os_storage
  os_disk_size      = var.os_disk_size

  pci_mapping = "k3s-worker-gpus"

  tags = ["k3s", "worker"]
}
