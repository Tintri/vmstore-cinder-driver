#!/usr/bin/env bash
# Basic operations lab test, with a VMstore check at each step: create an empty volume, a
# bootable volume from an image, volumes from a snapshot and clones (same size and larger,
# data checked), snapshot create and delete, boot a VM from a volume, attach / write / detach /
# read back, an over-capacity in-use extend, a detached extend, delete; then leftovers on the
# share, pool statistics, and the VMstore password in the cinder-volume log. Each row names
# the test cases (TC-nn) of the VMstore sanity test plan it covers.
# Runbook: docs/runbooks/basic-ops-lab-test.md
#
# Usage: run.sh <lab.env>
#
# VMstore view: GET /api/v310/virtualDisk?uuid=<volume id> (a volume is "discovered" when its
# virtual disk is listed; "under the VM" when that disk's instanceUuid is the Nova server) and
# GET /api/v310/vm (the instance as a VM). The helper polls with GET requests only, never a
# refresh, so the time measures VMstore with nothing but the driver's own refresh at create.
# A check that times out (DISCOVER_TIMEOUT, GONE_TIMEOUT) is followed by one hypervisor
# refresh on VMstore (REFRESH=hypervisor, the default; logged) and a second look that lasts
# until VIEW_LIMIT s after the step (at least REFRESH_TIMEOUT s): VMstore's full inventory
# runs every 9 minutes and some changes (a deleted detached volume, an attached disk under
# its instance) only show after it, or after the next one when the change came while an
# inventory was running. Each row says which it needed and how long it took.
#
# Creates only objects named <PREFIX>-* (one VM, a private flavor, six volumes, one
# snapshot; IDs recorded at creation) and deletes them on exit, including on failure or
# Ctrl-C. Writes data only into its own volumes: into a detached volume's file (qemu-io on
# CINDER_SSH) and into its attached volume through the VM's QEMU (qemu-io monitor command on
# SRC_COMPUTE_SSH). The hypervisor refreshes are the only other change it makes.
# Exit: 0 all checks passed (SKIP allowed), 1 a check failed, 2 precheck or setup problem.
set -u
[ -f "${1:-}" ] || { echo "usage: $0 <lab.env>"; exit 2; }
# shellcheck disable=SC1090
. "$1"
for v in CLI_SSH CLI_RC REGION AZ SRC_COMPUTE_ID VOLUME_TYPE IMAGE_ID NETWORK_ID PROJECT FLAVOR_RAM_MB \
         CINDER_SSH CINDER_VENV CINDER_CONF_DIR PREFIX; do
  [ -n "${!v:-}" ] || { echo "missing $v in $1"; exit 2; }
done
SRC_COMPUTE_SSH=${SRC_COMPUTE_SSH:-}                            # guest view and writes through the hypervisor (B9, B10)
LOG_SSH=${LOG_SSH:-$CINDER_SSH}                                 # hosts whose cinder-volume log is read
CINDER_LOG=${CINDER_LOG:-/var/log/pf9/cindervolume-base.log}   # cinder-volume log on those hosts (PCD path)
DISCOVER_TIMEOUT=${DISCOVER_TIMEOUT:-120}   # s VMstore gets to show a volume, an attachment or a VM, before a refresh
GONE_TIMEOUT=${GONE_TIMEOUT:-120}           # s VMstore gets to drop a deleted volume or VM, before a refresh
REFRESH=${REFRESH:-hypervisor}              # hypervisor: one hypervisor refresh after a timed-out check; none: never
REFRESH_TIMEOUT=${REFRESH_TIMEOUT:-60}      # s at least to look again after that refresh
VIEW_LIMIT=${VIEW_LIMIT:-1200}              # s from the step to the last look: two 9-minute VMstore inventories, with margin
STATS_TIMEOUT=${STATS_TIMEOUT:-300}         # s for the pool statistics to match the share (B18)
OVERSIZE_GB=${OVERSIZE_GB:-auto}            # B10: size of the in-use extend that must be refused; auto: above the pool's capacity
for v in DISCOVER_TIMEOUT GONE_TIMEOUT REFRESH_TIMEOUT VIEW_LIMIT STATS_TIMEOUT; do
  [[ "${!v}" =~ ^[0-9]+$ ]] || { echo "$v must be a whole number"; exit 2; }
done
[[ "$OVERSIZE_GB" =~ ^([0-9]+|auto)$ ]] || { echo "OVERSIZE_GB must be a whole number or auto"; exit 2; }
case "$REFRESH" in hypervisor | none) ;; *) echo "REFRESH must be hypervisor or none"; exit 2 ;; esac
VOL_API=3.42                                                    # Block Storage API version for in-use extend

HERE=$(cd "$(dirname "$0")" && pwd)
RDIR=/root/$PREFIX-lab
START_EPOCH=$(date +%s)
# Host logs use the host's local clock: filter them from the same instant in the host's time zone.
LOG_SINCE="awk -v s=\"\$(date -d @$START_EPOCH '+%Y-%m-%d %H:%M:%S')\" 'substr(\$0,1,19) >= s'"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/$PREFIX-lab.XXXXXX")
exec > >(tee "$OUT/run.log") 2>&1
# Keepalives: a VMstore check can sit silent on its ssh session for up to VIEW_LIMIT s.
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=6"
UUID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
GIB=1073741824
PAT="5a@0+16M a5@1008M+16M"   # written into B1's file before the snapshot and the clones
HPAT="c3@64M+16M"              # written through the hypervisor while B1 is attached (B9)
ZERO="00@1G+16M"               # the space a larger copy or an extend adds reads zero
# Hosts that get the helper: CINDER_SSH and every LOG_SSH host.
HOSTS=$(printf '%s\n' "$CINDER_SSH" $LOG_SSH | awk 'NF && !seen[$0]++' | paste -sd' ' -)

ts() { date -u +%T; }
cli() { $SSH "$CLI_SSH" "source $CLI_RC >/dev/null 2>&1; export OS_REGION_NAME=$REGION; $*" 2>&1 | grep -v setlocale; return 0; }
on() { local t=$1; shift; $SSH "$t" "$@" 2>&1 | grep -v setlocale; return 0; }
show() { sed 's/^/  cli: /'; }
clean() { tr '|\n' '/ ' | sed 's/  */ /g; s/ *$//' | cut -c1-300; }   # text safe for a summary row

# Status of a volume or snapshot from `show` output: the status, "deleted" when the API says
# it does not exist, "unknown" otherwise (CLI or network trouble never counts as deleted).
# Newer clients say "No Server found for <id>" for a deleted server.
st_of() { local l; l=$(grep -v '^ *$' <<<"$1" | tail -1)
  if [[ "$l" =~ ^[a-z_-]+$ ]]; then echo "$l"
  elif grep -qiE 'no (volume|snapshot|server) with a name or id|no [a-z]+ found for|could not be found|HTTP 404' <<<"$1"; then echo deleted
  else echo unknown; fi; }
vstat() { st_of "$(cli "openstack volume show $1 -f value -c status")"; }
sstat() { st_of "$(cli "openstack volume snapshot show $1 -f value -c status")"; }
vfield() { cli "openstack volume show $1 -f value -c $2 2>/dev/null" | tail -1; }
vsize() { vfield "$1" size; }
vhost() { vfield "$1" os-vol-host-attr:host; }
sfield() { cli "openstack server show $1 -f value -c $2 2>/dev/null" | tail -1; }
wait_vol() { local s i
  for ((i = 0; i < 1200; i += 10)); do s=$(vstat "$1")
    [[ "$s" =~ ^(creating|downloading|extending|deleting|maintenance|attaching|detaching|reserved|unknown)$ ]] || break; sleep 10
  done; echo "$s"; }
