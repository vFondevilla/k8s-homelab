#!/bin/sh
# Run before the first write. Never initialize a missing marker at startup.
set -eu

if ! awk '$1 == "10.1.0.3:/mnt/main_pool/immich" && $2 == "/data" && $3 == "nfs4" &&
          $4 ~ /(^|,)vers=4\.1(,|$)/ && $4 ~ /(^|,)rw(,|$)/ { found = 1 }
          END { exit !found }' /proc/mounts; then
    echo "Expected the writable Immich NFSv4.1 export at /data" >&2
    exit 1
fi

if [ "$(cat /data/.immich-volume 2>/dev/null)" != "main_pool/immich" ]; then
    echo "Immich volume marker missing or incorrect" >&2
    exit 1
fi
