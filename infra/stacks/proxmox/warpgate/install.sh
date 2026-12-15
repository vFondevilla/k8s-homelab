#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
hostname=$1
version=v0.30.6
digest=68a2d0074c7a9cccbb92a3b7464aafda68a17fdba5179f4afef0063ee4189b06
data=/var/lib/warpgate
config=/etc/warpgate.yaml
binary=/usr/local/bin/warpgate
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 update
apt-get install -y --no-install-recommends ca-certificates curl nftables openssl
apt-get clean

cat >/etc/nftables.conf <<'RULES'
#!/usr/sbin/nft -f
flush ruleset
table inet warpgate {
  chain input {
    type filter hook input priority filter; policy drop;
    iifname "lo" accept
    ct state established,related accept
    ip saddr { 10.1.0.0/24, 10.1.1.0/24 } tcp dport { 2222, 8443, 8888 } accept
    meta l4proto { icmp, ipv6-icmp } accept
  }
}
RULES
nft -f /etc/nftables.conf
systemctl enable --now nftables
getent passwd warpgate >/dev/null || useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin warpgate
install -d -m 0700 -o warpgate -g warpgate "$data"
if ! echo "$digest  $binary" | sha256sum --status -c -; then
  # Stage on the root disk, as the binary can exceed the guest's /run tmpfs.
  tmp=$(mktemp /usr/local/bin/.warpgate.XXXXXX)
  trap 'rm -f "$tmp"' EXIT
  curl -fLsS --retry 3 "https://github.com/warp-tech/warpgate/releases/download/$version/warpgate-$version-x86_64-linux" -o "$tmp"
  echo "$digest  $tmp" | sha256sum -c -
  chmod 0755 "$tmp"
  mv "$tmp" "$binary"
fi

if [[ ! -f "$config" ]]; then
  # Keep the same bootstrap credential across retries.
  password=/root/warpgate-bootstrap-password
  [[ -s "$password" ]] || openssl rand -base64 36 > "$password"
  export WARPGATE_ADMIN_PASSWORD
  WARPGATE_ADMIN_PASSWORD=$(cat "$password")
  "$binary" --config "$data/setup.yaml" unattended-setup --if-config-exists bootstrap \
    --data-path "$data" --external-host "$hostname" --listen-address 0.0.0.0 \
    --http-port 8888 --ssh-port 2222 --kubernetes-port 8443 \
    --tls-certificate fullchain.pem --tls-key key.pem
  unset WARPGATE_ADMIN_PASSWORD
  chown -R warpgate:warpgate "$data"
  install -m 0600 -o warpgate -g warpgate "$data/setup.yaml" "$config"
  rm "$data/setup.yaml"
fi
# Kubernetes access instructions need a hostname without the web UI's port.
sed -i "/^kubernetes:/,/^[^[:space:]]/ {
  s/^  enable: false$/  enable: true/
  s/^  external_host: null$/  external_host: $hostname/
  s/^  external_port: null$/  external_port: 8443/
}" "$config"
install -m 0600 -o warpgate -g warpgate fullchain.pem "$data/tls.certificate.pem"
install -m 0600 -o warpgate -g warpgate key.pem "$data/tls.key.pem"

cat >/etc/systemd/system/warpgate.service <<'UNIT'
[Unit]
Description=Warpgate access gateway
Requires=nftables.service
After=network-online.target nftables.service
Wants=network-online.target

[Service]
User=warpgate
Group=warpgate
WorkingDirectory=/var/lib/warpgate
ExecStart=/usr/local/bin/warpgate --config /etc/warpgate.yaml run
UMask=0077
NoNewPrivileges=true
Restart=on-failure
RestartSec=3s

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable warpgate
systemctl restart warpgate
