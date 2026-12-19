terraform {
  # 1.6: the S3 backend settings use_path_style and skip_requesting_account_id.
  required_version = ">= 1.6.0"

  backend "s3" {
    bucket = "terraform-state"
    key    = "storage/terraform.tfstate"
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
      # ADR 0017's lab qualified 0.118.0; 0.119.0-0.124.0 were reviewed from source and release notes (2026-11-24, 0.124.0 on 2026-11-26); 0.126.0 from its release notes and a clean plan (2026-12-14).
      version = "0.127.0"
    }
  }
}

# Endpoint and token come from PROXMOX_VE_ENDPOINT and PROXMOX_VE_API_TOKEN.
provider "proxmox" {
  insecure = true
}
