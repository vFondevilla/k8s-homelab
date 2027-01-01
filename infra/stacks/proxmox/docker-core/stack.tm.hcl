stack {
  name        = "docker-core"
  description = "Debian VM for Portainer and core Docker Compose services on pve"
  tags        = ["proxmox", "vm"]
  watch = [
    "/infra/.env.op",
    "/infra/mise.toml",
    "/infra/taskfiles/stack.yml",
    "/infra/scripts/with-env.sh",
    "/infra/scripts/backup_state.py",
    "/docker-compose/portainer/compose.yaml",
    "/docker-compose/1password-connect/compose.yaml",
  ]
  id = "6089b828-690c-408d-8434-205d33514615"
}

globals {
  state_key = "proxmox/docker-core/terraform.tfstate"
}