wait_snap() { local s i
  for ((i = 0; i < 1200; i += 10)); do s=$(sstat "$1")
    [[ "$s" =~ ^(creating|deleting|unknown)$ ]] || break; sleep 10
  done; echo "$s"; }
wait_server() { # VM, wanted status -> final status (stops early on ERROR)
  local s t i
  for ((i = 0; i < 600; i += 10)); do s=$(sfield "$1" status); t=$(sfield "$1" OS-EXT-STS:task_state)
    { [ "$s" = "$2" ] && [ "$t" = None ]; } && break; [ "$s" = ERROR ] && break; sleep 10
  done; echo "$s"; }
CREATED=$OUT/created.ids   # volume IDs in creation order (a file: new_vol runs in subshells)
new_vol() { # name, create arguments -> volume ID
  local id; id=$(cli "openstack volume create $2 $1 -f value -c id" | tail -1)
  [[ "$id" =~ $UUID_RE ]] || id=$(cli "openstack volume list --name $1 -f value -c ID" | head -1)
  [[ "$id" =~ $UUID_RE ]] && echo "$id" >> "$CREATED"; echo "$id"; }
new_snap() { # name, volume ID -> snapshot ID
  local id; id=$(cli "openstack volume snapshot create --volume $2 $1 -f value -c id" | tail -1)
  [[ "$id" =~ $UUID_RE ]] || id=$(cli "openstack volume snapshot list --name $1 -f value -c ID" | head -1)
  echo "$id"; }
create() { # name, create arguments -> 0 when available; NEWV volume ID (empty if none), NEWS status, NEWT epoch
  NEWV=$(new_vol "$1" "$2"); NEWS="create failed"; NEWT=0
  [[ "$NEWV" =~ $UUID_RE ]] || { NEWV=; echo "  $1: volume create returned no ID"; return 1; }
  NEWS=$(wait_vol "$NEWV"); NEWT=$(date +%s); echo "  $1 $NEWV: $NEWS"
  [ "$NEWS" = available ]; }
# CLI output goes to stderr (still logged) so callers capture only the final status.
attach() { cli "openstack server add volume $VM $1" | show >&2; wait_vol "$1"; }
detach() { cli "openstack server remove volume $VM $1" | show >&2; wait_vol "$1"; }

# basic_lab.py on a helper host: Cinder records, the share, and VMstore through the driver's
# own client (GET only, except `pattern write` and `refresh`).
BACKEND=
helper_on() { local h=$1; shift
  on "$h" "cd $RDIR && (set +u; set -a; . $CINDER_VENV/cinder.env; set +a; PYTHONWARNINGS=ignore $CINDER_VENV/bin/python basic_lab.py --conf-dir $CINDER_CONF_DIR --prefix $PREFIX ${BACKEND:+--backend $BACKEND} $*)"; }
helper() { helper_on "$CINDER_SSH" "$@"; }
snaplab() { on "$CINDER_SSH" "cd $RDIR && (set +u; set -a; . $CINDER_VENV/cinder.env; set +a; $CINDER_VENV/bin/python snapshot_lab.py --conf-dir $CINDER_CONF_DIR --prefix $PREFIX ${BACKEND:+--backend $BACKEND} $*)"; }
field() { sed -nE "s/.* $1=([^ ]+).*/\1/p" <<<"$2" | head -1; }
finfo() { helper file "$@" | grep -E '^(FILE|ERROR)'; }   # FILE <id> exists= name_id= format= size= bytes= path=
nameid() { local n; n=$(field name_id "$(finfo "$1")"); echo "${n:-$1}"; }
pat() { # write|check, volume, region specs... -> "ok" when every region was written or matches
  local o bad; o=$(helper pattern "$@")
  bad=$(grep -E '^(PATTERN|REFUSED|ERROR)' <<<"$o" | grep -v ' ok$' | cut -d' ' -f3- | paste -sd';' -)
  if grep -qx END <<<"$o" && [ -z "$bad" ]; then echo ok; else echo "${bad:-helper failed: ${o:0:200}}"; fi; }
arr() { # snapshot ID -> UUIDs of VMstore snapshots described snapshot-<ID>, or "error"
  local o; o=$(snaplab array-list "$1")
  grep -qx END <<<"$o" || { echo "  array-list $1 failed: $(grep -m1 '^ERROR' <<<"$o" || echo "${o:0:300}")" >&2; echo error; return 0; }
  awk '$1 == "ARRAY" {print $2}' <<<"$o" | paste -sd' ' -; }

# The guest's view, on SRC_COMPUTE_SSH: size of the disk (virsh domblkinfo) and qemu-io
# through the VM's QEMU (monitor command qemu-io on the disk's device), test VM only.
gsize() { # VM, name_id -> bytes, or empty
  [ -n "$SRC_COMPUTE_SSH" ] || return 0
  on "$SRC_COMPUTE_SSH" "t=\$(virsh domblklist $1 --details 2>/dev/null | awk '/volume-$2/ {print \$3; exit}'); [ -n \"\$t\" ] && virsh domblkinfo $1 \$t 2>/dev/null | awk '/^Capacity:/ {print \$2}'" | tail -1; }
