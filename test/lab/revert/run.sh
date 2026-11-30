#!/usr/bin/env bash
# Revert to snapshot lab test (VME-29): V1 revert of a raw volume file, V2 revert of a qcow2
# volume file, V3 revert of a raw file whose format record says qcow2 (a volume made from an
# image on a backend with vmstore_qcow2_volumes on, seen with driver 3.0.9).
# V2 needs a new empty volume that is a qcow2 file: 3.0.12 creates every new empty volume raw
# whatever vmstore_qcow2_volumes says (VME-37), so V2 SKIPs with it.
# Runbook: docs/runbooks/revert-lab-test.md
#
# Usage: run.sh <lab.env>
#
# Creates only objects named <PREFIX>-* (two 1 GiB volumes, one snapshot per check run) and
# deletes them on exit, including on failure or Ctrl-C, together with any temporary volume
# Cinder's generic revert made from one of those snapshots and left behind (named after the
# snapshot ID). Writes to volume files directly only for its own volumes (pattern fill).
# Exit: 0 all checks passed (SKIP allowed), 1 a check failed, 2 precheck or setup problem.
set -u
[ -f "${1:-}" ] || { echo "usage: $0 <lab.env>"; exit 2; }
# shellcheck disable=SC1090
. "$1"
for v in CLI_SSH CLI_RC REGION VOLUME_TYPE CINDER_SSH CINDER_VENV CINDER_CONF_DIR PREFIX; do
  [ -n "${!v:-}" ] || { echo "missing $v in $1"; exit 2; }
done
IMAGE_ID=${IMAGE_ID:-}                                          # V3: a volume is made from this image
LOG_SSH=${LOG_SSH:-$CINDER_SSH}                                 # hosts whose cinder-volume log is searched
CINDER_LOG=${CINDER_LOG:-/var/log/pf9/cindervolume-base.log}   # cinder-volume log on those hosts (PCD path)
REV_API=3.40                                                    # Block Storage API version for revert to snapshot

HERE=$(cd "$(dirname "$0")" && pwd)
LAB=$(cd "$HERE/.." && pwd)
RDIR=/root/$PREFIX-lab
START_EPOCH=$(date +%s)
# Host logs use the host's local clock: filter them from the same instant in the host's time zone.
LOG_SINCE="awk -v s=\"\$(date -d @$START_EPOCH '+%Y-%m-%d %H:%M:%S')\" 'substr(\$0,1,19) >= s'"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/$PREFIX-lab.XXXXXX")
exec > >(tee "$OUT/run.log") 2>&1
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15"
UUID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
: > "$OUT/snaps"; : > "$OUT/temps"   # snapshots this run created; temporary volumes seen during a revert

ts() { date -u +%T; }
# ssh reads stdin unless told not to: cli and on never do, so they are safe inside read loops;
# on_in passes a script on stdin.
cli() { $SSH "$CLI_SSH" "source $CLI_RC >/dev/null 2>&1; export OS_REGION_NAME=$REGION; $*" </dev/null 2>&1 | grep -v setlocale; return 0; }
on() { local t=$1; shift; $SSH "$t" "$@" </dev/null 2>&1 | grep -v setlocale; return 0; }
on_in() { local t=$1; shift; $SSH "$t" "$@" 2>&1 | grep -v setlocale; return 0; }
show() { sed 's/^/  cli: /'; }
col() { cut -d' ' -f"$1" <<<"$2"; }   # field N of a space-separated line

# Status from `show` output: the status, "deleted" when the API says it does not exist,
# "unknown" otherwise (CLI or network trouble never counts as a final state).
st_of() { local l; l=$(grep -v '^ *$' <<<"$1" | tail -1)
  if [[ "$l" =~ ^[a-z_-]+$ ]]; then echo "$l"
  elif grep -qiE 'no (volume|snapshot) with a name or id|could not be found|HTTP 404' <<<"$1"; then echo deleted
  else echo unknown; fi; }
