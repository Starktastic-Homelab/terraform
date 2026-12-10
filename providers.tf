terraform {
  # 1.6: the S3 backend settings use_path_style and skip_requesting_account_id.
  required_version = ">= 1.6.0"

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
      # The storage/ pin (#266); the k3s VMs were adopted on it by import (ADR 0017 D50, terraform#267).
      version = "0.125.2"
    }
  }
}

# Endpoint and token come from PROXMOX_VE_ENDPOINT and PROXMOX_VE_API_TOKEN (scripts/bpg_env.sh).
provider "proxmox" {
  insecure = true
}
