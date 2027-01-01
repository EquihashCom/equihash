#!/bin/sh
# Run isolated server checks serially. Only tests use disposable walletless daemons.
set -eu
if [ "$#" -ne 4 ]; then
    echo "usage: tools/qualify_host.sh CORE_TARBALL CORE_BIN CONVERTER EQ21D" >&2
    exit 2
fi
tools=$(dirname "$0")
export RAYON_NUM_THREADS="${RAYON_NUM_THREADS:-4}"
python3 -IB "$tools/test_preflight.py"
python3 -IB "$tools/preflight.py" --core-dir "$2" --archive-dir "${TMPDIR:-/tmp}" --bin-dir "$2"
python3 -IB "$tools/test_stage.py" --tarball "$1"
python3 -IB "$tools/test_archive.py" --bin-dir "$2"
python3 -IB "$tools/test_reconcile.py" --bin-dir "$2" --converter "$3"
python3 -IB "$tools/test_branch.py" --bin-dir "$2" --bin "$4"
echo "PASS EQ21 archive host rehearsal"