vstat() { st_of "$(cli "openstack volume show $1 -f value -c status")"; }
sstat() { st_of "$(cli "openstack volume snapshot show $1 -f value -c status")"; }
wait_st() { # status function, id -> final status ("deleted" when gone)
  local s i
  for ((i = 0; i < 1200; i += 10)); do s=$($1 "$2")
    [[ "$s" =~ ^(creating|downloading|deleting|reverting|restoring|maintenance|attaching|detaching|reserved|unknown)$ ]] || break; sleep 10
  done; echo "$s"; }
new_vol() { # name, create arguments -> volume ID
  local id; id=$(cli "openstack volume create $2 $1 -f value -c id" | tail -1)
  [[ "$id" =~ $UUID_RE ]] || id=$(cli "openstack volume list --name $1 -f value -c ID" | head -1)
  echo "$id"; }

# Cinder record and file checks on CINDER_SSH (helpers shared with the other lab suites).
volrec() { on "$CINDER_SSH" "cd $RDIR && (set +u; set -a; . $CINDER_VENV/cinder.env; set +a; $CINDER_VENV/bin/python volume_record.py --conf-dir $CINDER_CONF_DIR $*)" | grep '^VOL'; }
field() { sed -nE "s/.* $1=([^ ]+).*/\1/p" <<<"$2"; }
record() { field record " $(volrec "$1")"; }   # volume -> its format record (None when absent)
fpath() { local l; l=$(volrec "$1"); [ -n "$l" ] || return 0
  on "$CINDER_SSH" "m=\$(findmnt -n -o TARGET -S '$(field share "$l")' | grep '$CINDER_VENV' | head -1); echo \$m/volume-$(field name_id "$l")" | tail -1; }
finfo() { # file path -> "<raw|qcow2|missing> <bytes> <md5> <first 4 bytes, hex>"
  on "$CINDER_SSH" "p='$1'; [ -e \$p ] || { echo missing 0 - -; exit; }; x=\$(head -c4 \$p | od -An -tx1 | tr -d ' \n'); f=raw; [ \$x = 514649fb ] && f=qcow2; echo \$f \$(stat -c %s \$p) \$(md5sum < \$p | cut -c1-32) \$x" | tail -1; }
# Each check writes a byte pattern in two 64 MiB regions, at 64 MiB (clear of the boot data an
# image volume holds at its start) and at 960 MiB (the end of a 1 GiB volume).
fill() { # path, format, pattern -> regions written (2 when both)
  on "$CINDER_SSH" "qemu-io -f $2 -c 'write -P 0x$3 64M 64M' -c 'write -P 0x$3 960M 64M' '$1' | grep -c '^wrote 67108864/67108864'" | tail -1; }
regions() { # path, format -> the pattern each region holds, "<64M> <960M>" (5a, c3 or none)
  on_in "$CINDER_SSH" "bash -s -- '$1' '$2'" <<'EOF' | tail -1
r=
for off in 64M 960M; do
  p=none
  for c in 5a c3; do
    o=$(qemu-io -r -U -f "$2" -c "read -P 0x$c $off 64M" "$1" 2>&1)
    grep -q '^read 67108864/67108864 bytes' <<<"$o" && ! grep -q 'Pattern verification failed' <<<"$o" && { p=$c; break; }
  done
  r="$r $p"
done
echo "${r# }"
EOF
}
qcheck() { # qcow2 path -> qemu-img check exit code (0 clean)
  on "$CINDER_SSH" "qemu-img check -U -f qcow2 '$1' >/dev/null 2>&1; echo \$?" | tail -1; }

logs_for() { # volume ID, pattern -> matching cinder-volume log lines since the start (no DEBUG)
  local h; for h in $LOG_SSH; do
    on "$h" "$LOG_SINCE $CINDER_LOG 2>/dev/null | grep -a '$1' | grep -av ' DEBUG ' | grep -aE '$2' | sed -E 's/req-[0-9a-f-]+//' | cut -c1-260 | tail -4" | sed "s|^|$h: |"
  done; }
