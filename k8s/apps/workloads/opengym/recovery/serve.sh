#!/bin/sh
set -eu

writer=
marker=/data/.opengym-writer
# The 1.4.7 shutdown handler exits zero even on a forced drain or a save
# error. Hold both old inodes open so a rename cannot reuse their numbers.
# The pinned Alpine image uses BusyBox test, which supports -ef.
# shellcheck disable=SC3013
stop_writer() {
    [ -n "$writer" ] || return 0
    trap 'exit 1' TERM INT
    exec 6</dev/null 7</dev/null
    if [ -e /data/db.json ]; then exec 6</data/db.json; fi
    if [ -e /data/db.json.bak ]; then exec 7</data/db.json.bak; fi
    read -r started _ </proc/uptime
    kill -TERM "$writer"
    wait "$writer"
    writer=
    read -r stopped _ </proc/uptime
    awk -v elapsed_start="$started" -v elapsed_end="$stopped" 'BEGIN { exit !(elapsed_end - elapsed_start < 4.9) }'
    for file in /data/db.json /data/db.json.bak; do
        [ -f "$file" ] && [ -s "$file" ] && [ ! -L "$file" ] && [ ! -e "$file.tmp" ] || exit 1
    done
    [ ! /data/db.json -ef /proc/self/fd/6 ]
    [ ! /data/db.json.bak -ef /proc/self/fd/7 ]
    cmp -s /data/db.json /data/db.json.bak
    exec 6<&- 7<&-
    rmdir "$marker"
    exec 9<&-
    trap 'stop_writer; exit 0' TERM INT
}

trap 'stop_writer; exit 0' TERM INT
exec 8</data
while :; do
    until flock -sn 8; do sleep 1; done
    [ ! -L "$marker" ] || exit 1
    mkdir -p "$marker"
    exec 9<"$marker"
    flock -xn 9
    node server.js &
    writer=$!
    flock -u 8
    # FD 9 identifies this writer. FD 8 gates startup and lets a read-only
    # Job request a stop without credentials or signalling another pod.
    while flock -sn 8; do
        flock -u 8
        kill -0 "$writer" || exit 1
        sleep 2
    done
    stop_writer
done
