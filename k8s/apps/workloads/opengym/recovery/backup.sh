#!/bin/sh
set -eu
umask 077

fail() {
    echo "OpenGym backup failed: $1" >&2
    exit 1
}

test -n "${BACKUP_RUN:-}" || fail 'missing job identity'
test -n "${RESTIC_PASSWORD:-}" || fail 'missing encryption password'
timeout -k 5 30 restic --no-cache cat config >/dev/null 2>&1 || fail 'repository unavailable'

marker=/data/.opengym-writer
if [ ! -d "$marker" ] || [ -L "$marker" ]; then fail 'writer marker absent'; fi
exec 8</data
exec 9<"$marker"
if flock -xn 9; then fail 'no cooperating writer'; fi
# Hold the startup gate until Restic has finished reading every file. The
# writer removes its locked marker only after validating the final save.
timeout -k 1 5 flock -x 8 || fail 'another operation is active'
for _ in $(seq 1 15); do
    [ -d "$marker" ] || break
    sleep 1
done
[ ! -e "$marker" ] || fail 'writer did not stop cleanly'
timeout -k 1 5 flock -x 9 || fail 'writer lock still held'
for required in /data/db.json /data/secret; do
    if [ ! -f "$required" ] || [ ! -s "$required" ] || [ ! -r "$required" ] || [ -L "$required" ]; then
        fail 'incomplete data'
    fi
done
jq -se 'length == 1 and (.[0] | [.users, .creds] | all(type == "array" and length > 0))' /data/db.json >/dev/null 2>&1 || fail 'invalid account database'

summary=$(timeout -k 10 300 restic --no-cache backup --host opengym --tag "$BACKUP_RUN" \
    --quiet --json --exclude /data/lost+found /data 2>/dev/null) || fail 'snapshot incomplete'
flock -u 8
snapshot=$(printf '%s' "$summary" | jq -er 'select(.message_type == "summary") | .snapshot_id | select(test("^[0-9a-f]{64}$"))') || fail 'missing snapshot ID'
printf '%s' "$snapshot" | timeout -k 5 60 restic --no-cache backup --host opengym --tag "$BACKUP_RUN" \
    --stdin --stdin-filename /complete >/dev/null 2>&1 || fail 'missing completion receipt'
echo 'OpenGym snapshot complete'
