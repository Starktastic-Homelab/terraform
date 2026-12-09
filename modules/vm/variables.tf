variable "vm_id" {
  type        = number
  description = "Unique ID for the VM"
}

variable "name" {
  type        = string
  description = "Name of the VM"
}

variable "description" {
  type        = string
  description = "PVE description (the default is what the adopted VMs carry)"
  default     = "Managed by Terraform."
}

variable "target_node" {
  type        = string
  description = "Target Proxmox node for the VM"
}

variable "template_vmid" {
  type        = number
  description = "VMID of the template to clone; only a create reads it"
}

variable "template_name" {
  type        = string
  description = "Name of the template (the Packer manifest vm_name); a change rebuilds the VM"
}

variable "rebuild_nonce" {
  type        = number
  description = "Bump to rebuild the VM when nothing else changed (after a failed replace, ADR 0017 D50(i))"
  default     = 0
}

variable "started" {
  type        = bool
  description = "Start the VM, and start it at host boot"
  default     = true
}

variable "machine" {
  type        = string
  description = "VM machine type (e.g., 'q35')"
  default     = "q35"
}

variable "bios" {
  type        = string
  description = "BIOS type (e.g., 'seabios')"
  default     = "seabios"
}

variable "scsihw" {
  type        = string
  description = "SCSI controller type (e.g., 'virtio-scsi-pci')"
  default     = "virtio-scsi-pci"
}

variable "ostype" {
  type        = string
  description = "PVE guest OS type"
  default     = "l26"
}

variable "ciuser" {
  type        = string
  description = "Username for cloud-init"
}

variable "keys" {
  type        = list(string)
  description = "SSH public keys for cloud-init"
  sensitive   = true
}

variable "cpu_type" {
  type        = string
  description = "CPU type (e.g., 'host')"
  default     = "host"
}

variable "network_bridges" {
  type        = list(string)
  description = "One NIC per bridge, in NIC order (a worker's storage NIC last)"
  default     = ["vmbr0"]
}

variable "network_queues" {
  type        = number
  description = "virtio multiqueue count for every NIC; null keeps the single-queue default"
  default     = null
}

variable "ip_configs" {
  type = list(object({
    address = string
    gateway = optional(string)
  }))
  description = "One cloud-init IPv4 config per NIC, in NIC order"
}

variable "nameserver" {
  type        = string
  description = "Default DNS nameserver"
}

variable "cloudinit_storage" {
  type        = string
  description = "Storage location for cloud-init disk"
}

variable "os_disk_size" {
  type        = number
  description = "Size of the OS disk in GiB"
}

variable "os_storage" {
  type        = string
  description = "Storage location for OS disk"
}

variable "tags" {
  type        = list(string)
  description = "Tags for the VM"
}

variable "cores" {
  type        = number
  description = "Number of CPU cores"
}

variable "memory" {
  type        = number
  description = "Memory size in MB"
}

variable "pci_mapping" {
  type        = string
  description = "PVE PCI resource mapping passed through as hostpci0; null adds none"
  default     = null
}

variable "control_plane_incarnation" {
  type        = string
  description = "The control-plane VM's first MAC, which a worker rebuilds on; null disables coordinated rebuilding"
  default     = null

  validation {
    condition     = var.control_plane_incarnation == null || can(regex("^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$", var.control_plane_incarnation))
    error_message = "Coordinated rebuilding requires the control-plane VM's MAC address."
  }
}