hmp() { # VM, name_id, qemu-io command -> DEVICE line and qemu-io output
  on "$SRC_COMPUTE_SSH" "bash -s -- '$1' 'volume-$2' '$3'" <<'EOF' | tr -d '\r'
vm=$1; f=$2; cmd=$3
# A locale the ssh client sends but the host lacks (LC_CTYPE=UTF-8 from macOS) makes virsh
# print "setlocale: ..." on stderr, which would look like an answer below.
export LC_ALL=C
# qemu-io -d needs the device that holds the disk's block backend, which depends on the bus:
# virtio-scsi, IDE and SATA disks hold it on the device libvirt names (the alias); a virtio-blk
# disk (Nova's default) holds it on the alias's child, <alias>/virtio-backend. Ask QEMU first:
# QMP query-block gives each backend's device as a QOM path (qdev; QEMU 2.10 or later). Then
# try the alias and its virtio child. The first candidate that completes the command is used.
q=$(virsh qemu-monitor-command "$vm" '{"execute":"query-block"}' 2>/dev/null | python3 -c '
import json, sys
try:
    blocks = json.load(sys.stdin).get("return", [])
except ValueError:
    blocks = []
for block in blocks:
    inserted = block.get("inserted") or {}
    names = [inserted.get("file") or "", (inserted.get("image") or {}).get("filename") or ""]
    if block.get("qdev") and any(sys.argv[1] in name for name in names):
        print(block["qdev"])
        break
' "$f" 2>/dev/null)
a=$(virsh dumpxml "$vm" 2>/dev/null | awk -v f="$f" '
  /<disk / {d = 1; s = 0; a = ""}
  d && /<source / && index($0, f) {s = 1}
  d && /<alias name=/ {a = $0; sub(/.*<alias name=./, "", a); sub(/[^a-zA-Z0-9_-].*/, "", a)}
  /<\/disk>/ {if (s && a != "") {print a; exit} d = 0}')
[ -n "$q$a" ] || { echo "ERROR no disk $f in domain $vm"; exit 0; }
# Where the report goes depends on the QEMU version: some answer on the monitor, others
# (QEMU 8.2, for one) print it on QEMU's stdout, which libvirt keeps in the domain log. An
# error (wrong device) always comes back on the monitor. So: a device that gives an error is
# skipped; the first one that answers with a report, or with nothing, ran the command, and an
# empty answer is looked up in the domain log's new lines.
dom=$(virsh domname "$vm" 2>/dev/null) || dom=; dom=${dom:-$vm}
log=/var/log/libvirt/qemu/$dom.log
re='(wrote|read) [0-9]+/[0-9]+ bytes'
r=; d=; src=none
for c in $q ${a:+$a $a/virtio-backend}; do
  d=$c; n0=0; [ -r "$log" ] && n0=$(wc -l <"$log")
  r=$(virsh qemu-monitor-command "$vm" --hmp "qemu-io -d $c \"$cmd\"" 2>&1 | grep -v '^setlocale: ')
  if grep -qE "$re|Pattern verification failed" <<<"$r"; then src=monitor; break; fi
  [ -z "$(tr -d '[:space:]' <<<"$r")" ] || continue
  if [ -r "$log" ]; then
    src="domain log $log"
    for _ in $(seq 1 20); do
      r=$(tail -n +"$((n0 + 1))" "$log" | grep -E 'bytes at offset|Pattern verification failed|failed: |ops; ')
      grep -qE "$re" <<<"$r" && break
      sleep 0.5
    done
  fi
  break
done
echo "DEVICE $d${q:+ (query-block: $q)}"; echo "REPORT $src"; echo "$r"
EOF
}
hmp_ok() { # hmp output, bytes -> 0 when the write or read of that many bytes completed and matched
  ! grep -q 'Pattern verification failed' <<<"$1" && grep -qE "(wrote|read) $2/$2 bytes" <<<"$1"; }
hmp_quiet() { # hmp output -> 0 when the command ran without an error but QEMU's report was not found
  [ -z "$(grep -vE '^(DEVICE|REPORT) ' <<<"$1" | tr -d '[:space:]')" ]; }

# What the driver logged for volumes since START: hypervisor refreshes it sent (at create, or
# after a virtual disk lookup that found nothing) and failed lookups.
LOG_OK=0
drv_log() { # volume IDs -> one phrase
  [ "$LOG_OK" = 1 ] || { echo "driver log not read"; return 0; }
  local h c a b d n=0 m=0 f=0 re; re=$(printf '%s|' "$@"); re=${re%|}
  for h in $LOG_SSH; do
    c=$(on "$h" "$LOG_SINCE $CINDER_LOG 2>/dev/null | grep -aE '$re' | awk '/Refreshing hypervisor for volume/ {r++} /VirtualDisk for .* not found/ {m++} /hypervisor refresh failed/ {f++} END {print r + 0, m + 0, f + 0}'" | tail -1)
    [[ "$c" =~ ^[0-9]+\ [0-9]+\ [0-9]+$ ]] || continue
    read -r a b d <<<"$c"; n=$((n + a)); m=$((m + b)); f=$((f + d))
  done
  echo "driver sent $n refresh(es)$([ "$f" -gt 0 ] && echo ", $f failed"), $m disk lookup(s) found nothing"; }

# VMstore view. view <kind> <since epoch> <helper options> <IDs...>: wait without any refresh
# for every ID to reach the state, then (REFRESH=hypervisor) one hypervisor refresh and a second
# look until VIEW_LIMIT s after the step. Returns 0 when all reached it; VIEW says how, for the row.
REFRESHES=0; VIEW=
view_what() { local x
  case "$1" in
    seen) x="VMstore lists it" ;; under) x="VMstore shows it under the instance VM" ;; gone) x="VMstore no longer lists it" ;;
    vm-seen) x="VMstore lists the instance as a VM" ;; vm-gone) x="VMstore no longer lists the VM" ;;
  esac
  if [ "$2" -gt 1 ]; then case "$1" in gone) x="VMstore lists none of the $2" ;; *) x=${x/ it/ all $2} ;; esac; fi
  echo "$x"; }
view_time() { awk '$1 == "WAIT" && $4 == "ok" {s = $5; sub(/^s=/, "", s); if (s + 0 > m) m = s + 0; if ($6 != "first=yes") l = 1}
  END {if (l) printf "after %d s", m; else printf "at the first check, %d s", m}' <<<"$1"; }
view_last() { awk '$1 == "WAIT" && $4 != "ok" {$1 = $2 = $3 = $4 = $5 = ""; sub(/^ +/, ""); print; exit}' <<<"$1" | clean; }
view_secs() { awk '$1 == "WAIT" && $4 == "ok" {s = $5; sub(/^s=/, "", s); if (s + 0 > m) m = s + 0} END {print m + 0}' <<<"$1"; }
view_left() { # kind -> what the IDs that missed still look like
  case "$1" in gone | vm-gone) echo "still listed" ;; under) echo "not under the instance" ;; *) echo "not listed" ;; esac; }
view() {
  local kind=$1 since=$2 opts=$3 tmo o miss r t left how n
  shift 3
  tmo=$DISCOVER_TIMEOUT; case "$kind" in *gone) tmo=$GONE_TIMEOUT ;; esac
  # shellcheck disable=SC2086  # $opts holds zero or two words
  o=$(helper --timeout "$tmo" --since "$since" $opts wait "$kind" "$@")
  grep -E '^(WAIT|ERROR)' <<<"$o" | sed 's/^/  vmstore: /'
  grep -qx END <<<"$o" || { VIEW="VMstore check failed ($(grep -m1 '^ERROR' <<<"$o" | clean))"; return 1; }
  miss=$(awk '$1 == "WAIT" && $4 != "ok" {print $3}' <<<"$o" | paste -sd' ' -)
  [ -z "$miss" ] && { VIEW="$(view_what "$kind" $#) with no refresh from this run ($(view_time "$o"))"; return 0; }
  if [ "$REFRESH" = hypervisor ]; then
    echo "  $(ts) not within $tmo s: hypervisor refresh on VMstore"
    r=$(helper refresh); grep -E '^(REFRESH|ERROR)' <<<"$r" | sed 's/^/  vmstore: /'
    REFRESHES=$((REFRESHES + 1))
    if ! grep -qx END <<<"$r" || grep -q ' error=' <<<"$r"; then
      VIEW="expected: $(view_what "$kind" $#); not within $tmo s, and the hypervisor refresh failed ($(grep -m1 -E 'error=|^ERROR' <<<"$r" | clean))"; return 1
    fi
    how="after a hypervisor refresh at $(($(date +%s) - since)) s"
  else how="with no refresh from this run (REFRESH=none)"; fi
  t=$(date +%s); left=$((since + VIEW_LIMIT - t)); [ "$left" -ge "$REFRESH_TIMEOUT" ] || left=$REFRESH_TIMEOUT
  echo "  $(ts) looking again for up to $left s (VMstore's full inventory runs every 9 minutes)"
  # shellcheck disable=SC2086  # $opts and $miss are lists of words
  o=$(helper --timeout "$left" --since "$since" $opts wait "$kind" $miss)
  grep -E '^(WAIT|ERROR)' <<<"$o" | sed 's/^/  vmstore, second look: /'
  if grep -qx END <<<"$o" && [ -z "$(awk '$1 == "WAIT" && $4 != "ok"' <<<"$o")" ]; then
    VIEW="$(view_what "$kind" $#) only $how (not within $tmo s; at $(view_secs "$o") s after the step)"; return 0
  fi
  n=$(awk '$1 == "WAIT" && $4 != "ok"' <<<"$o" | wc -l | tr -d ' ')
  VIEW="expected: $(view_what "$kind" $#); not reached within $(($(date +%s) - since)) s of the step, $how ($n of $# $(view_left "$kind"): $(view_last "$o"))"; return 1; }

