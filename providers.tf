terraform {
  required_version = ">= 1.5.0"

  backend "s3" {
    bucket = "terraform-state"
    key    = "terraform.tfstate"
    region = "main"

    use_path_style              = true
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_metadata_api_check     = true
    skip_requesting_account_id  = true
  }

  required_providers {
    proxmox = {
      source = "bpg/proxmox"
      # The storage/ pin (#266); the k3s VMs were adopted on it by import (ADR 0017 D50, Task 5.13).
      version = "0.125.2"
    }
    # Only to forget the adopted VMs' telmate state (the removed block in modules/vm); PR B drops it.
    telmate = {
      source  = "telmate/proxmox"
      version = "3.0.2-rc10"
    }
  }
}

# Endpoint and token come from PROXMOX_VE_ENDPOINT and PROXMOX_VE_API_TOKEN (scripts/bpg_env.sh).
provider "proxmox" {
  insecure = true
}

# Reads PM_API_URL, PM_API_TOKEN_ID and PM_API_TOKEN_SECRET; without this block the CI plan fails TLS on the self-signed PVE certificate.
provider "telmate" {
  pm_tls_insecure = true
}
