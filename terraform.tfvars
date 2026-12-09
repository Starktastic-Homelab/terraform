master_count  = 1
master_cores  = 4
master_memory = 12288

worker_count  = 2
worker_cores  = 6
worker_memory = 24576

os_disk_size = 96

# The template the VMs clone; its name is the Packer manifest vm_name (TF_VAR_base_vm_name).
k3s_template_vmid = 901

# Bump to rebuild every VM (ADR 0017 D50(i)).
rebuild_nonce = 0

network_interfaces = [
  {
    bridge       = "vmbr0"
    base_cidr    = "10.9.9.0/24"
    start_offset = 50
  },
  {
    bridge       = "vmbr1"
    base_cidr    = "10.9.8.0/24"
    start_offset = 50
    gateway      = "10.9.8.1"
  }
]

nameserver = "10.9.9.1"

# Worker storage-bridge NIC (net2/ipconfig2); addresses must equal ansible storage_vm_workers.
storage_nic = {
  bridge       = "vmbr2"
  base_cidr    = "10.99.2.0/24"
  start_offset = 21
}

# Retained CSI requires the old worker cohort to disappear on a fresh control plane.
# First enablement replaces both workers; later worker-only changes stay independent.
rebuild_workers_with_control_plane = true