running_version() { # driver_version the scheduler reports for pools of BACKEND (needs python-cinderclient)
  cli "cinder get-pools --detail" | awk -F'|' -v b="@$BACKEND#" '
    {k = $2; v = $3; gsub(/ /, "", k); gsub(/^ +| +$/, "", v)}
    k == "driver_version" {d = v} k == "name" {n = v}
    /^\+/ && n != "" {if (index(n, b)) print d; n = ""; d = ""}' | sort -u | paste -sd' ' -; }
pool_stats() { # -> "<pool> <total_volumes> <provisioned_capacity_gb>" per pool of BACKEND
  cli "cinder get-pools --detail" | awk -F'|' -v b="@$BACKEND#" '
    {k = $2; v = $3; gsub(/ /, "", k); gsub(/^ +| +$/, "", v)}
    k == "total_volumes" {t = v} k == "provisioned_capacity_gb" {p = v} k == "name" {n = v}
    /^\+/ && n != "" {if (index(n, b)) print n, (t == "" ? "-" : t), (p == "" ? "-" : p); n = ""; t = ""; p = ""}'; }
ours() { cli "openstack server list --all-projects -f value -c Name; openstack volume list --all-projects -f value -c Name; openstack volume snapshot list --all-projects -f value -c Name; openstack flavor list --all -f value -c Name" | grep -c "^$PREFIX-"; }
others() { # every server, volume and snapshot not created by this run
  cli "openstack server list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "server", $1, $NF}' | sort
  cli "openstack volume list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "volume", $1, $NF}' | sort
  cli "openstack volume snapshot list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "snapshot", $1, $NF}' | sort; }

RESULTS=(); RC=0; NPASS=0; NFAIL=0; NSKIP=0
result() { local why; why=$(clean <<<"$3"); RESULTS+=("$1 | $2 | $why"); echo "  RESULT $1: $2 ($why)"
  case "$2" in PASS) NPASS=$((NPASS + 1)) ;; SKIP) NSKIP=$((NSKIP + 1)) ;; *) NFAIL=$((NFAIL + 1)); RC=1 ;; esac; return 0; }
# Per check: FAILS collects failed sub-checks, NOTES the sub-checks this lab cannot run.
FAILS=; NOTES=
reset_check() { FAILS=; NOTES=; }
fail() { FAILS="${FAILS:+$FAILS; }$1"; }
note() { NOTES="${NOTES:+$NOTES, }$1"; }
judge() { # row, test cases, what passed
  if [ -n "$FAILS" ]; then result "$1" FAIL "$2: $FAILS"
  else result "$1" PASS "$2: $3${NOTES:+; not checked: $NOTES}"; fi; }

precheck() {
  local bad=0 svc h o
  echo "### precheck $(ts)"
  [ "$(cli "openstack token issue -f value -c id >/dev/null && echo ok")" = ok ] || { echo "  CLI or credentials not working on $CLI_SSH"; exit 2; }
  [[ "$(cli "openstack --os-volume-api-version $VOL_API volume type show $VOLUME_TYPE -f value -c id" | tail -1)" =~ $UUID_RE ]] ||
    { echo "  volume type $VOLUME_TYPE not found, or the CLI or Cinder does not accept API $VOL_API"; bad=1; }
  BACKEND=$(cli "openstack volume type show $VOLUME_TYPE -f json -c properties" | python3 -c 'import json, sys; print((json.load(sys.stdin).get("properties") or {}).get("volume_backend_name", ""))' 2>/dev/null)
  BACKEND=${BACKEND:-$VOLUME_TYPE}
  svc=$(cli "openstack volume service list --service cinder-volume -f value -c Host -c Status -c State" | grep "@$BACKEND enabled up$")
  if [ -n "$svc" ]; then echo "  cinder-volume enabled and up for $BACKEND: $(awk '{print $1}' <<<"$svc" | paste -sd' ' -)"
  else echo "  no cinder-volume service *@$BACKEND enabled and up"; bad=1; fi
  grep -q "^$SRC_COMPUTE_ID enabled up$" <<<"$(cli "openstack compute service list --service nova-compute -f value -c Host -c Status -c State")" ||
    { echo "  nova-compute $SRC_COMPUTE_ID is not enabled and up"; bad=1; }
  [ "$(cli "openstack image show $IMAGE_ID -f value -c status" | tail -1)" = active ] || { echo "  image $IMAGE_ID not active"; bad=1; }
  [ "$(cli "openstack network show $NETWORK_ID -f value -c status" | tail -1)" = ACTIVE ] || { echo "  network $NETWORK_ID not ACTIVE"; bad=1; }
  o=$(ours); [ "$o" = 0 ] || { echo "  $o objects named $PREFIX-* already exist: clean them up or change PREFIX"; bad=1; }
  [ -n "$(on "$CINDER_SSH" "command -v qemu-io && command -v qemu-img && test -x $CINDER_VENV/bin/python && test -f $CINDER_VENV/cinder.env && test -d $CINDER_CONF_DIR && echo ok" | grep -x ok)" ] ||
    { echo "  $CINDER_SSH lacks qemu-io, qemu-img, $CINDER_VENV/bin/python, $CINDER_VENV/cinder.env or $CINDER_CONF_DIR"; bad=1; }
  for h in $HOSTS; do
    [ "$h" = "$CINDER_SSH" ] && continue
    [ -n "$(on "$h" "test -x $CINDER_VENV/bin/python && test -f $CINDER_VENV/cinder.env && echo ok" | grep -x ok)" ] ||
      { echo "  LOG_SSH host $h lacks $CINDER_VENV/bin/python or $CINDER_VENV/cinder.env (B19 runs the helper there)"; bad=1; }
  done
  if [ -n "$SRC_COMPUTE_SSH" ]; then
    [ -n "$(on "$SRC_COMPUTE_SSH" "command -v virsh && echo ok" | grep -x ok)" ] || { echo "  $SRC_COMPUTE_SSH has no virsh"; bad=1; }
  else echo "  SRC_COMPUTE_SSH not set: B9 and B10 check neither the guest's disk size nor data written through the hypervisor"; fi
  for h in $LOG_SSH; do
    if [ -n "$(on "$h" "test -r $CINDER_LOG && echo ok" | grep -x ok)" ]; then LOG_OK=1
    else echo "  warning: no readable $CINDER_LOG on $h (set CINDER_LOG): driver refresh counts and B19 miss that host"; fi
  done
  echo "  VMstore checks: DISCOVER_TIMEOUT=$DISCOVER_TIMEOUT s, GONE_TIMEOUT=$GONE_TIMEOUT s, REFRESH=$REFRESH, then looking until VIEW_LIMIT=$VIEW_LIMIT s after the step (at least $REFRESH_TIMEOUT s)"
  [ $bad = 0 ] || exit 2
  echo "  ok"
}

