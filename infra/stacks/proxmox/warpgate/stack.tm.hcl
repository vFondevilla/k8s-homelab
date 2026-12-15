stack {
  id          = "40ae037e-33c6-48fa-9067-20d5c5d39564"
  name        = "warpgate"
  description = "Warpgate Debian LXC on pve"
  tags        = ["proxmox", "lxc"]
  watch = [
    "/infra/.env.op",
    "/infra/mise.toml",
    "/infra/taskfiles/stack.yml",
    "/infra/scripts/with-env.sh",
    "/infra/scripts/backup_state.py",
  ]
}

globals {
  state_key = "proxmox/warpgate/terraform.tfstate"
}
