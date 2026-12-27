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
