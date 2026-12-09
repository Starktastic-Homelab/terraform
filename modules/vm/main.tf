# Everything that must rebuild the VM: the template, the control-plane incarnation (workers) and the nonce.
# A create of this resource fires no replace_triggered_by, so adopting the VMs replaces nothing (terraform v1.17.3
# eval_context_builtin.go:430). After a replace whose destroy failed, bump rebuild_nonce (ADR 0017 D50(i)).
resource "terraform_data" "generation" {
  input = jsonencode([var.template_name, var.control_plane_incarnation, var.rebuild_nonce])
}

# Forget the telmate resources without destroying the VMs (Task 5.13 PR A); PR B deletes this block.
removed {
  from = proxmox_vm_qemu.vm

  lifecycle {
    destroy = false
  }
}

# Mirrors the live qm config key for key (evidence/5.13/qm-config-before.txt): an imported VM drifts in full.
resource "proxmox_virtual_environment_vm" "vm" {
  node_name     = var.target_node
  vm_id         = var.vm_id
  name          = var.name
  description   = var.description
  tags          = sort(var.tags)
  on_boot       = var.started
  started       = var.started
  machine       = var.machine
  bios          = var.bios
  scsi_hardware = var.scsihw
  boot_order    = ["virtio0"]

  clone {
    vm_id = var.template_vmid
    full  = true
  }

  agent {
    enabled = true
  }

  cpu {
    sockets = 1
    cores   = var.cores
    type    = var.cpu_type
  }

  memory {
    dedicated = var.memory
  }

  operating_system {
    type = var.ostype
  }

  # The only drive: on any disk change bpg detaches every drive not listed here (ADR 0017 F10).
  disk {
    interface    = "virtio0"
    datastore_id = var.os_storage
    size         = var.os_disk_size
    iothread     = true
    discard      = "on"
    replicate    = false
  }

  dynamic "network_device" {
    for_each = var.network_bridges

    content {
      bridge = network_device.value
      queues = var.network_queues
    }
  }

  dynamic "hostpci" {
    for_each = var.pci_mapping == null ? [] : [var.pci_mapping]

    content {
      device  = "hostpci0"
      mapping = hostpci.value
      pcie    = false
      rombar  = false
    }
  }

  initialization {
    interface    = "ide2"
    datastore_id = var.cloudinit_storage
    # Live ciupgrade: 0. Unset, bpg sends none on create and PVE's default upgrades packages on first boot.
    upgrade = false

    dynamic "ip_config" {
      for_each = var.ip_configs

      content {
        ipv4 {
          address = ip_config.value.address
          gateway = ip_config.value.gateway
        }
      }
    }

    dns {
      servers = [var.nameserver]
    }

    user_account {
      username = var.ciuser
      keys     = var.keys
    }
  }

  # A CPU or memory change applies as pending; check qm pending and reboot or rebuild.
  reboot_after_update = false
  # A guest shutdown (agent or ACPI) bounded by #245's 240 s, then PVE force-stops and the destroy goes on.
  stop_on_destroy     = false
  timeout_shutdown_vm = 240
  timeout_stop_vm     = 600
  # No backup, replication or HA entry names these VMIDs (Step 1, D50(c)).
  purge_on_destroy = true

  lifecycle {
    ignore_changes       = [clone, startup]
    replace_triggered_by = [terraform_data.generation]
  }
}
