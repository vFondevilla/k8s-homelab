#!/bin/sh
set -eu
umask 077

fail() {
    echo "OpenGym restore failed: $1" >&2
    exit 1
}

test -n "${BACKUP_RUN:-}" || fail 'missing successful job identity'
test -n "${RESTIC_PASSWORD:-}" || fail 'missing encryption password'
test "${RESTIC_REPOSITORY:-}" = /archive || fail 'offline archive required'
mountpoint -q /archive || fail 'archive is not a dedicated mount'
printf '%s\n' "${SNAPSHOT_ID:-}" | grep -Eq '^[0-9a-f]{64}$' || fail 'full snapshot ID required'
test "${#SNAPSHOT_ID}" -eq 64 || fail 'invalid snapshot ID'
mountpoint -q /restore || fail 'target is not a dedicated mount'
exec 8</restore
flock -xn 8 || fail 'restore already in progress'
entries=$(find /restore -mindepth 1 -maxdepth 1 ! \( -type d -name lost+found \) -print -quit)
[ -z "$entries" ] || fail 'target is not empty'
inventory=$(restic --no-cache --no-lock snapshots --json --tag "$BACKUP_RUN" 2>/dev/null) || fail 'repository unavailable'
receipt=$(printf '%s' "$inventory" | jq -er --arg run "$BACKUP_RUN" --arg id "$SNAPSHOT_ID" '
    select(length == 2 and all(.[]; .hostname == "opengym" and .tags == [$run])) |
    select(any(.[]; .paths == ["/data"] and .id == $id)) |
    .[] | select(.paths == ["/complete"]) | .id') || fail 'snapshot or receipt mismatch'
confirmed=$(restic --no-cache --no-lock dump "$receipt" /complete 2>/dev/null) || fail 'unreadable receipt'
[ "$confirmed" = "$SNAPSHOT_ID" ] || fail 'wrong receipt'
restic --no-cache --no-lock restore --verify --target /restore "$SNAPSHOT_ID:/data" \
    >/dev/null 2>&1 || fail 'discard partial restore'
for required in /restore/db.json /restore/secret; do
    if [ ! -f "$required" ] || [ ! -s "$required" ] || [ ! -r "$required" ] || [ -L "$required" ]; then
        fail 'incomplete data'
    fi
done
cmp -s /restore/db.json /restore/db.json.bak || fail 'account copies differ'
jq -se 'length == 1 and (.[0] | [.users, .creds] | all(type == "array" and length > 0))' /restore/db.json >/dev/null 2>&1 || fail 'invalid account database'
echo 'OpenGym restore verified. Application checks still required.'
