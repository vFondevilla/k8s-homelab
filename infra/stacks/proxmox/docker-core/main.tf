locals {
  node      = "pve"
  datastore = "vm-ssd-500gb"
  guest_ip  = "10.1.0.83"
  image     = "20261231-2709"
}

variable "ssh_public_key" {
  description = "Operator public key for the Debian cloud user."
  type        = string
  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-[^ ]+) [A-Za-z0-9+/=]+( [^\r\n]*)?$", trimspace(var.ssh_public_key)))
    error_message = "Supply a single OpenSSH public key."
  }
}

# This node supports disk imports and has no cloud-init VM template.
resource "proxmox_download_file" "debian" {
  node_name          = local.node
  datastore_id       = "local"
  content_type       = "import"
  url                = "https://cloud.debian.org/images/cloud/trixie/${local.image}/debian-13-generic-amd64-${local.image}.qcow2"
  checksum_algorithm = "sha512"
  checksum           = "4fdebd4ab7a53cbda68137f4831551c8d64b0560ec406506bce3d4ecd515b75353ded910e9eb051144d2ef2b4e74d05221c2e6eb5c5b29dcdc9e30ffb88d9ab4"
}

resource "proxmox_virtual_environment_file" "vendor" {
  node_name    = local.node
  datastore_id = "local"
  content_type = "snippets"
  source_raw {
    file_name = "docker-core-vendor.yaml"
    data      = <<-YAML
      #cloud-config
      packages:
        - qemu-guest-agent
      runcmd:
        - [systemctl, enable, --now, qemu-guest-agent]
    YAML
  }
}

resource "proxmox_virtual_environment_vm" "vm" {
  name          = "docker-core"
  node_name     = local.node
  vm_id         = 107
  started       = true
  on_boot       = true
  protection    = true
  boot_order    = ["scsi0"]
  scsi_hardware = "virtio-scsi-single"

  cpu {
    cores = 2
    type  = "host"
  }
  memory {
    dedicated = 4096
  }
  disk {
    interface    = "scsi0"
    datastore_id = local.datastore
    import_from  = proxmox_download_file.debian.id
    size         = 40
    discard      = "on"
    iothread     = true
    ssd          = true
  }
  network_device {
    bridge   = "vmbr0"
    firewall = true
  }
  operating_system {
    type = "l26"
  }
  serial_device {}
  agent {
    enabled = true
    timeout = "5m"
    wait_for_ip {
      cidrs = ["${local.guest_ip}/32"]
    }
  }
  initialization {
    datastore_id        = local.datastore
    vendor_data_file_id = proxmox_virtual_environment_file.vendor.id
    dns {
      servers = ["10.1.0.1"]
    }
    ip_config {
      ipv4 {
        address = "${local.guest_ip}/24"
        gateway = "10.1.0.1"
      }
    }
    user_account {
      username = "debian"
      keys     = [trimspace(var.ssh_public_key)]
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}

output "vm_id" {
  value = proxmox_virtual_environment_vm.vm.vm_id
}

output "guest_ip" {
  value = local.guest_ip
}

output "portainer_url" {
  value = "https://${local.guest_ip}:9443"
}

output "connect_url" {
  value = "https://${local.guest_ip}:8443"
}
