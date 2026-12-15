#!/usr/bin/env bash
set -euo pipefail
umask 077
host=root@10.1.0.5
remote=(ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes "$host")
guest=( "${remote[@]}" pct exec "$CT_ID" -- )

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp "$CERT_FILE" "$stage/fullchain.pem"
cp "$KEY_FILE" "$stage/key.pem"
cp install.sh "$stage/"
actual=$(openssl dgst -sha256 "$stage/fullchain.pem")
[[ ${actual##* } == "$CERT_SHA256" ]]
openssl x509 -in "$stage/fullchain.pem" -pubkey -noout > "$stage/cert.pub"
openssl pkey -in "$stage/key.pem" -pubout > "$stage/key.pub"
cmp "$stage/cert.pub" "$stage/key.pub"

# Check the guest identity before writing or backing it up.
[[ $("${guest[@]}" hostname -f) == "$WG_HOST" ]]
"${guest[@]}" ip -4 -o addr show dev eth0 | grep -Fq " $GUEST_IP/24 "
backup() {
  "${remote[@]}" vzdump "$CT_ID" --mode stop --storage local --compress zstd
}
existing=$("${guest[@]}" sh -c "'if test -e /usr/local/bin/warpgate; then echo yes; else echo no; fi'")
if [[ $existing == yes ]]; then
  backup
fi

# The payload goes directly into a private tmpfs directory inside the CT.
guest_stage=$("${guest[@]}" mktemp -d /run/warpgate-install.XXXXXXXX)
[[ $guest_stage =~ ^/run/warpgate-install\.[[:alnum:]]+$ ]]
cleanup() {
  rm -rf "$stage"
  "${guest[@]}" rm -rf "$guest_stage"
}
trap cleanup EXIT
COPYFILE_DISABLE=1 tar -C "$stage" -cf - install.sh fullchain.pem key.pem |
  "${guest[@]}" tar -C "$guest_stage" -xf -
"${guest[@]}" bash "$guest_stage/install.sh" "$WG_HOST"
"${guest[@]}" rm -rf "$guest_stage"
trap 'rm -rf "$stage"' EXIT

check_https() {
  "${remote[@]}" curl --silent --show-error --fail --retry 12 --retry-connrefused --retry-delay 2 \
    --connect-timeout 3 --max-time 10 --noproxy "'*'" --resolve "$WG_HOST:8888:$GUEST_IP" \
    "https://$WG_HOST:8888/@warpgate/" -o /dev/null
}
check_https
backup
check_https
