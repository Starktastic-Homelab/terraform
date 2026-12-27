# Not part of any root. The PR plan job (validate-and-plan.yml) copies this to storage/lift_override.tf for one plan, when
# the PR changes `generation`, and removes it again. The saved plan carries the lift. Never commit a copy in storage/.
resource "proxmox_virtual_environment_vm" "storage" {
  lifecycle {
    prevent_destroy = false
  }
}
