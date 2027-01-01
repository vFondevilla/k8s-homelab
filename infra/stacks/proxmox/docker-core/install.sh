#!/usr/bin/env bash
# Run as root inside the Debian guest.
set -euo pipefail
[[ $(hostname -s) == docker-core ]]
grep -Fq " $1/24 " <<<"$(ip -4 -o address show dev eth0)"
export DEBIAN_FRONTEND=noninteractive

if ! command -v docker >/dev/null || ! docker compose version >/dev/null || ! command -v nft >/dev/null; then
  install -d -m 755 /etc/apt/keyrings
  key=$(mktemp)
  trap 'rm -f "$key"' EXIT
  curl -fsSL https://download.docker.com/linux/debian/gpg -o "$key"
  echo "1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570  $key" | sha256sum -c -
  install -m 644 "$key" /etc/apt/keyrings/docker.asc
  cat >/etc/apt/sources.list.d/docker.sources <<'EOF'
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: trixie
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
  apt-get update
  apt-get install -y --no-install-recommends nftables docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

# Filter before Docker translates published ports. Reload only our own table.
install -d /etc/nftables.d
cat >/etc/nftables.d/docker-core.nft <<'EOF'
destroy table inet docker_core
table inet docker_core {
  chain ingress {
    type filter hook prerouting priority dstnat - 1; policy accept;
    iifname "eth0" ip saddr { 10.1.0.0/24, 10.1.1.0/24 } accept
    iifname "eth0" tcp dport { 22, 8443, 9443 } drop
  }
}
EOF
nft -f /etc/nftables.d/docker-core.nft
if ! grep -Fq 'include "/etc/nftables.d/docker-core.nft"' /etc/nftables.conf; then
  echo 'include "/etc/nftables.d/docker-core.nft"' >>/etc/nftables.conf
fi
systemctl enable nftables
systemctl enable --now docker
docker version --format 'Docker Engine {{.Server.Version}}'
docker compose version

umask 077
for service in portainer 1password-connect; do
  dir=/opt/$service
  install -d -m 700 "$dir" "$dir/tls"
  if [[ ! -s $dir/tls/server.crt ]]; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -noenc \
      -days 365 -subj "/CN=$service" -addext "subjectAltName=IP:$1" \
      -addext 'basicConstraints=critical,CA:FALSE' \
      -keyout "$dir/tls/server.key" -out "$dir/tls/server.crt"
  fi
  openssl x509 -in "$dir/tls/server.crt" -noout -checkip "$1" -checkend 0
done
# The pinned Connect images run as opuser (999). Only the API mounts the key.
chown -R 999:999 /opt/1password-connect/tls
echo "GUEST_IP=$1" >/opt/portainer/.env
