#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
outputs=$(sh ../../../scripts/with-env.sh mise exec -- tofu output -json)
ip=$(jq -er '.guest_ip.value' <<<"$outputs")
vm_id=$(jq -er '.vm_id.value' <<<"$outputs")
[[ $ip =~ ^10\.1\.0\.[0-9]{1,3}$ ]]
[[ $vm_id =~ ^[0-9]+$ ]]

compose=../../../../docker-compose
for service in portainer 1password-connect; do
  GUEST_IP=$ip docker compose -f "$compose/$service/compose.yaml" config -q
done

# Trust the guest key reported by Proxmox before sending any credentials.
known_hosts=$(mktemp)
trap 'rm -f "$known_hosts"' EXIT
options=(-T -o BatchMode=yes -o StrictHostKeyChecking=yes)
ssh "${options[@]}" root@10.1.0.5 qm guest exec "$vm_id" -- cat /etc/ssh/ssh_host_ed25519_key.pub |
  jq -er --arg ip "$ip" 'select(.exitcode == 0) | $ip + " " + ."out-data"' >"$known_hosts"
guest=(ssh "${options[@]}" -o "UserKnownHostsFile=$known_hosts" "debian@$ip")
"${guest[@]}" sudo bash -s -- "$ip" <install.sh

"${guest[@]}" sudo install -m 600 /dev/stdin /opt/portainer/compose.yaml <"$compose/portainer/compose.yaml"
"${guest[@]}" sudo install -m 700 /dev/stdin /opt/portainer/bootstrap.py <bootstrap.py
"${guest[@]}" sudo docker compose -f /opt/portainer/compose.yaml up -d

# The server credentials go straight from the vault to the VM on first install.
if "${guest[@]}" sudo test -s /opt/1password-connect/1password-credentials.json; then
  "${guest[@]}" sudo python3 /opt/portainer/bootstrap.py "$ip" </dev/null
else
  op document get 'kubernetes Credentials File' --vault Lab |
    "${guest[@]}" sudo python3 /opt/portainer/bootstrap.py "$ip"
fi
"${guest[@]}" sudo curl -fsS --retry 20 --retry-delay 3 --retry-all-errors --max-time 8 \
  --cacert /opt/1password-connect/tls/server.crt "https://$ip:8443/health" -o /dev/null
echo "Portainer https://$ip:9443 and Connect https://$ip:8443 are responding."