E=; I=; S=; VM=; FLV=; V4=; V5=; V6=; V7=
E_OK=0; I_OK=0; S_OK=0; PAT_OK=0; VM_OK=0; ATT=0; HMPW=0
delete_ours() { # every <PREFIX>-* server, volume, snapshot and flavor
  # Volumes newest first (clones and volumes from the snapshot before their source), then the
  # snapshot: VMstore refuses to delete a snapshot a volume made from it still uses. A volume
  # that still has a snapshot is refused by Cinder and deleted in the next round.
  local ids id s a order
  for id in $(cli "openstack server list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}'); do
    cli "openstack server delete --wait $id" | show; echo "  server $id deleted"
  done
  for _ in 1 2 3; do
    ids=$(cli "openstack volume list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}')
    order=$( { [ -f "$CREATED" ] && awk '{a[NR] = $0} END {for (i = NR; i > 0; i--) print a[i]}' "$CREATED"; echo "$ids"; } |
      awk -v keep="$(echo $ids)" 'BEGIN {n = split(keep, k, " "); for (i = 1; i <= n; i++) ok[k[i]] = 1} ok[$1] && !seen[$1]++')
    for id in $order; do s=$(wait_vol "$id")
      if [[ "$s" =~ ^(in-use|attaching|reserved)$ ]]; then
        for a in $(cli "openstack --os-volume-api-version 3.27 volume attachment list --all-projects -f value -c ID -c 'Volume ID'" | awk -v v="$id" '$2 == v {print $1}'); do
          echo "  removing leftover attachment $a of $id"; cli "openstack --os-volume-api-version 3.27 volume attachment delete $a" | show
        done; s=$(wait_vol "$id")
      fi
      [[ "$s" == error* || "$s" =~ ^(in-use|attaching|reserved|maintenance)$ ]] && { echo "  $id was $s, resetting to available (test volume)"; cli "openstack volume set --state available $id"; }
      cli "openstack volume delete $id" | show; echo "  volume $id: $(wait_vol "$id")"
    done
    ids=$(cli "openstack volume snapshot list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}')
    for id in $ids; do s=$(wait_snap "$id")
      [[ "$s" == error* ]] && cli "openstack volume snapshot set --state available $id"
      cli "openstack volume snapshot delete $id" | show; echo "  snapshot $id: $(wait_snap "$id")"
    done
    [ "$(cli "openstack volume list --all-projects -f value -c Name" | grep -c "^$PREFIX-")" = 0 ] && break
  done
  for id in $(cli "openstack flavor list --all -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}'); do
    cli "openstack flavor delete $id" | show; echo "  flavor $id deleted"
  done
  echo "  left: $(ours) objects named $PREFIX-*"; }
cleanup() {
  echo "=== cleanup $(ts)"
  local a h r
  delete_ours
  # The VMstore snapshot of the run's snapshot, if it outlived it (B14 reports it).
  if [ -n "$S" ] && [ -n "$BACKEND" ]; then a=$(arr "$S")
    case "$a" in
      "" | error) ;;
      *) echo "  VMstore snapshot(s) $a of test snapshot $S still on the array: deleting"
         snaplab array-delete "$S" | grep -E '^(DELETED|ERROR|REFUSED)' | sed 's/^/    /' ;;
    esac
  fi
  for h in $HOSTS; do on "$h" "rm -rf $RDIR && echo '  $RDIR removed on $h'"; done
  others > "$OUT/others-after.txt"
  if diff -q "$OUT/others-before.txt" "$OUT/others-after.txt" >/dev/null; then echo "  other servers, volumes and snapshots: unchanged"
  else echo "  other servers, volumes or snapshots changed during the run (not by this script; an image cache volume Cinder made for B2 shows here; review):"
    diff "$OUT/others-before.txt" "$OUT/others-after.txt" | sed 's/^/    /' | head -20; fi
  echo "=== summary: $NPASS PASS, $NFAIL FAIL, $NSKIP SKIP; hypervisor refreshes asked of VMstore: $REFRESHES"
  for r in ${RESULTS[@]+"${RESULTS[@]}"}; do echo "  $r"; done
  echo "  log: $OUT/run.log"
}

# ---------------------------------------------------------------- rows
check_new() { # volume, GB, epoch Cinder showed it available, region specs ("" = none): file, data, VMstore
  local v=$1 gb=$2 t=$3 specs=$4 f p z
  z=$(vsize "$v"); [ "$z" = "$gb" ] || fail "Cinder size ${z:-?} GB, expected $gb"
  f=$(finfo "$v"); echo "  $f"
  if [ "$(field exists "$f")" != yes ]; then fail "no file on the share ($(clean <<<"${f:0:160}"))"
  elif [ "$(field size "$f")" != $((gb * GIB)) ]; then fail "file is $(field size "$f") bytes, expected $((gb * GIB))"; fi
  if [ -n "$specs" ]; then
    # shellcheck disable=SC2086  # specs is a list of words
    p=$(pat check "$v" $specs); echo "  data ($specs): $p"; [ "$p" = ok ] || fail "data: $p"
  fi
  view seen "$t" "" "$v" || fail "$VIEW"; }

b1() {
  local tc="TC-08, TC-30"
  echo "### B1 $(ts) create an empty volume (1 GB)"
  reset_check
  if ! create "$PREFIX-empty" "--size 1 --type $VOLUME_TYPE"; then E=$NEWV; result B1 FAIL "$tc: volume $NEWS after create"; return; fi
  E=$NEWV; E_OK=1
  local host b; host=$(vhost "$E"); b=${host#*@}; b=${b%%#*}
  if [ -n "$b" ] && [ "$b" != "$BACKEND" ]; then echo "  volume host $host: backend section $b (not $BACKEND); using it"; BACKEND=$b; fi
  echo "  host $host"
  check_new "$E" 1 "$NEWT" ""
  judge B1 "$tc" "available, 1 GiB file on the share; $VIEW; $(drv_log "$E")"; }

b2() {
  local tc="TC-09, TC-30" b
  echo "### B2 $(ts) create a bootable volume from image $IMAGE_ID (1 GB)"
  reset_check
  if ! create "$PREFIX-image" "--image $IMAGE_ID --size 1 --type $VOLUME_TYPE --bootable"; then I=$NEWV; result B2 FAIL "$tc: volume $NEWS after create"; return; fi
  I=$NEWV; I_OK=1
  b=$(vfield "$I" bootable); [[ "$b" =~ ^(true|True)$ ]] || fail "bootable is ${b:-?}"
  check_new "$I" 1 "$NEWT" ""
  judge B2 "$tc" "available and bootable, 1 GiB file; $VIEW; $(drv_log "$I")"; }

b3() {
  local tc="TC-12, TC-34" s p a i t
  echo "### B3 $(ts) snapshot of $PREFIX-empty"
  reset_check
  [ "$E_OK" = 1 ] || { result B3 FAIL "$tc: not tested: no volume (B1)"; return; }
  S=$(new_snap "$PREFIX-snap" "$E"); [[ "$S" =~ $UUID_RE ]] || { S=; result B3 FAIL "$tc: snapshot create returned no ID"; return; }
  s=$(wait_snap "$S"); echo "  snapshot $S: $s"
  [ "$s" = available ] || { result B3 FAIL "$tc: snapshot $s after create"; return; }
  S_OK=1; t=$(date +%s)
  p=$(snaplab snapshot "$S" | sed -nE 's/^SNAP .* provider_id=([^ ]*) .*/\1/p')
  # A new VMstore snapshot is listed once VMstore synced its inventory (every few seconds).
  for ((i = 0; i < 12; i++)); do a=$(arr "$S"); [ -n "$a" ] && [ "$a" != error ] && break; sleep 5; done
  echo "  Cinder provider_id=${p:-?}, VMstore snapshot(s) described snapshot-$S: [$a]"
  if [ "$a" = error ] || [ -z "$a" ]; then fail "no VMstore snapshot described snapshot-<id> [$a]"
  elif [ "$a" != "$p" ]; then fail "provider_id ${p:-?} is not the VMstore snapshot [$a]"; fi
  judge B3 "$tc" "snapshot of a volume VMstore lists: available; VMstore snapshot snapshot-<id> exists and is its provider_id (listed within $(( $(date +%s) - t )) s)"; }

copy_row() { # row, test cases, name, what, create arguments, GB, needs: snap | src
  local row=$1 tc=$2 name=$3 what=$4 args=$5 gb=$6 specs=''
  echo "### $row $(ts) $what"
  reset_check; NEWV=
  if [ "$7" = snap ] && [ "$S_OK" != 1 ]; then result "$row" FAIL "$tc: not tested: no snapshot (B3)"; return; fi
  if [ "$7" = src ] && [ "$E_OK" != 1 ]; then result "$row" FAIL "$tc: not tested: no source volume (B1)"; return; fi
  if ! create "$name" "$args"; then result "$row" FAIL "$tc: volume $NEWS after create"; return; fi
  if [ "$PAT_OK" = 1 ]; then specs=$PAT; [ "$gb" -gt 1 ] && specs="$specs $ZERO"
  else fail "data not checked: the pattern could not be written into $PREFIX-empty"; fi
  check_new "$NEWV" "$gb" "$NEWT" "$specs"
  judge "$row" "$tc" "available, $gb GiB in Cinder and on the share, data matches the source$([ "$gb" -gt 1 ] && echo ', added space reads zero'); $VIEW; $(drv_log "$NEWV")"; }

b8() {
  local tc="TC-11, TC-29, TC-31" s h t v1='' v2=''
  echo "### B8 $(ts) boot VM $PREFIX-vm from $PREFIX-image on $SRC_COMPUTE_ID"
  reset_check
  [ "$I_OK" = 1 ] || { result B8 FAIL "$tc: not tested: no image volume (B2)"; return; }
  VM=$(cli "openstack server create --flavor $FLV --volume $I --network $NETWORK_ID --availability-zone $AZ:$SRC_COMPUTE_ID --wait $PREFIX-vm -f value -c id" | tail -1)
  [[ "$VM" =~ $UUID_RE ]] || VM=$(cli "openstack server list --all-projects --name '^$PREFIX-vm\$' -f value -c ID" | head -1)
  [ -n "$VM" ] || { result B8 FAIL "$tc: VM create failed"; return; }
  s=$(wait_server "$VM" ACTIVE); h=$(sfield "$VM" OS-EXT-SRV-ATTR:host); echo "  vm $VM: $s on $h"
  [ "$s" = ACTIVE ] || { result B8 FAIL "$tc: VM $s: $(sfield "$VM" fault | clean)"; return; }
  VM_OK=1; t=$(date +%s)
  [ "$h" = "$SRC_COMPUTE_ID" ] || fail "VM is on $h, not $SRC_COMPUTE_ID"
  if view under "$t" "--instance $VM" "$I"; then v1=$VIEW; else fail "boot volume: $VIEW"; fi
  if view vm-seen "$t" "--name $PREFIX-vm" "$VM"; then v2=$VIEW; else fail "instance: $VIEW"; fi
  judge B8 "$tc" "VM ACTIVE on its boot volume; boot volume: $v1; instance: $v2"; }

b9() {
  local tc="TC-10, TC-31" s g o t n v='' specs=''
  echo "### B9 $(ts) attach $PREFIX-empty to the VM, write through the hypervisor, detach, read it back"
  reset_check
  [ "$VM_OK" = 1 ] || { result B9 FAIL "$tc: not tested: no VM (B8)"; return; }
  [ "$E_OK" = 1 ] || { result B9 FAIL "$tc: not tested: no volume (B1)"; return; }
  s=$(attach "$E"); echo "  attach: $s"; [ "$s" = in-use ] || { result B9 FAIL "$tc: attach ended $s"; return; }
  ATT=1; t=$(date +%s); n=$(nameid "$E")
  if [ -n "$SRC_COMPUTE_SSH" ]; then
    g=$(gsize "$VM" "$n"); echo "  disk size the guest sees (virsh domblkinfo): ${g:-not found}"
    [ "$g" = "$GIB" ] || fail "guest sees ${g:-no disk}, expected $GIB bytes"
    o=$(hmp "$VM" "$n" "write -P 0xc3 64M 16M"); sed 's/^/  qemu-io in the VM: /' <<<"$o"
    if hmp_ok "$o" 16777216; then HMPW=1
    elif hmp_quiet "$o"; then HMPW=1; note "QEMU's report of the write (not on the monitor nor in the domain log; the file check after detach decides)"
    else fail "write through the hypervisor failed ($(grep -vE '^(DEVICE|REPORT) ' <<<"$o" | head -2 | clean))"; fi
  else note "guest disk size and data through the hypervisor (no SRC_COMPUTE_SSH)"; fi
  if view under "$t" "--instance $VM" "$E"; then v=$VIEW; else fail "$VIEW"; fi
  s=$(detach "$E"); echo "  detach: $s"
  if [ "$s" != available ]; then fail "detach ended $s"; judge B9 "$tc" "-"; return; fi
  ATT=0
  [ "$PAT_OK" = 1 ] && specs=$PAT; [ "$HMPW" = 1 ] && specs="$specs $HPAT"
  if [ -n "$specs" ]; then
    # shellcheck disable=SC2086  # specs is a list of words
    o=$(pat check "$E" $specs); echo "  file after detach ($specs): $o"; [ "$o" = ok ] || fail "file after detach: $o"
  fi
  s=$(attach "$E"); echo "  next attach: $s"
  if [ "$s" != in-use ]; then fail "next attach ended $s"
  else ATT=1
    if [ "$HMPW" = 1 ]; then
      o=$(hmp "$VM" "$n" "read -P 0xc3 64M 16M"); sed 's/^/  qemu-io in the VM: /' <<<"$o"
      if hmp_ok "$o" 16777216; then :
      elif hmp_quiet "$o"; then note "the read back through the next attach (QEMU's report not on the monitor nor in the domain log)"
      else fail "next attach does not read the data back ($(grep -vE '^(DEVICE|REPORT) ' <<<"$o" | head -2 | clean))"; fi
    fi
  fi
  judge B9 "$tc" "attach and detach; guest sees 1 GiB; data written through the hypervisor read back from the file after detach and through the next attach; $v"; }

# The pool a volume is on, as Cinder's scheduler sees it: one line of key=value words.
pool_caps() { # volume ID -> "online=.. total=.. free=.. prov=.. ratio=.. thin=.. reserved=.." or nothing
  local host; host=$(cli "openstack volume show $1 -f value -c os-vol-host-attr:host" | tail -1)
  cli "openstack volume backend pool list --long -f json" | python3 -c '
import json, sys
text = sys.stdin.read()
try:
    pools = json.JSONDecoder().raw_decode(text[text.index("["):])[0]
except ValueError:
    pools = []
keys = (("online", "online_extend_support"), ("total", "total_capacity_gb"),
        ("free", "free_capacity_gb"), ("prov", "provisioned_capacity_gb"),
        ("ratio", "max_over_subscription_ratio"), ("thin", "thin_provisioning_support"),
        ("reserved", "reserved_percentage"))
for pool in pools:
    if pool.get("Name") == sys.argv[1]:
        caps = pool.get("Capabilities") or {}
        print(" ".join("%s=%s" % (k, "".join(str(caps.get(c, "-")).split())) for k, c in keys))
        break
' "$host" 2>/dev/null; }

# B10 needs an extend the scheduler must refuse for capacity. Cinder's capacity filter refuses
# a thin pool when (provisioned + size) / total > max_over_subscription_ratio, a thick one when
# size > free. Cinder's capabilities filter refuses EVERY attached extend on a backend that
# reports online_extend_support False (drivers before 3.0.12), whatever the size: then the
# row cannot test capacity and is SKIP. OVERSIZE_GB=auto sizes the extend above total * ratio.
oversize() { # pool caps, current size -> new size in GB, or "skip <reason>"
  local caps=$1 before=$2 online total ratio thin
  online=$(field online " $caps"); total=$(field total " $caps"); ratio=$(field ratio " $caps"); thin=$(field thin " $caps")
  if [ "$online" = False ]; then
    echo "skip the backend reports online_extend_support False: Cinder's scheduler refuses every extend of an attached volume there (drivers before 3.0.12), so the capacity check is not reached"; return; fi
  if [ "$OVERSIZE_GB" != auto ]; then echo "$OVERSIZE_GB"; return; fi
  [ -n "$caps" ] || { echo "skip the volume's pool was not found in openstack volume backend pool list (OVERSIZE_GB=<size> sets the size)"; return; }
  [[ "$total" =~ ^[0-9]+(\.[0-9]+)?$ ]] || { echo "skip the pool reports total_capacity_gb $total: no size is over its capacity"; return; }
  if [ "$thin" != True ]; then ratio=1
  elif ! [[ "$ratio" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "skip the pool reports max_over_subscription_ratio $ratio, which the scheduler computes itself: set OVERSIZE_GB above its limit"; return; fi
  awk -v t="$total" -v r="$ratio" -v b="$before" 'BEGIN {if (r < 1) r = 1; printf "%d\n", b + int(t * r) + 2}'; }

b10() {
  local tc=TC-16 o s z f g m before why caps size limit
  echo "### B10 $(ts) in-use extend of $PREFIX-empty beyond its pool's capacity (must be refused)"
  [ "$ATT" = 1 ] || { result B10 FAIL "$tc: not tested: volume not attached (B9)"; return; }
  before=$(vsize "$E"); caps=$(pool_caps "$E"); echo "  pool, as the scheduler sees it: ${caps:-not found}"
  size=$(oversize "$caps" "$before")
  if [[ "$size" == skip* ]]; then result B10 SKIP "$tc: ${size#skip }"; return; fi
  limit="OVERSIZE_GB"; [ "$OVERSIZE_GB" = auto ] && limit="total_capacity_gb $(field total " $caps") x max_over_subscription_ratio $(field ratio " $caps")"
  echo "  extend to $size GB (above $limit)"
  o=$(cli "openstack --os-volume-api-version $VOL_API volume set --size $size $E"); [ -n "$o" ] && show <<<"$o"
  s=$(wait_vol "$E"); z=$(vsize "$E"); f=$(field size "$(finfo "$E")"); g=$(gsize "$VM" "$(nameid "$E")")
  m=$(cli "openstack --os-volume-api-version 3.3 volume message list -f value -c 'Resource UUID' -c 'User Message'" | awk -v r="$E" '$1 == r {$1 = ""; print}' | head -1)
  [ -n "$m" ] && echo "  user message:$m"
  echo "  after: volume $s, $z GB, file $f bytes, guest ${g:-not checked}"
  if [ "$s" = in-use ] && [ "$z" = "$before" ] && [ "$f" = $((before * GIB)) ] && { [ -z "$g" ] || [ "$g" = $((before * GIB)) ]; }; then
    if [ -n "$o" ]; then why="refused by the API ($(head -1 <<<"$o" | cut -c1-140))"
    elif [ -n "$m" ]; then why="refused after the request ($(cut -c1-140 <<<"$m"))"
    else why="not applied, with neither an error nor a user message"; fi
    result B10 PASS "$tc: extend to $size GB (above $limit) $why; volume stays in-use at $before GB, file$([ -n "$g" ] && echo ' and guest') unchanged"
  else result B10 FAIL "$tc: extend to $size GB (above $limit) left volume $s, $z GB, file $f bytes$([ -n "$g" ] && echo ", guest $g bytes")"; fi; }

b11() {
  local tc="no TC, extend" s t specs=$ZERO
  echo "### B11 $(ts) extend $PREFIX-empty, detached, 1 -> 2 GB"
  reset_check
  { [ "$E_OK" = 1 ] && [ "$ATT" = 0 ]; } || { result B11 FAIL "$tc: not tested: no detached volume (B1, B9)"; return; }
  s=$(vstat "$E"); [ "$s" = available ] || { result B11 FAIL "$tc: not tested: $PREFIX-empty is $s"; return; }
  [ "$PAT_OK" = 1 ] && specs="$PAT $specs"; [ "$HMPW" = 1 ] && specs="$specs $HPAT"
  cli "openstack volume set --size 2 $E" | show
  s=$(wait_vol "$E"); t=$(date +%s); echo "  $E: $s"
  [ "$s" = available ] || fail "volume $s after extend"
  check_new "$E" 2 "$t" "$specs"
  judge B11 "$tc" "2 GiB in Cinder and on the share, data kept, added space reads zero; $VIEW"; }

b12() {
  local tc=TC-32 s t
  echo "### B12 $(ts) delete the VM"
  reset_check
  [ "$VM_OK" = 1 ] || { result B12 FAIL "$tc: not tested: no VM (B8)"; return; }
  cli "openstack server delete --wait $VM" | show
  s=$(st_of "$(cli "openstack server show $VM -f value -c status")"); t=$(date +%s); echo "  vm $VM: $s"
  [ "$s" = deleted ] || { result B12 FAIL "$tc: VM $s after delete"; return; }
  VM_OK=0
  view vm-gone "$t" "--name $PREFIX-vm" "$VM" || fail "$VIEW"
  judge B12 "$tc" "Nova deleted it; $VIEW"; }

del_row() { # row, test cases, what, volume IDs...
  local row=$1 tc=$2 what=$3 id s t f n
  shift 3
  echo "### $row $(ts) delete $what"
  reset_check
  [ $# -gt 0 ] || { result "$row" FAIL "$tc: not tested: no volume to delete (create failed)"; return; }
  for id in "$@"; do cli "openstack volume delete $id" | show; done
  for id in "$@"; do s=$(wait_vol "$id"); echo "  $id: $s"; [ "$s" = deleted ] || fail "$id ended $s"; done
  t=$(date +%s)
  f=$(finfo "$@"); sed 's/^/  /' <<<"$f"
  n=$(grep -c ' exists=yes' <<<"$f")
  if ! grep -q '^FILE' <<<"$f"; then fail "share not checked ($(clean <<<"${f:0:160}"))"
  elif [ "$n" != 0 ]; then fail "$n file(s) still on the share"; fi
  view gone "$t" "" "$@" || fail "$VIEW"
  judge "$row" "$tc" "deleted in Cinder, $([ $# -gt 1 ] && echo "all $# files" || echo 'file') gone from the share; $VIEW"; }

b13() {
  local ids=() v
  for v in "$V7" "$V6" "$V5" "$V4"; do [ -n "$v" ] && ids+=("$v"); done
  del_row B13 TC-32 "the clones and the volumes from the snapshot" ${ids[@]+"${ids[@]}"}; }

b14() {
  local tc="no TC, snapshot delete" s a i
  echo "### B14 $(ts) delete the snapshot"
  [ "$S_OK" = 1 ] || { result B14 FAIL "$tc: not tested: no snapshot (B3)"; return; }
  cli "openstack volume snapshot delete $S" | show
  s=$(wait_snap "$S")
  for ((i = 0; i < 12; i++)); do a=$(arr "$S"); [ -z "$a" ] && break; sleep 5; done
  echo "  after delete: Cinder $s, VMstore [$a]"
  if [ "$s" = deleted ] && [ -z "$a" ]; then result B14 PASS "$tc: deleted in Cinder, VMstore snapshot gone"
  else result B14 FAIL "$tc: Cinder $s, VMstore [$a]"; fi; }

b17() {
  local tc=TC-23 o new old
  echo "### B17 $(ts) temporary clone directories (*-vol-*, clone-*) at the share root"
  o=$(helper share); grep -E '^(SHARE|TMP|ERROR)' <<<"$o" | sed 's/^/  /'
  grep -qx END <<<"$o" || { result B17 FAIL "$tc: share not read ($(grep -m1 '^ERROR' <<<"$o" | clean))"; return; }
  grep '^TMP' <<<"$o" | sort > "$OUT/tmp-after.txt"
  new=$(comm -13 "$OUT/tmp-before.txt" "$OUT/tmp-after.txt" | sed 's/^TMP //' | paste -sd' ' -)
  old=$(wc -l < "$OUT/tmp-before.txt" | tr -d ' ')
  if [ -z "$new" ]; then result B17 PASS "$tc: none left by this run ($old there before it, not counted)"
  else result B17 FAIL "$tc: left by this run: $new"; fi; }

b18() {
  local tc=TC-28 i sh n g pools bad=x
  echo "### B18 $(ts) pool statistics (cinder get-pools --detail) against the share"
  for ((i = 0; i <= STATS_TIMEOUT; i += 30)); do
    [ "$i" -gt 0 ] && sleep 30
    sh=$(helper share | grep '^SHARE'); pools=$(pool_stats)
    [ -n "$pools" ] || { result B18 SKIP "$tc: cinder get-pools --detail lists no pool of $BACKEND (python-cinderclient on $CLI_SSH?)"; return; }
    n=$(field volumes "$sh"); g=$(field provisioned_gb "$sh")
    [ -n "$n" ] || { result B18 FAIL "$tc: share not read"; return; }
    bad=$(awk -v n="$n" -v g="$g" '{d = $3 - g; if (d < 0) d = -d; if ($2 != n || $3 == "-" || d > 0.011) print}' <<<"$pools")
    echo "  $(ts) share: $n volume files, $g GiB; pools (name, total_volumes, provisioned_capacity_gb): $(paste -sd';' - <<<"$pools")"
    [ -z "$bad" ] && break
  done
  if [ -z "$bad" ]; then result B18 PASS "$tc: every pool of $BACKEND reports total_volumes $n and provisioned_capacity_gb $g, as the share holds ($n volume files, $g GiB)"
  else result B18 FAIL "$tc: share holds $n volume files, $g GiB; after $STATS_TIMEOUT s the pools still report: $(awk '{print $2 " volumes, " $3 " GiB"}' <<<"$bad" | paste -sd';' -)"; fi; }

b19() {
  local tc=TC-19 h o c r d tot=0 run=0 dbg=0 read=0 why=
  echo "### B19 $(ts) the backend's VMstore password in the cinder-volume log (lines counted on the host; never printed)"
  for h in $LOG_SSH; do
    o=$(helper_on "$h" --since "$START_EPOCH" password-log "$CINDER_LOG" | grep -E '^(PWLOG|ERROR)')
    echo "  $h: ${o:-no answer}"
    if ! grep -q '^PWLOG count=[0-9]' <<<"$o"; then why="${why:+$why; }$h: $(clean <<<"${o:-no answer}")"; continue; fi
    read=$((read + 1)); c=$(field count "$o"); r=$(field run "$o"); d=$(field debug_run "$o")
    tot=$((tot + c)); run=$((run + r)); dbg=$((dbg + d))
  done
  if [ "$read" = 0 ]; then result B19 SKIP "$tc: no log checked ($why)"
  elif [ "$tot" -gt 0 ]; then result B19 FAIL "$tc: $tot log line(s) hold the password, $run of them written during this run (find them on the host; this run never prints the value)"
  elif [ "$dbg" = 0 ]; then result B19 SKIP "$tc: no line holds the password, but the log has no DEBUG line since the start (debug off), so this says little: run again with debug on"
  else result B19 PASS "$tc: no line of the cinder-volume log holds the password; debug on ($dbg DEBUG lines during the run)${why:+; not read: $why}"; fi; }

# ---------------------------------------------------------------- run
precheck
others > "$OUT/others-before.txt"
for h in $HOSTS; do
  on "$h" "mkdir -p $RDIR" && scp -q -o BatchMode=yes "$HERE/basic_lab.py" "$HERE/../snapshots/snapshot_lab.py" "$h:$RDIR/" ||
    { echo "helper copy to $h failed"; for x in $HOSTS; do on "$x" "rm -rf $RDIR"; done; exit 2; }
done
# shellcheck disable=SC2154  # rc is assigned inside the trap string
trap 'rc=$?; [ $rc = 0 ] && rc=$RC; cleanup; exit $rc' EXIT

echo "### $(ts) VMstore, driver and share before the run"
o=$(helper appliance-info); grep -E '^(APPLIANCE|ERROR)' <<<"$o" | sed 's/^/  /'
{ grep -qx END <<<"$o" && ! grep -q ' error=' <<<"$o"; } || { echo "  VMstore not reachable with the driver's client and the [$BACKEND] settings on $CINDER_SSH"; exit 2; }
[ "$(field openstack_managers "$o")" = 0 ] && echo "  warning: VMstore has no OpenStack hypervisor manager: it cannot map volumes to Cinder, and REFRESH has nothing to refresh"
helper driver-version | grep '^VERSION' | sed "s|^|  installed on $CINDER_SSH: |"
v=$(running_version); echo "  driver_version reported by cinder-volume: ${v:-unknown (cinder get-pools not available)}"
o=$(helper share); grep -E '^(SHARE|ERROR)' <<<"$o" | sed 's/^/  /'
grep -qx END <<<"$o" || { echo "  share of [$BACKEND] not readable on $CINDER_SSH"; exit 2; }
grep '^TMP' <<<"$o" | sort > "$OUT/tmp-before.txt"
echo "  temporary clone directories at the share root: $(wc -l < "$OUT/tmp-before.txt" | tr -d ' ') (not this run's)"
FLV=$(cli "openstack flavor create --ram $FLAVOR_RAM_MB --vcpus 1 --disk 0 --private --project $PROJECT $PREFIX-flavor -f value -c id" | tail -1)
[[ "$FLV" =~ ^[0-9a-zA-Z-]+$ ]] || { echo "  flavor create failed"; exit 2; }

b1
b2
if [ "$E_OK" = 1 ]; then
  echo "### $(ts) data pattern into $PREFIX-empty, detached (16 MiB of 0x5a at 0, of 0xa5 at 1008 MiB)"
  # shellcheck disable=SC2086  # PAT is a list of words
  p=$(pat write "$E" $PAT); echo "  $p"; [ "$p" = ok ] && PAT_OK=1
fi
b3
copy_row B4 TC-12 "$PREFIX-from-snap" "volume from the snapshot (1 GB)" "--snapshot $S --size 1" 1 snap; V4=$NEWV
copy_row B5 TC-14 "$PREFIX-from-snap-2g" "larger volume from the snapshot (2 GB)" "--snapshot $S --size 2" 2 snap; V5=$NEWV
copy_row B6 "TC-13, TC-34" "$PREFIX-clone" "clone of $PREFIX-empty (1 GB)" "--source $E --size 1" 1 src; V6=$NEWV
copy_row B7 TC-14 "$PREFIX-clone-2g" "larger clone of $PREFIX-empty (2 GB)" "--source $E --size 2" 2 src; V7=$NEWV
b8
b9
b10
if [ "$ATT" = 1 ]; then
  echo "### $(ts) detach $PREFIX-empty"; s=$(detach "$E"); echo "  $s"; [ "$s" = available ] && ATT=0
fi
b11
b12
if [ -n "$I" ]; then echo "### $(ts) $PREFIX-image after the VM is gone: $(wait_vol "$I")"; fi
b13
b14
if [ -n "$I" ]; then del_row B15 TC-32 "$PREFIX-image (the VM's boot volume)" "$I"; else del_row B15 TC-32 "$PREFIX-image"; fi
if [ -n "$E" ]; then del_row B16 "TC-08, TC-32" "$PREFIX-empty" "$E"; else del_row B16 "TC-08, TC-32" "$PREFIX-empty"; fi
b17
b18
b19
