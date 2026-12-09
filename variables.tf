variable "master_count" {
  type        = number
  description = "Number of K3s master/control-plane nodes to create"
}

variable "worker_count" {
  type        = number
  description = "Number of K3s worker nodes to create"
}

variable "name_prefix" {
  type        = string
  default     = "kube"
  description = "Prefix for VM names (e.g., 'kube' produces 'kube-master-01')"
}

variable "proxmox_target_node" {
  type        = string
  default     = "pve"
  description = "Target Proxmox node where VMs will be created"
}

variable "start_vm_id" {
  type        = number
  default     = 200
  description = "Starting VM ID; subsequent VMs increment from this value"
}

variable "base_vm_name" {
  type        = string
  description = "Name of the base VM template to clone (from Packer manifest); a change rebuilds every VM"
}

variable "k3s_template_vmid" {
  type        = number
  description = "VMID of the k3s template; its PVE name must equal base_vm_name (checked before apply)"
}

variable "rebuild_nonce" {
  type        = number
  default     = 0
  description = "Bump to rebuild every VM, e.g. after a replace whose destroy failed (ADR 0017 D50(i))"
}

variable "username" {
  type        = string
  default     = "debian"
  description = "Default cloud-init user for the VMs"
}

variable "master_cores" {
  type        = number
  description = "Number of CPU cores for master nodes"
}

variable "master_memory" {
  type        = number
  description = "Memory in MB for master nodes"
}

variable "worker_cores" {
  type        = number
  description = "Number of CPU cores for worker nodes"
}

variable "worker_memory" {
  type        = number
  description = "Memory in MB for worker nodes"
}

variable "cloudinit_storage" {
  type        = string
  default     = "local-zfs"
  description = "Proxmox storage pool for cloud-init drives"
}

variable "os_storage" {
  type        = string
  default     = "vm-pool"
  description = "Proxmox storage pool for OS disks"
}

variable "os_disk_size" {
  type        = number
  default     = 32
  description = "Size of the OS disk in GiB"
}

variable "network_interfaces" {
  type = list(object({
    bridge       = string
    base_cidr    = string
    start_offset = number
    gateway      = optional(string)
  }))
  description = "List of network interface configurations with bridge, CIDR, IP offset, and optional gateway"
}

variable "nameserver" {
  type        = string
  default     = "1.1.1.1"
  description = "DNS nameserver for the VMs"
}

variable "ssh_pub_keys" {
  type        = list(string)
  sensitive   = true
  description = "SSH public keys to inject via cloud-init for the default user (scripts/bpg_env.sh splits TF_VAR_ssh_pub_key)"
}

variable "rebuild_workers_with_control_plane" {
  description = "Recreate every worker when control-plane VM identity changes; enable during reviewed CSI activation"
  type        = bool
  default     = false
}

variable "storage_nic" {
  type = object({
    bridge       = string
    base_cidr    = string
    start_offset = number
  })
  default     = null
  description = "Worker-only NIC on the storage bridge, added after network_interfaces; worker N gets start_offset + N; null adds none"
}