cause() { # volume ID -> the error Cinder logged for its failed revert (directories cut from paths)
  local h; for h in $LOG_SSH; do
    on "$h" "$LOG_SINCE $CINDER_LOG 2>/dev/null | grep -a 'Volume $1 revert to snapshot' | grep -a 'failed with'"
  done | sed -nE 's/.*failed with (.*)/\1/p' | sed -E "s|/[^ ']*/||g" | tail -1 | cut -c1-200; }
temps() { # snapshot IDs -> "<id> <status>" of each volume Cinder's generic revert made from them
  [ $# -gt 0 ] || return 0
  local l s; l=$(cli "openstack volume list --all-projects -f value -c ID -c Name -c Status")
  for s in "$@"; do grep -F "temporary volume created from snapshot $s" <<<"$l" | awk '{print $1, $NF}'; done; }

others() { # every volume and snapshot not created by this run
  cli "openstack volume list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "volume", $1, $NF}' | sort
  cli "openstack volume snapshot list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "snapshot", $1, $NF}' | sort; }
ours() { cli "openstack volume list --all-projects -f value -c Name; openstack volume snapshot list --all-projects -f value -c Name" | grep -c "^$PREFIX-"; }
ours_vols() { cli "openstack volume list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}'; }
running_version() { # driver_version the scheduler reports for pools of BACKEND
  cli "cinder get-pools --detail" | awk -F'|' -v b="@$BACKEND#" '
    {k = $2; v = $3; gsub(/ /, "", k); gsub(/^ +| +$/, "", v)}
    k == "driver_version" {d = v} k == "name" {n = v}
    /^\+/ && n != "" {if (index(n, b)) print d; n = ""; d = ""}' | sort -u | paste -sd' ' -; }
revert_path() { # how the installed driver resolves revert on CINDER_SSH (read-only, the service's Python)
  on_in "$CINDER_SSH" "cd $RDIR && (set +u; set -a; . $CINDER_VENV/cinder.env; set +a; $CINDER_VENV/bin/python -)" <<'EOF' | grep '^PATH' | tail -1
from cinder import objects
objects.register_all()
from cinder.volume.drivers.vmstore.nfs import VmstoreNfsDriver as D
import inspect
def owner(m):
    return inspect.unwrap(getattr(D, m)).__qualname__.split('.')[0]
mixin = any(c.__name__ == 'RevertToSnapshotMixin' for c in D.__mro__)
print('PATH %s %s %s %s' % (D.VERSION, owner('revert_to_snapshot'), owner('_revert_to_snapshot'),
                            'yes' if mixin else 'no'))
EOF
}

raw_only_driver() { # yes, no or unknown: whether the installed driver creates every new empty volume
  # raw whatever vmstore_qcow2_volumes says (VME-37, 3.0.12-rc2 and later: VmstoreNfsDriver defines
  # its own _do_create_volume; 3.0.12-rc1 reports the same version but still honoured the option)
  local r
  r=$(on_in "$CINDER_SSH" "cd / && (set +u; set -a; . $CINDER_VENV/cinder.env; set +a; $CINDER_VENV/bin/python -)" <<'PYEOF' | grep '^RAWONLY' | tail -1
from cinder import objects
objects.register_all()
from cinder.volume.drivers.vmstore.nfs import VmstoreNfsDriver as D
print('RAWONLY %s' % ('yes' if '_do_create_volume' in vars(D) else 'no'))
PYEOF
)
  r=${r#RAWONLY }
  case "$r" in yes | no) echo "$r" ;; *) echo unknown ;; esac; }
opt_on() { case "$(tr '[:upper:]' '[:lower:]' <<<"$1")" in true | 1 | yes | on) return 0 ;; esac; return 1; }

ALL=(V1 V2 V3); RESULTS=(); RC=0
result() { RESULTS+=("$1 | $2 | $3"); echo "  RESULT $1: $2 ($3)"; [ "$2" = FAIL ] && RC=1; return 0; }
setup_failed() { # reason: no check can run
  local t; for t in "${ALL[@]}"; do result "$t" SKIP "not run: $1"; done
  exit 2; }
# Per check: FAILS collects failed sub-checks.
FAILS=
reset_check() { FAILS=; }
fail() { FAILS="${FAILS:+$FAILS; }$1"; }

backend_opt() { # ssh host, option -> "<value> <file>" for [BACKEND], else [backend_defaults]; empty if not set
  on_in "$1" "bash -s -- '$CINDER_CONF_DIR' '$BACKEND' '$2'" <<'EOF' | tail -1
d=$1; b=$2; opt=$3; sec=; def=
for f in "$d"/*.conf; do   # oslo.config reads a config dir in sorted order; the last value wins
  [ -f "$f" ] || continue
  s=
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      \[*) s=${line#[}; s=${s%%]*}; s=$(printf '%s' "$s" | tr -d '[:space:]') ;;
      *=*) k=$(printf '%s' "${line%%=*}" | tr -d '[:space:]')
           [ "$k" = "$opt" ] || continue
           v=$(printf '%s' "${line#*=}" | tr -d '[:space:]')
           [ "$s" = "$b" ] && sec="$v $(basename "$f")"
           [ "$s" = backend_defaults ] && def="$v $(basename "$f")[backend_defaults]" ;;
    esac
  done < "$f"
done
echo "${sec:-$def}"
EOF
}

QCOW2_OPT=?; RAW_ONLY=unknown
precheck() {
  local bad=0 svc h o q
  echo "### precheck $(ts)"
  [ "$(cli "openstack token issue -f value -c id >/dev/null && echo ok")" = ok ] || { echo "  CLI or credentials not working on $CLI_SSH"; exit 2; }
  [[ "$(cli "openstack --os-volume-api-version $REV_API volume type show $VOLUME_TYPE -f value -c id" | tail -1)" =~ $UUID_RE ]] ||
    { echo "  volume type $VOLUME_TYPE not found, or the CLI or Cinder does not accept API $REV_API"; bad=1; }
  cli "cinder --os-volume-api-version $REV_API help revert-to-snapshot" | grep -q 'usage: cinder revert-to-snapshot' ||
    { echo "  'cinder' (python-cinderclient) with revert-to-snapshot (API $REV_API) not working on $CLI_SSH"; bad=1; }
  BACKEND=$(cli "openstack volume type show $VOLUME_TYPE -f json -c properties" | python3 -c 'import json, sys; print((json.load(sys.stdin).get("properties") or {}).get("volume_backend_name", ""))' 2>/dev/null)
  BACKEND=${BACKEND:-$VOLUME_TYPE}
  svc=$(cli "openstack volume service list --service cinder-volume -f value -c Host -c Status -c State" | grep "@$BACKEND enabled up$")
  if [ -n "$svc" ]; then echo "  cinder-volume enabled and up for $BACKEND: $(awk '{print $1}' <<<"$svc" | paste -sd' ' -)"
  else echo "  no cinder-volume service *@$BACKEND enabled and up"; bad=1; fi
  if [ -n "$IMAGE_ID" ]; then
    [ "$(cli "openstack image show $IMAGE_ID -f value -c status" | tail -1)" = active ] || { echo "  image $IMAGE_ID not active"; bad=1; }
  else echo "  IMAGE_ID not set: V3 will SKIP"; fi
  o=$(ours); [ "$o" = 0 ] || { echo "  $o volumes or snapshots named $PREFIX-* already exist: clean them up or change PREFIX"; bad=1; }
  [ -n "$(on "$CINDER_SSH" "command -v qemu-io && command -v qemu-img && test -x $CINDER_VENV/bin/python && test -f $CINDER_VENV/cinder.env && echo ok" | grep -x ok)" ] ||
    { echo "  $CINDER_SSH lacks qemu-io, qemu-img, $CINDER_VENV/bin/python or $CINDER_VENV/cinder.env"; bad=1; }
  # Only this option is read from the config, and only for [BACKEND]: the V2 SKIP line shows it.
  o=$(backend_opt "$CINDER_SSH" vmstore_qcow2_volumes); QCOW2_OPT=${o%% *}
  echo "  [$BACKEND] vmstore_qcow2_volumes = ${o:-not set (driver default False)}"
  QCOW2_OPT=${QCOW2_OPT:-False}
  RAW_ONLY=$(raw_only_driver)
  echo "  installed driver makes every new empty volume raw whatever the option says (3.0.12-rc2 and later): $RAW_ONLY"
  # A refused revert and a Cinder error both leave the volume in error: only the log tells them apart,
  # for V2. V2 needs a qcow2 volume file, which only a driver before 3.0.12-rc2 makes, with the option on.
  o=0; for h in $LOG_SSH; do
    if [ -n "$(on "$h" "test -r $CINDER_LOG && echo ok" | grep -x ok)" ]; then o=$((o + 1))
    else echo "  warning: no readable $CINDER_LOG on $h (set CINDER_LOG); its log lines will be missing"; fi
  done
  if [ "$o" = 0 ]; then
    if ! opt_on "$QCOW2_OPT" || [ "$RAW_ONLY" = yes ]; then
      echo "  warning: no readable cinder-volume log on any LOG_SSH host; V2 cannot run here (no qcow2 volume file) and V1 and V3 do not need it"
    else echo "  no readable cinder-volume log on any LOG_SSH host: V2 needs it (vmstore_qcow2_volumes = $QCOW2_OPT, raw-only driver: $RAW_ONLY)"; bad=1; fi
  fi
  # Two volumes, two snapshots and one temporary volume at a time; quota shown when the CLI reports it.
  q=$(cli "openstack quota show --usage -f value -c Resource -c Limit -c 'In Use'" | awk '($1 == "volumes" || $1 == "snapshots") && $2 >= 0 {printf "%s %d free, ", $1, $2 - $3}')
  [ -n "$q" ] && echo "  project quota: ${q%, } (the run needs 3 volumes and 2 snapshots)"
  [ $bad = 0 ] || exit 2
  echo "  ok"; }

cleanup() {
  echo "=== cleanup $(ts)"
  local ids id s t
  ids=$(ours_vols)
  # Temporary volumes first: VMstore keeps a snapshot while a volume made from it exists.
  # shellcheck disable=SC2046
  for t in $(temps $(cat "$OUT/snaps") | awk '{print $1}'); do s=$(wait_st vstat "$t")
    [[ "$s" == error* || "$s" =~ ^(in-use|maintenance)$ ]] && { echo "  temporary volume $t of this run's revert was $s, resetting to available"; cli "openstack volume set --state available $t"; }
    cli "openstack volume delete $t" | show; echo "  temporary volume $t: $(wait_st vstat "$t")"
  done
  # Snapshots of this run's volumes: the check snapshots, and any backup snapshot Cinder made.
  for id in $ids; do
    for s in $(cli "openstack volume snapshot list --all-projects --volume $id -f value -c ID"); do
      cli "openstack volume snapshot delete $s" | show; echo "  snapshot $s: $(wait_st sstat "$s")"
    done
  done
  for id in $ids; do s=$(wait_st vstat "$id")
    [[ "$s" == error* || "$s" =~ ^(in-use|maintenance)$ ]] && { echo "  $id was $s, resetting to available (test volume)"; cli "openstack volume set --state available $id"; }
    cli "openstack volume delete $id" | show
  done
  for id in $ids; do echo "  volume $id: $(wait_st vstat "$id")"; done
  echo "  left: $(ours) volumes or snapshots named $PREFIX-*"
  on "$CINDER_SSH" "rm -rf $RDIR && echo '  $RDIR removed on $CINDER_SSH'"
  others > "$OUT/others-after.txt"
  if diff -q "$OUT/others-before.txt" "$OUT/others-after.txt" >/dev/null; then echo "  other volumes and snapshots: unchanged"
  else echo "  other volumes or snapshots changed during the run (not by this script; review):"; diff "$OUT/others-before.txt" "$OUT/others-after.txt" | sed 's/^/    /' | head -20; fi
  echo "=== summary"
  local r; for r in ${RESULTS[@]+"${RESULTS[@]}"}; do echo "  $r"; done   # bash 3.2: empty array under set -u
  echo "  log: $OUT/run.log"; }

precheck
others > "$OUT/others-before.txt"
on "$CINDER_SSH" "mkdir -p $RDIR" && scp -q -o BatchMode=yes "$LAB/volume-migration/volume_record.py" "$CINDER_SSH:$RDIR/" ||
  { echo "helper copy failed"; exit 2; }
trap 'rc=$?; [ $rc = 0 ] && rc=$RC; cleanup; exit $rc' EXIT

p=$(revert_path)
echo "  driver on $CINDER_SSH: $(col 2 "$p"); revert_to_snapshot from $(col 3 "$p"), _revert_to_snapshot from $(col 4 "$p"), NfsDriver has RevertToSnapshotMixin: $(col 5 "$p")"
if [ "$(col 3 "$p")" = VmstoreNfsDriver ]; then echo "  revert path: the driver's own revert_to_snapshot decides"
elif [ "$(col 4 "$p")" = RevertToSnapshotMixin ]; then echo "  revert path: Cinder's NFS revert, which reads volume-<id>.info (VMstore volumes have none)"
elif [ -n "$p" ]; then echo "  revert path: Cinder's generic copy for every file (no driver revert)"
else echo "  revert path: unknown (the driver could not be imported on $CINDER_SSH)"; fi

echo "### $(ts) create volumes on $VOLUME_TYPE: one empty (raw with 3.0.12, which ignores vmstore_qcow2_volumes), one from the image"
EMPTY=$(new_vol "$PREFIX-empty" "--size 1 --type $VOLUME_TYPE")
IMG=; [ -n "$IMAGE_ID" ] && IMG=$(new_vol "$PREFIX-image" "--image $IMAGE_ID --size 1 --type $VOLUME_TYPE")
[[ "$EMPTY" =~ $UUID_RE ]] || setup_failed "$PREFIX-empty not created"
[ -z "$IMAGE_ID" ] || [[ "$IMG" =~ $UUID_RE ]] || setup_failed "$PREFIX-image not created"
V1V=; V2V=; V3V=; DESC=
for v in $EMPTY $IMG; do
  s=$(wait_st vstat "$v"); [ "$s" = available ] || setup_failed "volume $v $s"
  p=$(fpath "$v"); f=$(finfo "$p"); r=$(record "$v"); n=empty; [ "$v" = "$IMG" ] && n=image
  echo "  $PREFIX-$n $v: $s, file $(col 1 "$f") $(col 2 "$f") bytes, header $(col 4 "$f"), record ${r:-?}"
  DESC="${DESC:+$DESC; }the $n volume is a $(col 1 "$f") file recorded ${r:-?}"
  # The header decides which check a volume serves; the empty volume is used first.
  case "$(col 1 "$f"):$r" in
    qcow2:*) [ -n "$V2V" ] || V2V=$v ;;
    raw:qcow2) [ -n "$V3V" ] || V3V=$v ;;
    raw:*) [ -n "$V1V" ] || V1V=$v ;;
  esac
done
host=$(cli "openstack volume show $EMPTY -f value -c os-vol-host-attr:host" | tail -1)
v=$(running_version); echo "  served by $host; driver_version reported by cinder-volume: ${v:-unknown}"

SNAP=; AT_SNAP=; BEFORE=; AFTER=; REG=; VS=; SS=; SEEN=
revert_check() { # check, volume -> 0 when the revert ran (sets SNAP AT_SNAP BEFORE AFTER REG VS SS SEEN)
  local c=$1 v=$2 p f n r s name t
  p=$(fpath "$v"); f=$(finfo "$p" | cut -d' ' -f1)
  echo "  volume $v, file $p ($f)"
  n=$(fill "$p" "$f" 5a); echo "  0x5a written to $n/2 regions"
  [ "$n" = 2 ] || { result "$c" FAIL "not tested: pattern 0x5a not written"; return 1; }
  AT_SNAP=$(finfo "$p"); echo "  file at snapshot time: $AT_SNAP"
  name=$PREFIX-$(tr '[:upper:]' '[:lower:]' <<<"$c")-snap
  SNAP=$(cli "openstack volume snapshot create --volume $v $name -f value -c id" | tail -1)
  [[ "$SNAP" =~ $UUID_RE ]] || SNAP=$(cli "openstack volume snapshot list --volume $v -f value -c ID -c Name" | awk -v n="$name" '$2 == n {print $1}' | head -1)
  [ -n "$SNAP" ] && echo "$SNAP" >> "$OUT/snaps"
  s=$([ -n "$SNAP" ] && wait_st sstat "$SNAP"); echo "  snapshot $name $SNAP: ${s:-not created}"
  [ "$s" = available ] || { result "$c" FAIL "not tested: snapshot ${s:-not created}"; return 1; }
  n=$(fill "$p" "$f" c3); BEFORE=$(finfo "$p"); r=$(regions "$p" "$f")
  echo "  0xc3 written to $n/2 regions after the snapshot; file before the revert: $BEFORE, regions $r, record $(record "$v")"
  [ "$n" = 2 ] && [ "$r" = "c3 c3" ] || { result "$c" FAIL "not tested: overwrite after the snapshot failed (regions $r)"; return 1; }
  echo "  revert: cinder --os-volume-api-version $REV_API revert-to-snapshot $SNAP"
  cli "cinder --os-volume-api-version $REV_API revert-to-snapshot $SNAP" | show
  SEEN=
  for ((n = 0; n < 600; n += 5)); do
    VS=$(vstat "$v"); t=$(temps "$SNAP")
    [ -n "$t" ] && { echo "  t+${n}s: volume $VS, temporary volume $t"; for s in $(awk '{print $1}' <<<"$t"); do grep -qx "$s" "$OUT/temps" || echo "$s" >> "$OUT/temps"; SEEN=$s; done; }
    [[ "$VS" =~ ^(reverting|unknown)$ ]] || break; sleep 5
  done
  SS=$(wait_st sstat "$SNAP"); AFTER=$(finfo "$p"); f=$(col 1 "$AFTER")
  REG="none none"; [ "$f" = missing ] || REG=$(regions "$p" "$f")
  echo "  after: volume $VS, snapshot $SS, file $AFTER, regions $REG, record $(record "$v")"
  t=$(temps "$SNAP"); echo "  temporary volume: ${SEEN:-none} seen during the revert, ${t:-none} left"
  logs_for "$v" 'revert|Revert' | sed 's/^/  log /'
  return 0; }

judge_raw() { # check, volume: revert of a raw file
  local c=$1 why m g=
  reset_check
  [ "$VS" = available ] || { why=$(cause "$2"); fail "volume $VS${why:+: $why}"; }
  [ "$REG" = "5a 5a" ] || fail "regions hold $REG, not the snapshot's 5a 5a"
  [ "$(col 2 "$AFTER")" = "$(col 2 "$BEFORE")" ] || fail "size $(col 2 "$BEFORE") -> $(col 2 "$AFTER") bytes"
  [ "$(col 4 "$AFTER")" = "$(col 4 "$BEFORE")" ] || fail "header $(col 4 "$BEFORE") -> $(col 4 "$AFTER")"
  if [ -n "$FAILS" ]; then result "$c" FAIL "$FAILS"; return 0; fi
  m="md5 equals the file at snapshot time"; [ "$(col 3 "$AFTER")" = "$(col 3 "$AT_SNAP")" ] || m="md5 differs from the file at snapshot time"
  [ -n "$SEEN" ] && g=", by Cinder's generic copy"
  result "$c" PASS "reverted: both regions hold the snapshot's 5a, size and header unchanged, $m$g"; }

judge_qcow2() { # volume: revert of a qcow2 file
  local v=$1 c refused why
  c=$(qcheck "$(fpath "$v")"); refused=$(logs_for "$v" "Cannot revert volume $v")
  echo "  qemu-img check rc=$c; refusal in the log: $([ -n "$refused" ] && echo yes || echo no)"
  if [ "$VS" = error ] && [ "$(col 3 "$AFTER")" = "$(col 3 "$BEFORE")" ] && [ "$REG" = "c3 c3" ] && [ "$c" = 0 ] && [ -n "$refused" ]; then
    result V2 PASS "refused: volume error, file unchanged (md5, $(col 2 "$AFTER") bytes, regions c3 c3), qemu-img check clean, the log names the refusal"
    return 0
  fi
  if [ "$VS" = available ] && [ "$REG" = "5a 5a" ] && [ "$c" = 0 ] && [ "$(col 2 "$AFTER")" -ge "$(col 2 "$AT_SNAP")" ]; then
    result V2 PASS "reverted: both regions hold the snapshot's 5a, qemu-img check clean, file not cut ($(col 2 "$AFTER") bytes)"
    return 0
  fi
  reset_check
  [ "$(col 2 "$AFTER")" -lt "$(col 2 "$BEFORE")" ] && fail "file cut short: $(col 2 "$BEFORE") -> $(col 2 "$AFTER") bytes"
  [ "$c" = 0 ] || fail "qemu-img check rc=$c"
  case "$REG" in "5a 5a" | "c3 c3") ;; *) fail "data wrong: regions hold $REG" ;; esac
  if [ "$VS" = error ]; then why=$(cause "$v")
    if [ "$(col 3 "$AFTER")" != "$(col 3 "$BEFORE")" ]; then fail "volume error and the file changed"
    elif [ -z "$refused" ]; then fail "volume error, file unchanged, but not refused by the driver${why:+: $why}"; fi
  elif [ "$VS" = available ] && [ "$REG" = "c3 c3" ]; then fail "volume available but not reverted (regions c3 c3)"
  elif [ "$VS" != available ]; then fail "volume $VS"; fi
  [ -n "$FAILS" ] || fail "volume $VS, regions $REG, qemu-img check rc=$c"
  result V2 FAIL "$FAILS"; }

echo "### V1 $(ts) revert of a raw volume file"
if [ -z "$V1V" ]; then result V1 SKIP "no raw volume file with a raw or no format record: $DESC (the raw file recorded qcow2 is V3)"
elif revert_check V1 "$V1V"; then judge_raw V1 "$V1V"; fi

echo "### V2 $(ts) revert of a qcow2 volume file"
if [ -z "$V2V" ]; then
  if [ "$RAW_ONLY" = yes ]; then why="the installed driver makes them raw whatever vmstore_qcow2_volumes says (here $QCOW2_OPT), as 3.0.12-rc2 and later do"
  elif ! opt_on "$QCOW2_OPT"; then why="vmstore_qcow2_volumes = $QCOW2_OPT, and no driver makes qcow2 volumes with it off"
  elif [ "$RAW_ONLY" = no ]; then why="vmstore_qcow2_volumes = $QCOW2_OPT on $CINDER_SSH, yet the volume is raw (does another host serving $BACKEND set it differently, or run 3.0.12-rc2 or later?)"
  else why="the installed driver could not be read; 3.0.12-rc2 and later make them raw whatever vmstore_qcow2_volumes says (here $QCOW2_OPT)"; fi
  result V2 SKIP "needs a qcow2 volume file, and new empty volumes on $BACKEND are raw files: $DESC. $why, so this suite cannot make one"
elif revert_check V2 "$V2V"; then judge_qcow2 "$V2V"; fi

echo "### V3 $(ts) revert of a raw file recorded qcow2 (volume made from an image)"
if [ -z "$IMAGE_ID" ]; then result V3 SKIP "IMAGE_ID not set in the env file"
elif [ -z "$V3V" ]; then result V3 SKIP "the volume made from the image is not a raw file recorded qcow2: $DESC"
elif revert_check V3 "$V3V"; then judge_raw V3 "$V3V"; fi
