#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "$0")/../recovery"
[[ $(id -u):$(id -g) == 1000:1000 ]] || { echo 'Run as UID:GID 1000:1000.' >&2; exit 1; }
engine=(docker --host unix:///var/run/docker.sock)
if [[ ${1:-} == --sudo ]]; then engine=(sudo -n "${engine[@]}"); fi
api=$(python3 -c 'import yaml; print(next(item["image"] for item in yaml.safe_load(open("../base/deployment.yaml"))["spec"]["template"]["spec"]["containers"] if item["name"] == "api"))')
restic=$(python3 -c 'import yaml; print(yaml.safe_load(open("cronjob.yaml"))["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["image"])')
scratch=$(mktemp -d "${TMPDIR:-/tmp}/opengym-rehearsal.XXXXXXXX")
writer=
cleanup() {
    if [[ -n "$writer" ]]; then "${engine[@]}" rm -f "$writer" >/dev/null; fi
    rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir "$scratch"/{data,repo,restore}
password=$(openssl rand -hex 32)

run() {
    "${engine[@]}" run --pull never --network none --read-only --log-driver none \
        --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
        --tmpfs /tmp:uid=1000,gid=1000 -v "$PWD:/scripts:ro" "$@"
}
archive() {
    printf 'RESTIC_PASSWORD=%s\n' "$password" | run --rm --env-file /dev/stdin -e RESTIC_REPOSITORY=/repo "$@"
}
repository() {
    archive -v "$scratch/repo:/repo" "$restic" --no-cache "$@"
}
backup() {
    archive -e BACKUP_RUN="$1" -v "$scratch/repo:/repo" -v "$scratch/data:/data:ro" \
        --entrypoint sh "$restic" /scripts/backup.sh
}
restore() {
    archive -e BACKUP_RUN="$1" -e SNAPSHOT_ID="$2" -e RESTIC_REPOSITORY=/archive -v "$scratch/repo:/archive:ro" \
        -v "$scratch/restore:/restore" --entrypoint sh "$restic" /scripts/isolated/restore/restore.sh
}
require_health() {
    for _ in {1..16}; do
        if "${engine[@]}" exec "$writer" wget -qO- http://127.0.0.1:3000/api/health 2>/dev/null |
            jq -e '.ok and .writable' >/dev/null; then return; fi
        sleep 1
    done
    echo 'API did not recover.' >&2
    exit 1
}
reject() {
    if "$@"; then echo "Unexpected success: $1" >&2; exit 1; fi
}

repository init >/dev/null
printf '{"users":[{"id":"fixture"}],"creds":[{"userId":"fixture"}]}' > "$scratch/data/db.json"
writer=$(run -d -v "$scratch/data:/data" -e DATA_DIR=/data -e INVITE_ONLY=1 -e FIRST_USER_ADMIN=0 \
    -e ORIGIN=https://opengym.test -e RP_ID=opengym.test --entrypoint sh "$api" /scripts/serve.sh)
require_health

# Hold an unfinished request open past the API's five-second drain limit.
# A forced shutdown exits zero upstream but must not produce either snapshot.
"${engine[@]}" exec -d "$writer" node -e '
    const socket = require("node:net").connect(3000, "127.0.0.1", () => {
        socket.write("POST /api/register/options HTTP/1.1\r\nHost: opengym.test\r\n" +
            "Origin: https://opengym.test\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{");
        require("node:fs").writeFileSync("/tmp/inflight", "");
    });'
for _ in {1..10}; do
    if "${engine[@]}" exec "$writer" test -e /tmp/inflight; then break; fi
    sleep 1
done
"${engine[@]}" exec "$writer" test -e /tmp/inflight
reject backup drain
repository snapshots --json --tag drain | jq -e 'length == 0' >/dev/null
[[ $("${engine[@]}" inspect -f '{{.State.ExitCode}}' "$writer") != 0 ]]
"${engine[@]}" start "$writer" >/dev/null
require_health

mkdir "$scratch/data/db.json.tmp"
reject backup noflush
repository snapshots --json --tag noflush | jq -e 'length == 0' >/dev/null
[[ $("${engine[@]}" inspect -f '{{.State.ExitCode}}' "$writer") != 0 ]]
rmdir "$scratch/data/db.json.tmp"
"${engine[@]}" start "$writer" >/dev/null
require_health

mkdir "$scratch/data/lost+found"
touch "$scratch/data/unreadable"
chmod 000 "$scratch/data/"{lost+found,unreadable}
reject backup partial
require_health
partial=$(repository snapshots --json --tag partial | jq -er 'select(length == 1) | .[0].id')
reject restore partial "$partial"
rm "$scratch/data/unreadable"

mkdir -p "$scratch/data"/{uploads/fixture,integrations}
openssl rand 256 > "$scratch/data/uploads/fixture/test.png"
openssl rand 128 > "$scratch/data/integrations/fixture"
printf '{"_rev":1}' > "$scratch/data/state-fixture.json"
backup complete
require_health
snapshot=$(repository snapshots --json --tag complete | jq -er 'select(length == 2) | .[] | select(.paths==["/data"]) | .id')
reject restore complete "$partial"
reject restore complete latest
password=wrong reject restore complete "$snapshot"
[[ -z $(ls -A "$scratch/restore") ]]
restore complete "$snapshot"
for file in secret uploads/fixture/test.png integrations/fixture state-fixture.json; do
    cmp -s "$scratch/data/$file" "$scratch/restore/$file"
    [[ $(stat -c '%u:%g:%a' "$scratch/data/$file") == "$(stat -c '%u:%g:%a' "$scratch/restore/$file")" ]]
done
reject restore complete "$snapshot"
"${engine[@]}" stop -t 15 "$writer" >/dev/null
[[ $("${engine[@]}" inspect -f '{{.State.ExitCode}}' "$writer") == 0 ]]
reject backup stopped
mkdir "$scratch/data/.opengym-writer"
reject backup stale
repository check --read-data >/dev/null
echo 'OpenGym local recovery checks passed.'
