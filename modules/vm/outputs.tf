output "vm_id" {
  description = "The VM ID of the created virtual machine"
  value       = proxmox_virtual_environment_vm.vm.vm_id
}

output "name" {
  description = "The name of the created virtual machine"
  value       = proxmox_virtual_environment_vm.vm.name
}

output "target_node" {
  description = "The Proxmox node where the VM was created"
  value       = proxmox_virtual_environment_vm.vm.node_name
}

output "incarnation" {
  description = "The VM's first MAC: PVE picks a new one on every clone, so it changes on recreation even when the VMID is reused"
  value       = proxmox_virtual_environment_vm.vm.network_device[0].mac_address
}
