locals {
  node     = "pve"
  hostname = "warpgate.fondevilla.io"
  template = "debian-13-standard_13.6-1_amd64.tar.zst"
}

variable "guest_ip" {
  description = "Reserved static IPv4 address on the untagged vmbr0 LAN."
  type        = string
  validation {
    condition     = can(regex("^10\\.1\\.0\\.([1-9][0-9]{0,2})$", var.guest_ip)) && can(cidrnetmask("${var.guest_ip}/24")) && !contains(["10.1.0.1", "10.1.0.5", "10.1.0.255"], var.guest_ip)
    error_message = "Use a reserved host address on 10.1.0.0/24 distinct from the gateway and Proxmox node."
  }
}

variable "vm_id" {
  type    = number
  default = 105
  validation {
    condition     = var.vm_id >= 100 && var.vm_id == floor(var.vm_id) && var.vm_id <= 999999999
    error_message = "Provide an available Proxmox guest ID."
  }
}

variable "memory_mb" {
  type    = number
  default = 256
}

variable "tls_certificate" {
  description = "Local path to the PEM full chain for warpgate.fondevilla.io."
  type        = string
}

variable "tls_key" {
  description = "Local path to its matching PEM private key. Only the path enters state."
  type        = string
}

resource "proxmox_download_file" "debian" {
  node_name          = local.node
  datastore_id       = "local"
  content_type       = "vztmpl"
  url                = "https://download.proxmox.com/images/system/${local.template}"
  checksum_algorithm = "sha512"
  checksum           = "4c0c27ca6ceab5ef0b84db57825a00f26157ef1854bafe97297813e1cbe8ecb8cc9c453cab6b3b0efe1ba193a50c47ece1e41d950e411b8730b835b71e9e754b"
}

resource "proxmox_virtual_environment_container" "warpgate" {
  node_name     = local.node
  vm_id         = var.vm_id
  started       = true
  start_on_boot = true
  unprivileged  = true

  # Debian 13 systemd units use nested namespaces inside the unprivileged CT.
  features {
    nesting = true
  }
  operating_system {
    template_file_id = proxmox_download_file.debian.id
    type             = "debian"
  }
  cpu {
    cores = 1
  }
  memory {
    dedicated = var.memory_mb
    swap      = 128
  }
  disk {
    datastore_id = "local-lvm"
    size         = 2
  }
  network_interface {
    name   = "eth0"
    bridge = "vmbr0"
  }
  initialization {
    hostname = local.hostname
    ip_config {
      ipv4 {
        address = "${var.guest_ip}/24"
        gateway = "10.1.0.1"
      }
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "terraform_data" "install" {
  triggers_replace = [
    proxmox_virtual_environment_container.warpgate.id,
    var.guest_ip, local.hostname,
    filesha256("${path.module}/provision.sh"),
    filesha256("${path.module}/install.sh"),
    filesha256(var.tls_certificate),
  ]

  provisioner "local-exec" {
    command     = "bash provision.sh"
    working_dir = path.module
    environment = {
      CT_ID       = tostring(var.vm_id)
      GUEST_IP    = var.guest_ip
      WG_HOST     = local.hostname
      CERT_FILE   = abspath(var.tls_certificate)
      KEY_FILE    = abspath(var.tls_key)
      CERT_SHA256 = filesha256(var.tls_certificate)
    }
  }
}

output "url" {
  value = "https://${local.hostname}:8888/@warpgate/"
}
