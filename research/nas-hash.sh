#!/bin/sh
# nas-hash.sh - hash a dupetrees candidate list with b2sum, as a temporary
# (transient) systemd service, so it keeps running after you log out.
#
#   sudo sh nas-hash.sh nas-candidates.txt [unit-name]
#
# Writes nas.b2 (hashes) and nas.b2.err (unreadable files etc.)
# next to the candidates file. The service is gone after it finishes and you
# run "systemctl stop <unit>" (or after a reboot); nothing is installed.
set -eu

if [ "${1:-}" = "--run" ]; then
    # service mode: started by systemd-run below
    xargs -d '\n' -a "$2" b2sum > "$3" 2> "$4"
    exit $?
fi

CAND=$(realpath "${1:?usage: sudo sh nas-hash.sh <name>-candidates.txt [unit-name]}")
UNIT=${2:-dupetrees-b2sum}
SELF=$(realpath "$0")
case "$CAND" in
    *-candidates.txt) OUT=${CAND%-candidates.txt}.b2 ;;
    *) OUT=$CAND.b2 ;;
esac
ERR=$OUT.err
TOTAL=$(wc -l < "$CAND")

if systemctl is-active --quiet "$UNIT" 2>/dev/null; then
    echo "service $UNIT is already running; stop it first: systemctl stop $UNIT" >&2
    exit 1
fi
systemctl reset-failed "$UNIT" 2>/dev/null || true
systemctl stop "$UNIT" 2>/dev/null || true   # clear a finished run that is still listed

# Paths are passed as separate arguments (no shell string), so spaces are fine.
systemd-run --unit="$UNIT" --description="dupetrees: b2sum $(basename "$CAND")" \
    --property=Nice=10 --property=RemainAfterExit=yes \
    /bin/sh "$SELF" --run "$CAND" "$OUT" "$ERR"

cat <<EOF

Started service $UNIT: hashing $TOTAL files from $CAND
  hashes -> $OUT
  errors -> $ERR

Check on it:
  systemctl status $UNIT              # running / active (exited) = done / failed
  echo "\$(wc -l < '$OUT') of $TOTAL"   # progress
  tail -f '$ERR'                      # files that could not be read

Stop it early:     systemctl stop $UNIT
When it is done:   systemctl stop $UNIT   (removes the finished service from the list)

"failed" with exit status 123 just means some files could not be read (see $ERR);
the hashes of everything else are complete. Those files count as unique in dupetrees.
EOF
