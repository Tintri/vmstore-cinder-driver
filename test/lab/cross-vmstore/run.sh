#!/usr/bin/env bash
# Cross-VMstore lab test: operations across two VMstore backends, A (VOLUME_TYPE) and B
# (VOLUME_TYPE_B). Covers the cross-VMstore cases of a VMstore engineer's sanity test plan
# (each row's reason starts with its TC id) and retype across and within backends:
#   X1     TC-18: volume on B from a snapshot on A, cross_backend_clone_use_repl_path false
#   X2     TC-18: the same with the option on and a VMstore replication path from A to B
#   X3     TC-18: the same with the option on and no replication path
#   X4     TC-26 (a), TC-35: detached retype A to B (on-demand migration) of a raw volume
#   X5     TC-39: snapshot and clone of the migrated volume on B
#   X6     TC-40: the same volume back, B to A
#   X7     TC-40: a volume created from an image, A to B
#   X8     TC-40: that volume back, B to A
#   X9     retype to a second type on A with --retype-policy never: no copy
#   X10    TC-26 (b): migration of a qcow2 volume file refused
#   X11    TC-26 (c): migration to a destination reporting vmstore_qcow2_volumes True refused
#   X12    retype of an attached volume, A to B: Nova swaps it under a running VM
#   X13    leftovers: no temporary migration volume in Cinder or on either share
# Two different VMstores is the preferred setup; two backends on one VMstore work too. The
# header and every retype row say which case ran.
# Runbook: docs/runbooks/cross-vmstore-lab-test.md
#
# Usage: run.sh <lab.env>
#
# Creates only objects named <PREFIX>-* (volumes, snapshots, one VM, a private flavor and,
# without VOLUME_TYPE_A2, a private volume type; IDs recorded) and deletes them on exit,
# including on failure or Ctrl-C. Other objects are never modified. The helper on the
# cinder-volume hosts only reads (Cinder records, the share's root, VMstore GETs).
# Exit: 0 all checks passed (SKIP allowed), 1 a check failed, 2 precheck or setup problem.
set -u
[ -f "${1:-}" ] || { echo "usage: $0 <lab.env>"; exit 2; }
# shellcheck disable=SC1090
. "$1"
for v in CLI_SSH CLI_RC REGION VOLUME_TYPE VOLUME_TYPE_B CINDER_SSH CINDER_VENV CINDER_CONF_DIR IMAGE_ID PREFIX; do
  [ -n "${!v:-}" ] || { echo "missing $v in $1"; exit 2; }
done
CINDER_SSH_B=${CINDER_SSH_B:-$CINDER_SSH}              # cinder-volume host of B: helper and file checks
CINDER_VENV_B=${CINDER_VENV_B:-$CINDER_VENV}
CINDER_CONF_DIR_B=${CINDER_CONF_DIR_B:-$CINDER_CONF_DIR}
LOG_SSH=${LOG_SSH:-$CINDER_SSH}                        # cinder-volume hosts of A whose log is searched
if [ "$CINDER_SSH_B" = "$CINDER_SSH" ]; then LOG_SSH_B=${LOG_SSH_B:-$LOG_SSH}; else LOG_SSH_B=${LOG_SSH_B:-$CINDER_SSH_B}; fi
CINDER_LOG=${CINDER_LOG:-/var/log/pf9/cindervolume-base.log}
VOLUME_TYPE_A2=${VOLUME_TYPE_A2:-}                     # optional second type on A (X9)
RAW_VOLUME_GB=${RAW_VOLUME_GB:-2}                      # size of the raw volume of X4 to X6, 1 to 10
IMAGE_VOLUME_GB=${IMAGE_VOLUME_GB:-1}                  # size of the image volumes (X7, X8, VM boot)
REPL_PATH_OPTION=${REPL_PATH_OPTION:-off}              # on: B has cross_backend_clone_use_repl_path true
VD_WAIT=${VD_WAIT:-120}                                # seconds to wait for VMstore to show a disk
REFRESH=${REFRESH:-hypervisor}                         # then one hypervisor refresh on that VMstore (none: no refresh)
VIEW_LIMIT=${VIEW_LIMIT:-1200}                         # and look until this many s: two 9-minute VMstore inventories, with margin
INUSE=${INUSE:-on}                                     # off: X12 SKIP (no VM)
CONFIG_DRIVE=${CONFIG_DRIVE:-true}                     # false: the guest reads its user data from metadata
NETWORK_ID=${NETWORK_ID:-}; AZ=${AZ:-}; SRC_COMPUTE_ID=${SRC_COMPUTE_ID:-}
FLAVOR_RAM_MB=${FLAVOR_RAM_MB:-256}

HERE=$(cd "$(dirname "$0")" && pwd)
RDIR=/root/$PREFIX-lab
START_EPOCH=$(date +%s); START=$(date -u '+%Y-%m-%d %H:%M:%S')
# Host logs use the host's local clock: filter them from the same instant in the host's time zone.
LOG_SINCE="awk -v s=\"\$(date -d @$START_EPOCH '+%Y-%m-%d %H:%M:%S')\" 'substr(\$0,1,19) >= s'"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/$PREFIX-lab.XXXXXX")
# tee ignores Ctrl-C, so the log keeps the cleanup that follows it.
exec > >(trap '' INT TERM; exec tee "$OUT/run.log") 2>&1
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15"
UUID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
: > "$OUT/ids"

ts() { date -u +%T; }
# ssh reads stdin unless told not to: cli and on never do; on_in passes a script on stdin.
cli() { $SSH "$CLI_SSH" "source $CLI_RC >/dev/null 2>&1; export OS_REGION_NAME=$REGION; $*" </dev/null 2>&1 | grep -v setlocale; return 0; }
on() { local t=$1; shift; $SSH "$t" "$@" </dev/null 2>&1 | grep -v setlocale; return 0; }
on_in() { local t=$1; shift; $SSH "$t" "$@" 2>&1 | grep -v setlocale; return 0; }
show() { sed 's/^/  cli: /'; }
field() { sed -nE "s/.* $1=([^ ]+).*/\1/p" <<<" $2" | head -1; }
uniq_words() { local w out=; for w in "$@"; do case " $out " in *" $w "*) ;; *) out="${out:+$out }$w" ;; esac; done; echo "$out"; }
# shellcheck disable=SC2086  # host lists are space separated on purpose
LOG_ALL=$(uniq_words $LOG_SSH $LOG_SSH_B)
HELPER_HOSTS=$(uniq_words "$CINDER_SSH" "$CINDER_SSH_B")

# Sides: A is VOLUME_TYPE's backend, B is VOLUME_TYPE_B's. SEC_* are the backend sections.
SEC_A=; SEC_B=
sec_of() { if [ "$1" = B ]; then echo "$SEC_B"; else echo "$SEC_A"; fi; }
type_of() { if [ "$1" = B ]; then echo "$VOLUME_TYPE_B"; else echo "$VOLUME_TYPE"; fi; }
ssh_of() { if [ "$1" = B ]; then echo "$CINDER_SSH_B"; else echo "$CINDER_SSH"; fi; }
side_of() { case "$1" in "$SEC_A") echo A ;; "$SEC_B") echo B ;; *) echo - ;; esac; }
other_side() { if [ "$1" = B ]; then echo A; else echo B; fi; }

# Cinder state from the API. One JSON parse, so a CLI warning never shifts a field.
vinfo() { # volume ID -> "<status> <migstat> <section> <type> <attached server IDs or ->"
  cli "openstack volume show $1 -f json" | python3 -c '
import json, sys
t = sys.stdin.read()
try:
    d = json.JSONDecoder().raw_decode(t[t.index("{"):])[0]
except ValueError:
    low = t.lower()
    gone = any(s in low for s in ("no volume with a name or id", "could not be found", "http 404"))
    print(("deleted" if gone else "unknown") + " - - - -")
    sys.exit()
sec = (d.get("os-vol-host-attr:host") or "").partition("@")[2].partition("#")[0]
srv = ",".join(a.get("server_id") or "?" for a in d.get("attachments") or []) or "-"
print(d.get("status") or "unknown", d.get("os-vol-mig-status-attr:migstat") or "None", sec or "-",
      "_".join(str(d.get("type") or "-").split()), srv)'; }
vstat() { local x; x=$(vinfo "$1"); echo "${x%% *}"; }
wait_vol() { local s i
  for ((i = 0; i < 1800; i += 10)); do s=$(vstat "$1")
    [[ "$s" =~ ^(creating|downloading|deleting|extending|maintenance|retyping|attaching|detaching|reserved|uploading|unknown)$ ]] || break; sleep 10
  done; echo "$s"; }
wait_moved() { # volume ID -> vinfo once no retype or migration is in progress and it has settled (at most an hour)
  # Cinder ends a migration in several writes (records swapped, then status and migration
  # status, attachments last), and a read between them looks final: in-use, migration None,
  # no attachment. Settled means the same answer twice, 10 s apart.
  local x p= s m i
  for ((i = 0; i < 3600; i += 10)); do x=$(vinfo "$1"); s=${x%% *}; m=$(cut -d' ' -f2 <<<"$x")
    if [[ "$s" =~ ^(retyping|maintenance|unknown|attaching|detaching|reserved)$ ]] || [[ "$m" =~ ^(starting|migrating|completing)$ ]]; then p=; sleep 10; continue; fi
    [ "$x" = "$p" ] && break
    p=$x; sleep 10
  done; echo "$x"; }
st_of() { local l; l=$(grep -v '^ *$' <<<"$1" | tail -1)
  if [[ "$l" =~ ^[a-z_-]+$ ]]; then echo "$l"
  elif grep -qiE 'no snapshot with a name or id|could not be found|HTTP 404' <<<"$1"; then echo deleted
  else echo unknown; fi; }
sstat() { st_of "$(cli "openstack volume snapshot show $1 -f value -c status")"; }
wait_snap() { local s i
  for ((i = 0; i < 1200; i += 10)); do s=$(sstat "$1")
    [[ "$s" =~ ^(creating|deleting|unmanaging|backing-up|restoring|unknown)$ ]] || break; sleep 10
  done; echo "$s"; }
new_vol() { # name, create arguments -> volume ID (empty when the create failed)
  local id; id=$(cli "openstack volume create $2 $1 -f value -c id" | tail -1)
  [[ "$id" =~ $UUID_RE ]] || id=$(cli "openstack volume list --all-projects --name $1 -f value -c ID" | head -1)
  [[ "$id" =~ $UUID_RE ]] || { echo "  $1: create failed" >&2; return 0; }
  echo "$id" >> "$OUT/ids"; echo "$id"; }
new_snap() { # name, volume ID -> snapshot ID
  local id; id=$(cli "openstack volume snapshot create --volume $2 $1 -f value -c id" | tail -1)
  [[ "$id" =~ $UUID_RE ]] || id=$(cli "openstack volume snapshot list --all-projects --name $1 -f value -c ID" | head -1)
  [[ "$id" =~ $UUID_RE ]] && echo "$id"; return 0; }
snap_ok() { [[ "$1" =~ $UUID_RE ]] || { echo "  snapshot create returned no ID"; return 1; }
  local s; s=$(wait_snap "$1"); echo "  snapshot $1: $s"; [ "$s" = available ]; }
umsg() { # resource ID -> its newest Cinder user message
  cli "openstack --os-volume-api-version 3.3 volume message list -f value -c 'Resource UUID' -c 'User Message'" |
    awk -v r="$1" '$1 == r {$1 = ""; sub(/^ /, ""); print; exit}'; }
logs_for() { # ID, hosts (default every log host) -> cinder-volume log lines (no DEBUG) for it since START
  local h
  for h in ${2:-$LOG_ALL}; do
    on "$h" "$LOG_SINCE $CINDER_LOG 2>/dev/null | grep -a '$1' | grep -av ' DEBUG ' | sed -E 's/req-[0-9a-f-]+//' | cut -c1-300 | tail -8" | sed "s|^|    $h: |"
  done; }

# Helper on a side's cinder-volume host: Cinder records, file paths, VMstore GETs.
HELPER_OK=0
helper() { # side, cross_lab.py arguments -> its tagged lines
  local h v c
  if [ "$1" = B ]; then h=$CINDER_SSH_B v=$CINDER_VENV_B c=$CINDER_CONF_DIR_B; else h=$CINDER_SSH v=$CINDER_VENV c=$CINDER_CONF_DIR; fi
  shift
  on "$h" "cd $RDIR && (set +u; set -a; . $v/cinder.env; set +a; PYTHONWARNINGS=ignore $v/bin/python cross_lab.py --conf-dir $c --prefix $PREFIX $*)"; }
vrec() { # volume ID -> the helper's VOL line plus side=<A|B>, read on the host of the side it is on
  local s; s=$(side_of "$(vinfo "$1" | cut -d' ' -f3)"); [ "$s" = - ] && s=A
  helper "$s" volume "$1" | grep -m1 '^VOL' | sed "s/\$/ side=$s/"; }

# File checks on a side's cinder-volume host (the share is mounted there). Reads are direct,
# so the NFS client cache never answers for a file another host wrote.
fsum() { on "$(ssh_of "$1")" "if [ -f '$2' ]; then dd if='$2' bs=4M iflag=direct 2>/dev/null | md5sum | cut -c1-32; else echo missing; fi" | tail -1; }
rsum() { on "$(ssh_of "$1")" "dd if='$2' bs=1M skip=1 count=16 iflag=direct 2>/dev/null | md5sum | cut -c1-32" | tail -1; }
ffmt() { on "$(ssh_of "$1")" "qemu-img info -U '$2' 2>/dev/null | awk -F': ' '/^file format:/ {print \$2; exit}'" | tail -1; }
fstat() { on "$(ssh_of "$1")" "stat -c '%i %Y %s' '$2' 2>/dev/null || echo missing" | tail -1; }
fill() { # side, path, format, pattern byte, size GiB -> 0 when 16 MiB at the start, middle and end were written
  local n m=$(($5 * 512)) e=$(($5 * 1024 - 16))
  n=$(on "$(ssh_of "$1")" "qemu-io -f $3 -c 'write -P $4 0 16M' -c 'write -P $4 ${m}M 16M' -c 'write -P $4 ${e}M 16M' '$2'" | grep -c '^wrote 16777216/16777216 bytes')
  [ "$n" = 3 ]; }
P_SIDE=; P_PATH=; P_FMT=; P_NID=
prep() { # volume ID -> sets P_SIDE, P_PATH, P_FMT (qemu-img info -U), P_NID; 1 when the file cannot be read
  local l; P_SIDE=; P_PATH=; P_FMT=; P_NID=
  l=$(vrec "$1"); P_SIDE=$(field side "$l"); P_PATH=$(field path "$l"); P_NID=$(field name_id "$l")
  if [ -z "$P_PATH" ] || [ "$P_PATH" = - ]; then
    echo "  $1: no file path (${l:-no record}); is the share mounted on $(ssh_of "${P_SIDE:-A}")?"; return 1
  fi
  P_FMT=$(ffmt "$P_SIDE" "$P_PATH"); echo "  $1: ${P_FMT:-unreadable} file on $P_SIDE ($P_PATH)"; [ -n "$P_FMT" ]; }

VMSTORES="VMstore identity unknown"
# VMstore maps a moved file to the volume ID at its full inventory (every 9 minutes; a change
# made while one runs waits for the next). So: look for VD_WAIT s, then one hypervisor refresh
# on that VMstore (REFRESH=hypervisor; logged), then look until VIEW_LIMIT s.
vd_check() { # side, volume ID -> "found after <n> s[ (only after ...)] (path <p>)", "not found after <n> s..." or "error: ..."
  local o l n t0=$SECONDS lim=$VD_WAIT rf=
  while :; do
    o=$(helper "$1" vd --backend "$(sec_of "$1")" "$2")
    grep -qx END <<<"$o" || { echo "error: $(grep -m1 '^ERROR' <<<"$o" || echo "${o:0:200}")"; return 0; }
    l=$(grep -m1 '^VD' <<<"$o"); n=$(field found "$l")
    if [ "${n:-0}" -ge 1 ]; then echo "found after $((SECONDS - t0)) s${rf:+ (only $rf; not within $VD_WAIT s)} (path $(field path "$l"))"; return 0; fi
    if [ $((SECONDS - t0)) -ge "$lim" ]; then
      if [ -z "$rf" ] && [ "$REFRESH" = hypervisor ]; then
        echo "  $(ts) VMstore $1: not within $VD_WAIT s: hypervisor refresh" >&2
        helper "$1" refresh --backend "$(sec_of "$1")" | grep -E '^(REFRESH|ERROR)' | sed 's/^/    vmstore: /' >&2
        rf="after a hypervisor refresh at $((SECONDS - t0)) s"; lim=$VIEW_LIMIT; continue
      fi
      echo "not found after $((SECONDS - t0)) s${rf:+ ($rf)}"; return 0
    fi
    sleep 15
  done; }
temps_of() { # volume ID -> live Cinder records of temporary migration volumes for it
  helper A records --since $((START_EPOCH - 600)) |
    awk -v m=" migration=target:$1 " '$1 == "REC" && index($0, m) && / deleted=False/ {print $2}' | paste -sd' ' -; }
after_move() { # volume ID, side it left, its name_id there -> what is left behind (empty: nothing)
  local i t f
  for ((i = 0; i < 180; i += 15)); do
    t=$(temps_of "$1")
    f=$(helper "$2" files --backend "$(sec_of "$2")" "$3" | awk '$1 == "FILE" {print $3}' | paste -sd' ' -)
    [ -z "$t$f" ] && return 0
    sleep 15
  done
  echo "${t:+temporary volume record(s) $t}${t:+${f:+; }}${f:+on the share of $2: $f}"; }
copy_path() { # volume ID -> how the driver of the source moved it, from the cinder-volume logs
  local l; l=$(logs_for "$1")
  if grep -q 'stays on VMstore share' <<<"$l"; then echo "no copy (A and B use the same share)"
  elif grep -q "using Cinder's generic migration" <<<"$l"; then echo "Cinder's generic copy (driver log)"
  elif [ "$TYPES_DRIVER" = no ]; then echo "Cinder's generic copy (the driver is not asked: the types differ beyond the backend name)"
  else echo "copy path not in the log"; fi; }

RESULTS=(); RC=0
result() { RESULTS+=("$1 | $2 | $3"); echo "  RESULT $1: $2 ($3)"; [ "$2" = FAIL ] && RC=1; return 0; }

# Backends: pools from `cinder get-pools --detail` (driver_version, vmstore_qcow2_volumes).
POOLS=; POOLS_OK=0
pools() { # -> "<pool name> <volume_backend_name> <driver_version> <vmstore_qcow2_volumes or -> <vendor_name>"
  cli "cinder get-pools --detail" | awk -F'|' '
    {k = $2; v = $3; gsub(/ /, "", k); gsub(/^ +| +$/, "", v); gsub(/ /, "_", v)}
    k == "name" {n = v} k == "volume_backend_name" {b = v} k == "driver_version" {d = v}
    k == "vmstore_qcow2_volumes" {q = v} k == "vendor_name" {w = v}
    /^\+/ && n != "" {print n, (b != "" ? b : "-"), (d != "" ? d : "-"), (q != "" ? q : "-"), (w != "" ? w : "-"); n = b = d = q = w = ""}'; }
pool_vals() { # section, column (3 driver_version, 4 vmstore_qcow2_volumes) -> distinct values
  [ "$POOLS_OK" = 1 ] || { echo unknown; return; }
  awk -v s="@$1#" -v c="$2" 'index($1, s) {print $c}' <<<"$POOLS" | sed 's/^true$/True/; s/^false$/False/' | sort -u | paste -sd' ' -; }
at_least_3012() { # driver versions -> 0 when every one is 3.0.12 or later
  local x a b c; [ -n "$1" ] || return 1
  for x in $1; do IFS=. read -r a b c _ <<<"$x"
    [[ "$a.$b.$c" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
    [ "$a" -gt 3 ] || { [ "$a" = 3 ] && { [ "$b" -gt 0 ] || [ "$c" -ge 12 ]; }; } || return 1
  done; }
type_info() { # volume type -> "<volume_backend_name or -> <qos id or -> <properties JSON>", "missing" first when not found
  cli "openstack volume type show '$1' -f json" | python3 -c '
import json, sys
t = sys.stdin.read()
try:
    d = json.JSONDecoder().raw_decode(t[t.index("{"):])[0]
except ValueError:
    print("missing - {}")
    sys.exit()
p = d.get("properties") or {}
if isinstance(p, str):  # older clients print "k=v, k=v"
    p = dict(x.strip().split("=", 1) for x in p.split(",") if "=" in x)
print(p.get("volume_backend_name") or "-", d.get("qos_specs_id") or "-", json.dumps(p, sort_keys=True))'; }
type_diff() { # properties JSON of two types -> keys that differ besides the backend name and AZ
  python3 -c '
import json, sys
a, b = json.loads(sys.argv[1]), json.loads(sys.argv[2])
skip = {"volume_backend_name", "RESKEY:availability_zones"}
print(" ".join(sorted(k for k in set(a) | set(b) if k not in skip and a.get(k) != b.get(k))))' "$1" "$2"; }
others() { # every server, volume and snapshot not created by this run (and not the image cache volume)
  cli "openstack server list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "server", $1, $NF}' | sort
  cli "openstack volume list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" -v c="^image-$IMAGE_ID\$" '$2 !~ p && $2 !~ c {print "volume", $1, $NF}' | sort
  cli "openstack volume snapshot list --all-projects -f value -c ID -c Name -c Status" | awk -v p="^$PREFIX-" '$2 !~ p {print "snapshot", $1, $NF}' | sort; }

BE_A=; BE_B=; QOS_A=; QOS_B=; PROPS_A=; PROPS_B=; TYPES_DRIVER=yes; PROJECT_ID=; INUSE_WHY=
precheck() {
  local bad=0 x be2 svc n lim qv qs qg uv us ug need_v need_s need_g ok h v c d
  echo "### precheck $(ts)"
  [ "$(cli "openstack token issue -f value -c id >/dev/null && echo ok")" = ok ] || { echo "  CLI or credentials not working on $CLI_SSH"; exit 2; }
  PROJECT_ID=$(cli "openstack token issue -f value -c project_id" | tail -1)
  [[ "$RAW_VOLUME_GB" =~ ^([1-9]|10)$ ]] || { echo "  RAW_VOLUME_GB=$RAW_VOLUME_GB: use 1 to 10"; bad=1; }
  [[ "$IMAGE_VOLUME_GB" =~ ^[1-9][0-9]*$ ]] || { echo "  IMAGE_VOLUME_GB=$IMAGE_VOLUME_GB is not a size in GiB"; bad=1; }
  [[ "$VD_WAIT" =~ ^[0-9]+$ ]] || { echo "  VD_WAIT=$VD_WAIT is not a number of seconds"; bad=1; }
  [[ "$VIEW_LIMIT" =~ ^[0-9]+$ ]] || { echo "  VIEW_LIMIT=$VIEW_LIMIT is not a number of seconds"; bad=1; }
  case "$REFRESH" in hypervisor | none) ;; *) echo "  REFRESH=$REFRESH: use hypervisor or none"; bad=1 ;; esac
  echo "  VMstore checks: VD_WAIT=$VD_WAIT s, REFRESH=$REFRESH, then looking until VIEW_LIMIT=$VIEW_LIMIT s"
  case "$REPL_PATH_OPTION" in on | off) ;; *) echo "  REPL_PATH_OPTION=$REPL_PATH_OPTION: use on or off"; bad=1 ;; esac
  x=$(type_info "$VOLUME_TYPE"); read -r BE_A QOS_A PROPS_A <<<"$x"
  x=$(type_info "$VOLUME_TYPE_B"); read -r BE_B QOS_B PROPS_B <<<"$x"
  for x in "$VOLUME_TYPE:$BE_A" "$VOLUME_TYPE_B:$BE_B"; do
    case "${x##*:}" in missing) echo "  volume type ${x%:*} not found"; bad=1 ;; -) echo "  volume type ${x%:*} has no volume_backend_name"; bad=1 ;; esac
  done
  [ "$BE_A" != "$BE_B" ] || { echo "  VOLUME_TYPE and VOLUME_TYPE_B both name backend $BE_A: B must be another backend"; bad=1; }
  if [ -n "$VOLUME_TYPE_A2" ]; then
    x=$(type_info "$VOLUME_TYPE_A2"); read -r be2 _ _ <<<"$x"
    [ "$be2" = "$BE_A" ] || { echo "  VOLUME_TYPE_A2 $VOLUME_TYPE_A2 names backend $be2, not $BE_A"; bad=1; }
  fi
  [ $bad = 0 ] || exit 2
  # Backend sections and capabilities from the pools; without python-cinderclient on the CLI
  # host, the section is taken to be the backend name, as the other suites do.
  POOLS=$(pools); [ -n "$POOLS" ] && POOLS_OK=1
  for x in A B; do
    if [ $x = A ]; then be2=$BE_A; else be2=$BE_B; fi
    n=$(awk -v b="$be2" '$2 == b {split($1, h, "@"); split(h[2], s, "#"); print s[1]}' <<<"$POOLS" | sort -u)
    [ "$(wc -w <<<"$n")" -gt 1 ] && echo "  warning: backend name $be2 is used by sections $(paste -sd' ' - <<<"$n"); using the first"
    n=$(head -1 <<<"$n"); [ -n "$n" ] || { n=$be2; [ "$POOLS_OK" = 1 ] && echo "  warning: no pool reports volume_backend_name $be2; taking the section to be $be2"; }
    if [ $x = A ]; then SEC_A=$n; else SEC_B=$n; fi
  done
  [ "$POOLS_OK" = 1 ] || echo "  warning: cinder get-pools not available on $CLI_SSH: driver versions and capabilities unknown"
  svc=$(cli "openstack volume service list --service cinder-volume -f value -c Host -c Status -c State")
  for x in "$SEC_A" "$SEC_B"; do
    n=$(grep "@$x enabled up$" <<<"$svc" | awk '{print $1}' | paste -sd' ' -)
    if [ -n "$n" ]; then echo "  cinder-volume enabled and up for $x: $n"; else echo "  no cinder-volume service *@$x is enabled and up"; bad=1; fi
  done
  [ "$(cli "openstack image show $IMAGE_ID -f value -c status" | tail -1)" = active ] || { echo "  image $IMAGE_ID is not active"; bad=1; }
  n=$(cli "openstack server list --all-projects -f value -c Name; openstack volume list --all-projects -f value -c Name; openstack volume snapshot list --all-projects -f value -c Name; openstack flavor list --all -f value -c Name; openstack volume type list -f value -c Name" | grep -c "^$PREFIX-")
  [ "$n" = 0 ] || { echo "  $n objects named $PREFIX-* already exist: clean them up or change PREFIX"; bad=1; }
  # Quota of the CLI credentials' project: about 11 volumes, 2 snapshots and their GiB.
  # Temporary migration volumes do not count against it.
  need_v=11; need_s=2; need_g=$((3 * RAW_VOLUME_GB + 2 * IMAGE_VOLUME_GB + 7))
  lim=$(cli "openstack quota show $PROJECT_ID -f json" | python3 -c '
import json, sys
t = sys.stdin.read()
i = min([x for x in (t.find("["), t.find("{")) if x >= 0] or [0])
d = json.JSONDecoder().raw_decode(t[i:])[0]
if isinstance(d, list):
    d = {r.get("Resource"): r.get("Limit") for r in d}
print(int(d.get("volumes", -1)), int(d.get("snapshots", -1)), int(d.get("gigabytes", -1)))' 2>/dev/null)
  if [ -z "$lim" ]; then echo "  project quota: could not be read (not checked)"
  else
    read -r qv qs qg <<<"$lim"
    uv=$(cli "openstack volume list --project $PROJECT_ID -f value -c ID" | grep -cE '^[0-9a-f-]{36}$')
    us=$(cli "openstack volume snapshot list --project $PROJECT_ID -f value -c ID" | grep -cE '^[0-9a-f-]{36}$')
    ug=$(cli "openstack volume list --project $PROJECT_ID -f value -c Size; openstack volume snapshot list --project $PROJECT_ID -f value -c Size" | awk '/^[0-9]+$/ {s += $1} END {print s + 0}')
    echo "  project quota: volumes $uv of $qv, snapshots $us of $qs, GiB $ug of $qg (-1: unlimited); the run needs $need_v, $need_s, $need_g more"
    [ "$qv" -lt 0 ] || [ $((qv - uv)) -ge $need_v ] || { echo "  volume quota too small: raise it or delete volumes"; bad=1; }
    [ "$qs" -lt 0 ] || [ $((qs - us)) -ge $need_s ] || { echo "  snapshot quota too small"; bad=1; }
    [ "$qg" -lt 0 ] || [ $((qg - ug)) -ge $need_g ] || { echo "  gigabytes quota too small (lower RAW_VOLUME_GB or raise it)"; bad=1; }
  fi
  for h in $HELPER_HOSTS; do
    if [ "$h" = "$CINDER_SSH_B" ] && [ "$h" != "$CINDER_SSH" ]; then v=$CINDER_VENV_B c=$CINDER_CONF_DIR_B; else v=$CINDER_VENV c=$CINDER_CONF_DIR; fi
    ok=$(on "$h" "command -v qemu-img >/dev/null && command -v qemu-io >/dev/null && command -v md5sum >/dev/null && test -x $v/bin/python && test -f $v/cinder.env && test -d $c && echo ok" | tail -1)
    [ "$ok" = ok ] || { echo "  $h lacks qemu-img, qemu-io, md5sum, $v/bin/python, $v/cinder.env or $c"; bad=1; }
  done
  for h in $LOG_ALL; do
    [ "$(on "$h" "test -r $CINDER_LOG && echo ok" | tail -1)" = ok ] || echo "  warning: no readable $CINDER_LOG on $h (set CINDER_LOG); log lines and log-based details will be missing"
  done
  if [ "$INUSE" = on ]; then
    d=$(cli "openstack compute service list --service nova-compute -f value -c Status -c State" | grep -c 'enabled up')
    [ "$d" -ge 1 ] || INUSE_WHY="no nova-compute service is enabled and up"
    if [ -n "$NETWORK_ID" ] && [ "$(cli "openstack network show $NETWORK_ID -f value -c status" | tail -1)" != ACTIVE ]; then echo "  network $NETWORK_ID is not ACTIVE"; bad=1; fi
    [ -n "$INUSE_WHY" ] && echo "  X12 will SKIP: $INUSE_WHY"
  fi
  [ $bad = 0 ] || exit 2
  echo "  ok"
}

V_SRC=; V_DST=; V_RAW=; V_CLONE=; V_IMG=; V_SAME=; V_FMT=; V_QCAP=; V_BOOT=; V_USE=
VM=; FLV=; TYPE2=; TYPE2_ID=
del_snaps() { local ids id s
  ids=$(cli "openstack volume snapshot list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" '$2 ~ p {print $1}')
  for id in $ids; do s=$(wait_snap "$id")
    [[ "$s" == error* ]] && { echo "  snapshot $id was $s, resetting to available (test snapshot)"; cli "openstack volume snapshot set --state available $id"; }
    cli "openstack volume snapshot delete $id" | show
  done
  for id in $ids; do echo "  snapshot $id: $(wait_snap "$id")"; done; }
del_vols() { # awk regex on the name after the prefix (empty: every <PREFIX>-* volume)
  local ids id x s m a
  ids=$(cli "openstack volume list --all-projects -f value -c ID -c Name" | awk -v p="^$PREFIX-" -v q="$1" '$2 ~ p && (q == "" || $2 ~ q) {print $1}')
  for id in $ids; do
    s=$(wait_vol "$id")
    if [[ "$s" =~ ^(in-use|attaching|reserved)$ ]]; then
      for a in $(cli "openstack --os-volume-api-version 3.27 volume attachment list --all-projects -f value -c ID -c 'Volume ID'" | awk -v v="$id" '$2 == v {print $1}'); do
        echo "  removing leftover attachment $a of $id"; cli "openstack --os-volume-api-version 3.27 volume attachment delete $a" | show
      done; s=$(wait_vol "$id")
    fi
    # A temporary migration volume (migration status target:<id>) or one left mid-migration
    # cannot be deleted until its migration status is cleared.
    x=$(vinfo "$id"); m=$(cut -d' ' -f2 <<<"$x")
    if [ "$m" != None ] && [[ ! "$m" =~ ^(error|success|deleting|-)$ ]]; then
      echo "  volume $id has migration status $m, clearing it (test volume)"; cli "cinder reset-state --reset-migration-status $id" | show
    fi
    [[ "$s" == error* || "$s" =~ ^(in-use|attaching|reserved|maintenance|retyping)$ ]] && { echo "  volume $id was $s, resetting to available (test volume)"; cli "openstack volume set --state available $id" | show; }
    cli "openstack volume delete $id" | show
  done
  for id in $ids; do echo "  volume $id: $(wait_vol "$id")"; done; }

cleanup() {
  echo "=== cleanup $(ts)"
  local recs live ids keep fa fb f r np=0 nf=0 nsk=0 why=
  [ -z "$VM" ] && VM=$(cli "openstack server list --all-projects --name '^$PREFIX-vm\$' -f value -c ID" | head -1)
  [ -n "$VM" ] && { cli "openstack server delete --wait $VM" | show; echo "  server $VM deleted"; VM=; }
  # X13, part 1: temporary migration volumes still in Cinder, before cleanup deletes them.
  live=
  if [ -s "$OUT/ids" ] && [ "$HELPER_OK" = 1 ]; then
    recs=$(helper A records --since $((START_EPOCH - 600)))
    if grep -qx END <<<"$recs"; then
      live=$(awk '$1 == "REC" && / migration=target:/ && / deleted=False/ {print $2}' <<<"$recs" | paste -sd' ' -)
      echo "  temporary migration volumes in Cinder: ${live:-none}"
    else why="could not read Cinder records: $(grep -m1 '^ERROR' <<<"$recs" || echo "${recs:0:200}")"; fi
  fi
  # Volumes made from a snapshot or a volume first, then snapshots, then the rest.
  del_vols '-(dst|clone)$'
  del_snaps
  del_vols ''
  del_snaps
  [ -z "$TYPE2_ID" ] && TYPE2_ID=$(cli "openstack volume type list -f value -c ID -c Name" | awk -v n="$PREFIX-type2" '$2 == n {print $1}')
  if [ -n "$TYPE2_ID" ]; then
    [ "${QOS_A:--}" != - ] && cli "openstack volume qos disassociate --volume-type $TYPE2_ID $QOS_A" | show
    cli "openstack volume type delete $TYPE2_ID" | show; echo "  volume type $PREFIX-type2 deleted"
  fi
  [ -z "$FLV" ] && FLV=$(cli "openstack flavor list --all -f value -c ID -c Name" | awk -v n="$PREFIX-flavor" '$2 == n {print $1}')
  [ -n "$FLV" ] && { cli "openstack flavor delete $FLV" | show; echo "  flavor $FLV deleted"; }
  echo "  left: $(cli "openstack server list --all-projects -f value -c Name; openstack volume list --all-projects -f value -c Name; openstack volume snapshot list --all-projects -f value -c Name; openstack flavor list --all -f value -c Name; openstack volume type list -f value -c Name" | grep -c "^$PREFIX-") objects named $PREFIX-*"
  # X13, part 2: files or directories of the run's volumes (IDs and name IDs of every record,
  # temporary ones included) on either share, once Cinder has deleted the volumes.
  if [ -s "$OUT/ids" ] && [ "$HELPER_OK" = 1 ] && [ -z "$why" ]; then
    recs=$(helper A records --since $((START_EPOCH - 600)))
    ids=$({ awk '$1 == "REC" {print $2; for (i = 3; i <= NF; i++) if ($i ~ /^name_id=/) print substr($i, 9)}' <<<"$recs"; cat "$OUT/ids"; } | sort -u | paste -sd' ' -)
    keep=$(awk '$1 == "REC" && / deleted=False/ {print $2; for (i = 3; i <= NF; i++) if ($i ~ /^name_id=/) print substr($i, 9)}' <<<"$recs" | sort -u | paste -sd'|' -)
    fa=$(helper A files --backend "$SEC_A" $ids); fb=$(helper B files --backend "$SEC_B" $ids)
    if ! grep -qx END <<<"$fa" || ! grep -qx END <<<"$fb"; then why="could not list the shares: $(grep -h -m1 '^ERROR' <<<"$fa$fb" || echo helper failed)"
    else
      fa=$(awk '$1 == "FILE" {print $3}' <<<"$fa" | paste -sd' ' -); fb=$(awk '$1 == "FILE" {print $3}' <<<"$fb" | paste -sd' ' -)
      echo "  files of the run's volumes ($(wc -w <<<"$ids" | tr -d ' ') IDs) on A's share: ${fa:-none}; on B's share: ${fb:-none}"
      f=$(tr ' ' '\n' <<<"$fa $fb" | grep -v '^$' | { if [ -n "$keep" ]; then grep -vE "$keep"; else cat; fi; } | paste -sd' ' -)
      [ -n "$keep" ] && echo "  volumes cleanup could not delete (not counted as leftovers): ${keep//|/ }"
      if [ -n "$live" ] || [ -n "$f" ]; then
        result X13 FAIL "leftovers: ${live:+temporary migration volume(s) in Cinder: $live}${live:+${f:+; }}${f:+on a share after Cinder deleted the volume: $f}"
      else result X13 PASS "no temporary migration volume left in Cinder, no file or directory of the run's volumes on A's or B's share"; fi
    fi
  fi
  [ -n "$why" ] && result X13 FAIL "leftovers not checked: $why"
  for h in $(uniq_words $HELPER_HOSTS "$CLI_SSH"); do on "$h" "rm -rf $RDIR && echo '  $RDIR removed on $h'"; done
  others > "$OUT/others-after.txt"
  if diff -q "$OUT/others-before.txt" "$OUT/others-after.txt" >/dev/null; then echo "  other servers, volumes and snapshots: unchanged"
  else echo "  other servers, volumes or snapshots changed during the run (not by this script; review):"; diff "$OUT/others-before.txt" "$OUT/others-after.txt" | sed 's/^/    /' | head -20; fi
  for r in ${RESULTS[@]+"${RESULTS[@]}"}; do
    case "$r" in *" | PASS | "*) np=$((np + 1)) ;; *" | FAIL | "*) nf=$((nf + 1)) ;; *) nsk=$((nsk + 1)) ;; esac
  done
  echo "=== summary: $np PASS, $nf FAIL, $nsk SKIP; $VMSTORES"
  # bash 3.2: empty array under set -u. Rows in number order (X2 and X3 are decided before X1).
  for r in ${RESULTS[@]+"${RESULTS[@]}"}; do echo "  $r"; done | sort -k1.4n
  echo "  log: $OUT/run.log"
}

# Retype a detached volume to the other backend with on-demand migration and check it there:
# status, backend, data (MD5 of the whole file), VMstore's view of the disk, nothing left.
move_row() { # row, TC text, volume ID, destination side, MD5 before
  local row=$1 tc=$2 id=$3 to=$4 want=$5 from o x s m sec t0 el l p sum vd left how nid
  from=$(other_side "$to"); l=$(vrec "$id"); nid=$(field name_id "$l")
  echo "  retype $id to $(type_of "$to") (on-demand migration), $from to $to"
  t0=$SECONDS; o=$(cli "openstack volume set --type '$(type_of "$to")' --retype-policy on-demand $id"); [ -n "$o" ] && show <<<"$o"
  # The retype time ends when the volume settles; the VMstore check after it has its own time.
  x=$(wait_moved "$id"); read -r s m sec _ <<<"$x"; el=$((SECONDS - t0))
  echo "  after $el s: status=$s migration=$m section=$sec"; logs_for "$id"
  if [ "$sec" != "$(sec_of "$to")" ] || [ "$s" != available ]; then
    result "$row" FAIL "$tc: retype $from to $to ended status=$s migration=$m on ${sec}$([ -n "$o" ] && echo ", CLI: ${o:0:150}")$(m2=$(umsg "$id"); [ -n "$m2" ] && echo ", message: $m2"); $VMSTORES"
    return 1
  fi
  how=$(copy_path "$id"); l=$(vrec "$id"); p=$(field path "$l"); sum=$(fsum "$to" "$p")
  vd=$(vd_check "$to" "$id"); left=$(after_move "$id" "$from" "$nid")
  echo "  on $to: $p, MD5 $sum (before $want); VMstore $to virtualDisk?uuid=$id: $vd; left behind: ${left:-nothing}; $how"
  if [ "$sum" != "$want" ]; then result "$row" FAIL "$tc: on $to after $el s but the data differs (MD5 $sum, before $want); $how; $VMSTORES"
  elif [[ "$vd" != found* ]]; then result "$row" FAIL "$tc: on $to, data matches, but VMstore $to virtualDisk?uuid=<volume id>: $vd; $how; $VMSTORES"
  elif [ -n "$left" ]; then result "$row" FAIL "$tc: on $to, data matches, VMstore $to has the disk, but left behind: $left; $VMSTORES"
  else result "$row" PASS "$tc: retype $from to $to in $el s by $how; data matches (MD5 of the whole file); VMstore $to has the disk ($vd); no temporary volume or source file left; $VMSTORES"; fi
  return 0; }

refuses_copy_to() { # side -> why a 3.0.12 source refuses a generic copy to it (empty: it does not)
  local cap drv; cap=$(pool_vals "$(sec_of "$1")" 4); drv=$(pool_vals "$(sec_of "$(other_side "$1")")" 3)
  [ "$TYPES_DRIVER" = yes ] && at_least_3012 "$drv" || return 0
  case "$cap" in
    False | unknown) ;;
    *) echo "the pools of $1 report vmstore_qcow2_volumes ${cap} (- is not reported, a driver before 3.0.12), so the source driver $drv refuses to copy a raw volume to it (TC-26 (c), X11)" ;;
  esac; }
refusal_row() { # row, TC text, volume ID, MD5 of its file before -> retype A to B, expected refused
  local row=$1 tc=$2 id=$3 want=$4 o x s m sec t0 sum l msg t k
  t0=$SECONDS; o=$(cli "openstack volume set --type '$VOLUME_TYPE_B' --retype-policy on-demand $id"); [ -n "$o" ] && show <<<"$o"
  x=$(wait_moved "$id"); read -r s m sec _ <<<"$x"
  echo "  after $((SECONDS - t0)) s: status=$s migration=$m section=$sec"; logs_for "$id"
  sum=$(fsum A "$P_PATH"); l=$(logs_for "$id" "$LOG_SSH")
  msg=$(grep -m1 -oE 'Refusing to (migrate|copy) volume [^:]*: .{0,160}' <<<"$l"); [ -n "$msg" ] || msg=$(umsg "$id")
  # A copy refused in before_volume_copy had a temporary volume on B: Cinder deletes it.
  for ((k = 0; k < 120; k += 15)); do t=$(temps_of "$id"); [ -z "$t" ] && break; sleep 15; done
  echo "  file on A after: MD5 $sum (before $want); refusal: ${msg:-not found in the log or user messages}; temporary volumes left: ${t:-none}"
  if [ "$sec" = "$SEC_A" ] && [ "$s" = available ] && [ "$m" = error ] && [ "$sum" = "$want" ] && [ -z "$t" ]; then
    result "$row" PASS "$tc: refused (VolumeMigrationFailed${msg:+: ${msg:0:160}}); the volume stays available on A with its file unchanged; $VMSTORES"
  else result "$row" FAIL "$tc: expected a refusal with the volume unchanged on A; got status=$s migration=$m on $sec, file MD5 $sum (before $want)${msg:+, ${msg:0:120}}; $VMSTORES"; fi; }

# ---------------------------------------------------------------------------------------------
precheck
others > "$OUT/others-before.txt"
trap 'rc=$?; cleanup; [ "$rc" = 0 ] && rc=$RC; exit "$rc"' EXIT
trap 'echo "interrupted: cleaning up"; exit 130' INT TERM
for h in $HELPER_HOSTS; do
  on "$h" "mkdir -p $RDIR" >/dev/null
  scp -q -o BatchMode=yes "$HERE/cross_lab.py" "$h:$RDIR/cross_lab.py" || { echo "helper copy to $h failed"; exit 2; }
done
HELPER_OK=1

echo "### setup $(ts): backends"
IA=$(helper A backend-info --backend "$SEC_A"); IB=$(helper B backend-info --backend "$SEC_B")
for x in A B; do
  if [ $x = A ]; then o=$IA; else o=$IB; fi
  grep -qx END <<<"$o" || { echo "  helper failed for $x on $(ssh_of $x): $(grep -m1 '^ERROR' <<<"$o" || echo "${o:0:300}")"; exit 2; }
  [ "$(field mounted "$(grep -m1 '^INFO' <<<"$o")")" = yes ] || { echo "  the share of $(sec_of $x) is not mounted on $(ssh_of $x): set CINDER_SSH$([ $x = B ] && echo _B) to a host serving it"; exit 2; }
done
LA=$(grep -m1 '^INFO' <<<"$IA"); LB=$(grep -m1 '^INFO' <<<"$IB")
APP_A=$(field appliance "$LA"); APP_B=$(field appliance "$LB")
if [[ "$APP_A" =~ ^[0-9a-f]{12}$ && "$APP_B" =~ ^[0-9a-f]{12}$ ]]; then
  if [ "$APP_A" = "$APP_B" ]; then VMSTORES="same VMstore"; else VMSTORES="different VMstores"; fi
elif [ "$(field rest "$LA")" = "$(field rest "$LB")" ]; then VMSTORES="same VMstore (same REST address; appliance not read)"
fi
CAP_A=$(pool_vals "$SEC_A" 4); CAP_B=$(pool_vals "$SEC_B" 4); DRV_A=$(pool_vals "$SEC_A" 3); DRV_B=$(pool_vals "$SEC_B" 3)
REPL_B=$(field repl_option "$LB")
SAME_NAS=no; [ "$(field nas "$LA")" = "$(field nas "$LB")" ] && SAME_NAS=yes
B_KNOWS_A=$(awk -v s="$SEC_B" -v n="$(field nas "$LA")" '$1 == "ENABLED" && $2 != s && $3 == "nas=" n {print $2; exit}' <<<"$IB")
D=$(type_diff "$PROPS_A" "$PROPS_B")
if [ -n "$D" ] || [ "$QOS_A" != "$QOS_B" ]; then TYPES_DRIVER=no; fi
echo "  A: type $VOLUME_TYPE, section $SEC_A, driver ${DRV_A:-?} (installed on $CINDER_SSH: $(field version "$LA")), pools report vmstore_qcow2_volumes ${CAP_A:-?}, cross_backend_clone_use_repl_path $(field repl_option "$LA")"
echo "  B: type $VOLUME_TYPE_B, section $SEC_B, driver ${DRV_B:-?} (installed on $CINDER_SSH_B: $(field version "$LB")), pools report vmstore_qcow2_volumes ${CAP_B:-?}, cross_backend_clone_use_repl_path $REPL_B"
echo "  A and B: $VMSTORES (VMstore appliance hash A $APP_A, B $APP_B); nas_host $([ $SAME_NAS = yes ] && echo same || echo different); share $([ "$(field share "$LA")" = "$(field share "$LB")" ] && echo "SAME (volumes move without a copy)" || echo different)"
if [ "$TYPES_DRIVER" = yes ]; then echo "  types differ only in the backend name: Cinder asks the source driver to migrate first (migrate_volume)"
else echo "  types also differ in: ${D:-qos} (Cinder skips migrate_volume and runs its generic copy; before_volume_copy still guards)"; fi
echo "  TC-18: B's service has a section for A's nas_host: ${B_KNOWS_A:-no}$([ $SAME_NAS = yes ] && echo " (same nas_host: the driver clones as on its own backend)")"
echo "  run start $START UTC, log $OUT/run.log"

echo "### setup $(ts): test volumes on $VOLUME_TYPE (A)"
V_SRC=$(new_vol "$PREFIX-x1-src" "--size 1 --type '$VOLUME_TYPE'")
V_RAW=$(new_vol "$PREFIX-raw" "--size $RAW_VOLUME_GB --type '$VOLUME_TYPE'")
V_IMG=$(new_vol "$PREFIX-img" "--image $IMAGE_ID --size $IMAGE_VOLUME_GB --type '$VOLUME_TYPE'")
V_SAME=$(new_vol "$PREFIX-same" "--size 1 --type '$VOLUME_TYPE'")
V_FMT=$(new_vol "$PREFIX-fmt" "--size 1 --type '$VOLUME_TYPE'")
if [ "$INUSE" = on ] && [ -z "$INUSE_WHY" ]; then
  V_BOOT=$(new_vol "$PREFIX-boot" "--image $IMAGE_ID --size $IMAGE_VOLUME_GB --type '$VOLUME_TYPE' --bootable")
  V_USE=$(new_vol "$PREFIX-inuse" "--size 1 --type '$VOLUME_TYPE'")
fi
n=0
for v in $V_SRC $V_RAW $V_IMG $V_SAME $V_FMT $V_BOOT $V_USE; do
  x=$(wait_vol "$v"); echo "  $v: $x on $(vinfo "$v" | cut -d' ' -f3)"; [ "$x" = available ] && n=$((n + 1))
done
[ "$n" -gt 0 ] || { echo "  no test volume became available"; exit 2; }

# ---------------------------------------------------------------------------------------------
echo "### X1 to X3 $(ts) TC-18: volume on B from a snapshot on A"
R18=X1; T18="TC-18 (cross_backend_clone_use_repl_path false)"
NOT_ON="needs cross_backend_clone_use_repl_path = true for B, which TxOS 6.0.x does not support"
if [ "$REPL_B" = True ]; then
  result X1 SKIP "TC-18 (option false): B's configuration has cross_backend_clone_use_repl_path = True in this run"
  if [ "$REPL_PATH_OPTION" != on ]; then
    R18=; result X2 SKIP "TC-18 (option on, with a replication path): B has the option on but REPL_PATH_OPTION is not on; set it to run this variant"
    result X3 SKIP "TC-18 (option on, no replication path): B has the option on but REPL_PATH_OPTION is not on; set it to run this variant"
  else
    o=$(helper B repl-paths --backend "$SEC_B" --source "$SEC_A"); n=$(field paths "$(grep -m1 '^REPL' <<<"$o")")
    echo "  replication paths from A to B: ${n:-unknown ($(grep -m1 '^ERROR' <<<"$o"))}"
    if [ "${n:-0}" -gt 0 ] 2>/dev/null; then
      if [ "$VMSTORES" = "same VMstore" ]; then R18=; result X2 SKIP "TC-18 (option on, with a replication path): a replication path joins two VMstores; A and B are on the same VMstore"
      else R18=X2; T18="TC-18 (option on, with a replication path)"; fi
      result X3 SKIP "TC-18 (option on, no replication path): this lab has a replication path from A to B"
    else
      R18=X3; T18="TC-18 (option on, no replication path)"
      result X2 SKIP "TC-18 (option on, with a replication path): no replication path from A to B in this lab (TxOS 6.0.x does not support them)"
    fi
  fi
else
  w=; [ "$REPL_PATH_OPTION" = on ] && w=" (REPL_PATH_OPTION=on, but B's configuration has ${REPL_B:-no value})"
  if [ "$VMSTORES" = "same VMstore" ]; then result X2 SKIP "TC-18 (option on, with a replication path): only across VMstores, and A and B are on the same VMstore"
  else result X2 SKIP "TC-18 (option on, with a replication path): $NOT_ON, and a VMstore replication path from A to B$w"; fi
  result X3 SKIP "TC-18 (option on, no replication path): $NOT_ON$w"
fi
if [ -n "$R18" ]; then
  # A VMstore clone copies the file as it is, so a qcow2 source works too.
  if [ "$(vstat "$V_SRC")" != available ] || ! prep "$V_SRC" || [[ ! "$P_FMT" =~ ^(raw|qcow2)$ ]]; then result "$R18" FAIL "$T18: not tested: source volume on A not available or its file unreadable ($P_FMT)"
  elif ! fill A "$P_PATH" "$P_FMT" 0x6b 1; then result "$R18" FAIL "$T18: not tested: could not write the pattern into the source volume"
  else
    W18=$(fsum A "$P_PATH"); echo "  source $V_SRC on A: MD5 $W18"
    S18=$(new_snap "$PREFIX-x1-snap" "$V_SRC")
    if ! snap_ok "$S18"; then result "$R18" FAIL "$T18: not tested: snapshot on A not available"
    else
      o=$(cli "openstack volume create --snapshot $S18 --type '$VOLUME_TYPE_B' --size 1 $PREFIX-x1-dst -f value -c id")
      V_DST=$(tail -1 <<<"$o"); [[ "$V_DST" =~ $UUID_RE ]] || V_DST=$(cli "openstack volume list --all-projects --name $PREFIX-x1-dst -f value -c ID" | head -1)
      if ! [[ "$V_DST" =~ $UUID_RE ]]; then
        show <<<"$o"
        if grep -qi 'not compatible' <<<"$o"; then
          result "$R18" SKIP "$T18: Cinder's API refuses it before the driver is asked: a volume from a snapshot may only use a type with the snapshot's volume_backend_name. The cross-backend path is reachable only when A and B share a volume_backend_name and snapshot_same_host = false; $VMSTORES"
        else result "$R18" FAIL "$T18: volume create refused: $(grep -m1 -v '^ *$' <<<"$o" | cut -c1-200); $VMSTORES"; fi
      else
        echo "$V_DST" >> "$OUT/ids"; s=$(wait_vol "$V_DST"); x=$(vinfo "$V_DST"); sec=$(cut -d' ' -f3 <<<"$x")
        echo "  $V_DST: $s on $sec"; logs_for "$V_DST" "$LOG_SSH_B"
        l=$(logs_for "$V_DST" "$LOG_SSH_B"); lr=$(on "$(ssh_of B)" "$LOG_SINCE $CINDER_LOG 2>/dev/null | grep -aE 'Replication paths found|no replication paths were found' | tail -2")
        if grep -q 'Cloning on source and moving' <<<"$l"; then how="clone on A's VMstore, file moved to B"
        elif grep -q 'Replication paths found' <<<"$lr"; then how="remote clone over the replication path"
        elif [ "$SAME_NAS" = yes ]; then how="clone on the shared VMstore (same nas_host: treated as B's own snapshot)"
        else how="path not in B's log"; fi
        if [ "$s" = error ] && [ "$sec" = - ]; then
          result "$R18" SKIP "$T18: Cinder placed the volume on no backend ($(umsg "$V_DST")): with snapshot_same_host = true (Cinder's default) a volume from a snapshot is scheduled only to the snapshot's backend; $VMSTORES"
        elif [ "$s" != available ] || [ "$sec" != "$SEC_B" ]; then result "$R18" FAIL "$T18: volume from the snapshot ended $s on $sec (expected available on B); $how; $VMSTORES"
        else
          l=$(vrec "$V_DST"); p=$(field path "$l"); sum=$(fsum B "$p"); echo "  on B: $p, MD5 $sum (source $W18), $how"
          case "$R18:$how" in
            X1:remote* | X2:clone\ on\ A* | X3:remote*) result "$R18" FAIL "$T18: available on B and data $([ "$sum" = "$W18" ] && echo matches || echo DIFFERS), but the driver used: $how; $VMSTORES" ;;
            *) if [ "$sum" = "$W18" ]; then result "$R18" PASS "$T18: available on B, holds the source data (MD5); $how; $VMSTORES"
               else result "$R18" FAIL "$T18: available on B but the data differs (MD5 $sum, source $W18); $how; $VMSTORES"; fi ;;
          esac
        fi
      fi
    fi
  fi
fi

# ---------------------------------------------------------------------------------------------
echo "### X4 $(ts) TC-26 (a), TC-35: detached retype of a raw $RAW_VOLUME_GB GiB volume, A to B"
W_RAW=; ON_B=0; why=$(refuses_copy_to B)
if [ -n "$why" ]; then
  result X4 SKIP "TC-26 (a), TC-35: $why; $VMSTORES"; result X5 SKIP "TC-39: needs X4"; result X6 SKIP "TC-40: needs X4"
elif [ "$(vstat "$V_RAW")" != available ] || ! prep "$V_RAW"; then
  result X4 FAIL "TC-26 (a), TC-35: not tested: raw volume not available on A"; result X5 SKIP "TC-39: needs X4"; result X6 SKIP "TC-40: needs X4"
elif [ "$P_FMT" != raw ]; then
  result X4 SKIP "TC-26 (a), TC-35: new volumes on A are $P_FMT files (a driver before 3.0.12 with vmstore_qcow2_volumes on); see X10"
  result X5 SKIP "TC-39: needs X4"; result X6 SKIP "TC-40: needs X4"
elif ! fill A "$P_PATH" raw 0x5a "$RAW_VOLUME_GB"; then
  result X4 FAIL "TC-26 (a), TC-35: not tested: could not write the pattern"; result X5 SKIP "TC-39: needs X4"; result X6 SKIP "TC-40: needs X4"
else
  W_RAW=$(fsum A "$P_PATH"); echo "  $V_RAW on A: MD5 $W_RAW"
  move_row X4 "TC-26 (a), TC-35" "$V_RAW" B "$W_RAW"
  x=$(vinfo "$V_RAW"); [ "$(cut -d' ' -f1 <<<"$x")" = available ] && [ "$(cut -d' ' -f3 <<<"$x")" = "$SEC_B" ] && ON_B=1

  echo "### X5 $(ts) TC-39: snapshot and clone of the migrated volume on B"
  if [ $ON_B = 0 ]; then result X5 SKIP "TC-39: the volume is not available on B (X4)"
  else
    S5=$(new_snap "$PREFIX-x5-snap" "$V_RAW"); ok5=0; snap_ok "$S5" && ok5=1
    V_CLONE=$(new_vol "$PREFIX-x5-clone" "--source $V_RAW --size $RAW_VOLUME_GB"); s=
    [ -n "$V_CLONE" ] && s=$(wait_vol "$V_CLONE"); x=$(vinfo "${V_CLONE:-none}"); sec=$(cut -d' ' -f3 <<<"$x")
    echo "  clone ${V_CLONE:-none}: ${s:-create failed} on $sec"
    [ -n "$S5" ] && logs_for "$S5" "$LOG_SSH_B"; [ -n "$V_CLONE" ] && logs_for "$V_CLONE" "$LOG_SSH_B"
    sum=; [ "$s" = available ] && { l=$(vrec "$V_CLONE"); sum=$(fsum B "$(field path "$l")"); echo "  clone data MD5 $sum (volume $W_RAW)"; }
    if [ $ok5 = 1 ] && [ "$s" = available ] && [ "$sec" = "$SEC_B" ] && [ "$sum" = "$W_RAW" ]; then
      result X5 PASS "TC-39: snapshot of the migrated volume available, clone available on B with the same data (MD5); $VMSTORES"
    else result X5 FAIL "TC-39: snapshot $([ $ok5 = 1 ] && echo available || echo failed), clone ${s:-not created} on $sec, clone MD5 ${sum:-none} (volume $W_RAW); $VMSTORES"; fi
    # Cinder refuses to retype a volume that has snapshots: delete it before X6.
    if [ -n "$S5" ]; then cli "openstack volume snapshot delete $S5" | show; echo "  snapshot $S5: $(wait_snap "$S5")"; fi
  fi

  echo "### X6 $(ts) TC-40: the same volume back, B to A"
  if [ $ON_B = 0 ]; then result X6 SKIP "TC-40: the volume is not available on B (X4)"
  elif [ -n "${S5:-}" ] && [ "$(sstat "$S5")" != deleted ]; then result X6 FAIL "TC-40: not tested: its snapshot could not be deleted (Cinder refuses to retype a volume with snapshots)"
  elif w=$(refuses_copy_to A); [ -n "$w" ]; then result X6 SKIP "TC-40: $w; $VMSTORES"
  else move_row X6 "TC-40" "$V_RAW" A "$W_RAW"; fi
fi

# ---------------------------------------------------------------------------------------------
echo "### X7 $(ts) TC-40: a volume created from an image, A to B"
why=$(refuses_copy_to B)
if [ -n "$why" ]; then result X7 SKIP "TC-40 (image volume): $why; $VMSTORES"; result X8 SKIP "TC-40 (image volume): needs X7"
elif [ "$(vstat "$V_IMG")" != available ] || ! prep "$V_IMG"; then result X7 FAIL "TC-40 (image volume): not tested: volume from the image not available on A"; result X8 SKIP "TC-40 (image volume): needs X7"
elif [ "$P_FMT" != raw ]; then result X7 SKIP "TC-40 (image volume): its file is $P_FMT; only raw files move between backends"; result X8 SKIP "TC-40 (image volume): needs X7"
else
  W_IMG=$(fsum A "$P_PATH"); echo "  $V_IMG on A: MD5 $W_IMG"
  move_row X7 "TC-40 (image volume)" "$V_IMG" B "$W_IMG"
  echo "### X8 $(ts) TC-40: that volume back, B to A"
  x=$(vinfo "$V_IMG")
  if [ "$(cut -d' ' -f1 <<<"$x")" != available ] || [ "$(cut -d' ' -f3 <<<"$x")" != "$SEC_B" ]; then result X8 SKIP "TC-40 (image volume): the volume is not available on B (X7)"
  elif w=$(refuses_copy_to A); [ -n "$w" ]; then result X8 SKIP "TC-40 (image volume): $w; $VMSTORES"
  else move_row X8 "TC-40 (image volume)" "$V_IMG" A "$W_IMG"; fi
fi

# ---------------------------------------------------------------------------------------------
echo "### X9 $(ts) retype to a second type on A with --retype-policy never"
if [ -n "$VOLUME_TYPE_A2" ]; then TYPE2=$VOLUME_TYPE_A2
else
  # A private copy of VOLUME_TYPE (same extra specs and QoS), so Cinder sees nothing to change.
  a=$(python3 -c 'import json, shlex, sys; print(" ".join("--property " + shlex.quote("%s=%s" % kv) for kv in sorted(json.loads(sys.argv[1]).items())))' "$PROPS_A")
  TYPE2_ID=$(cli "openstack volume type create --private --project $PROJECT_ID $a $PREFIX-type2 -f value -c id" | tail -1)
  if [[ "$TYPE2_ID" =~ $UUID_RE ]]; then TYPE2=$PREFIX-type2; echo "  created private type $TYPE2 ($TYPE2_ID), a copy of $VOLUME_TYPE"
    [ "${QOS_A:--}" != - ] && cli "openstack volume qos associate $QOS_A $TYPE2_ID" | show
  else TYPE2_ID=; fi
fi
if [ -z "$TYPE2" ]; then result X9 FAIL "retype within A: not tested: could not create a second type on A"
elif [ "$(vstat "$V_SAME")" != available ] || ! prep "$V_SAME" || [[ ! "$P_FMT" =~ ^(raw|qcow2)$ ]] || ! fill A "$P_PATH" "$P_FMT" 0x3c 1; then
  result X9 FAIL "retype within A: not tested: volume not available on A, its file unreadable ($P_FMT) or not writable"
else
  p0=$P_PATH; n0=$P_NID; w9=$(fsum A "$p0"); st0=$(fstat A "$p0"); echo "  before: name_id $n0, file $p0 (inode mtime size: $st0), MD5 $w9"
  t0=$SECONDS; o=$(cli "openstack volume set --type '$TYPE2' --retype-policy never $V_SAME"); [ -n "$o" ] && show <<<"$o"
  x=$(wait_moved "$V_SAME"); read -r s m sec ty _ <<<"$x"; el=$((SECONDS - t0))
  l=$(vrec "$V_SAME"); p=$(field path "$l"); n1=$(field name_id "$l"); st1=$(fstat A "$p"); w=$(fsum A "$p")
  echo "  after $el s: status=$s migration=$m section=$sec type=$ty; name_id $n1, file $p ($st1), MD5 $w"; logs_for "$V_SAME" "$LOG_SSH"
  vd=$(vd_check A "$V_SAME")
  if [ "$s" = available ] && [ "$ty" = "${TYPE2// /_}" ] && [ "$m" = None ] && [ "$sec" = "$SEC_A" ] && [ "$n1" = "$n0" ] && [ "$p" = "$p0" ] && [ "$st1" = "$st0" ] && [ "$w" = "$w9" ] && [[ "$vd" == found* ]]; then
    result X9 PASS "retype to $TYPE2 on A with --retype-policy never in $el s: no migration, same file (name, inode, mtime), data unchanged (MD5), VMstore A has the disk; $VMSTORES"
  else result X9 FAIL "retype to $TYPE2 on A (policy never) after $el s: status=$s type=$ty migration=$m section=$sec, file $([ "$p" = "$p0" ] && [ "$st1" = "$st0" ] && echo unchanged || echo "changed ($st0 -> $st1)"), data $([ "$w" = "$w9" ] && echo unchanged || echo CHANGED), VMstore A: $vd$([ -n "$o" ] && echo ", CLI: ${o:0:150}")$(m2=$(umsg "$V_SAME"); [ -n "$m2" ] && echo ", message: $m2"); $VMSTORES"; fi
fi

# ---------------------------------------------------------------------------------------------
echo "### X10 $(ts) TC-26 (b): migration of a qcow2 volume file is refused"
if [ "$(vstat "$V_FMT")" != available ] || ! prep "$V_FMT"; then result X10 FAIL "TC-26 (b): not tested: volume not available on A"
elif [ "$P_FMT" = raw ]; then
  result X10 SKIP "TC-26 (b): new volumes on A are raw files (qemu-img info): a qcow2 volume exists only when A runs a driver before 3.0.12 with vmstore_qcow2_volumes on (3.0.12 makes raw files whatever the option says)"
elif [ "$P_FMT" != qcow2 ]; then result X10 SKIP "TC-26 (b): the new volume's file is $P_FMT, not qcow2"
elif ! fill A "$P_PATH" qcow2 0x4d 1; then result X10 FAIL "TC-26 (b): not tested: could not write the pattern into the qcow2 file"
else
  w=$(fsum A "$P_PATH"); echo "  $V_FMT on A: qcow2 file MD5 $w"
  refusal_row X10 "TC-26 (b)" "$V_FMT" "$w"
  c=$(on "$(ssh_of A)" "qemu-img check -U -f qcow2 '$P_PATH' >/dev/null 2>&1; echo \$?" | tail -1); echo "  qemu-img check after: rc=$c"
fi

# ---------------------------------------------------------------------------------------------
echo "### X11 $(ts) TC-26 (c): migration to a destination reporting vmstore_qcow2_volumes True is refused"
if [ "$CAP_B" != True ]; then
  result X11 SKIP "TC-26 (c): B's pools report vmstore_qcow2_volumes ${CAP_B:-?} (- is not reported: a driver before 3.0.12). 3.0.12-rc2 and later report False whatever the option says, so a destination reporting True is an older 3.0.12 build with the option on"
elif [ "$TYPES_DRIVER" != yes ]; then
  result X11 SKIP "TC-26 (c): the types differ beyond the backend name (${D:-qos}), so Cinder skips the driver's migrate_volume, which is where the destination's capability is checked"
else
  V_QCAP=$(new_vol "$PREFIX-qcap" "--size 1 --type '$VOLUME_TYPE'"); s=; [ -n "$V_QCAP" ] && s=$(wait_vol "$V_QCAP")
  if [ "$s" != available ] || ! prep "$V_QCAP" || [ "$P_FMT" != raw ] || ! fill A "$P_PATH" raw 0x7d 1; then
    result X11 FAIL "TC-26 (c): not tested: raw volume on A not available or not writable ($P_FMT)"
  else w=$(fsum A "$P_PATH"); refusal_row X11 "TC-26 (c)" "$V_QCAP" "$w"; fi
fi

# ---------------------------------------------------------------------------------------------
echo "### X12 $(ts) retype of an attached volume, A to B (Nova swap volume)"
ticks() { # -> the guest probe's console lines, one per tick, in tick order
  cli "openstack console log show $VM" | tr -d '\r' | grep -aoE 'XV tick=[0-9]+ disk=[^ ]+ read=[0-9a-f]* wrote=[A-Z0-9]*' | sort -t= -k2,2n -u; }
tick_no() { sed -nE 's/^XV tick=([0-9]+) .*/\1/p' | tail -1; }
if [ "$INUSE" != on ]; then result X12 SKIP "in-use retype: INUSE=$INUSE in the env file"
elif [ -n "$INUSE_WHY" ]; then result X12 SKIP "in-use retype: $INUSE_WHY"
elif [ "$(vstat "$V_BOOT")" != available ] || [ "$(vstat "$V_USE")" != available ] || ! prep "$V_USE"; then
  result X12 FAIL "in-use retype: not tested: boot or data volume not available on A"
elif [ "$P_FMT" != raw ]; then result X12 SKIP "in-use retype: the data volume is a $P_FMT file; the guest probe needs a raw one"
else
  p=$P_PATH; nid=$P_NID; mark="XVMARK-${V_USE:0:8}"
  # Marker in the first sector (the guest finds its disk by it) and a pattern at 1 MiB.
  on "$(ssh_of A)" "printf '%s' '$mark' | dd of='$p' bs=512 count=1 conv=notrunc,sync,fsync 2>/dev/null; qemu-io -f raw -c 'write -P 0x5a 1M 16M' '$p' >/dev/null"
  exp=$(rsum A "$p"); echo "  data volume $V_USE: marker $mark, MD5 of 16 MiB at 1 MiB: $exp"
  # Guest probe (cirros user data): every 5 s reads that region, writes a tick at 32 MiB and
  # reads it back, and prints one line to the console. It runs before, during and after the swap.
  sed "s/@MARK@/$mark/; s/@LEN@/${#mark}/" <<'EOF' | on_in "$CLI_SSH" "mkdir -p $RDIR && cat > $RDIR/userdata.sh"
#!/bin/sh
M=@MARK@
(
d=
while [ -z "$d" ]; do
  for x in /dev/vd? /dev/sd? /dev/xvd?; do
    [ -b "$x" ] || continue
    [ "$(dd if="$x" bs=512 count=1 2>/dev/null | head -c @LEN@)" = "$M" ] && d=$x
  done
  [ -n "$d" ] || sleep 3
done
n=0
while :; do
  n=$((n + 1))
  sync; echo 3 > /proc/sys/vm/drop_caches
  r=$(dd if="$d" bs=1048576 skip=1 count=16 2>/dev/null | md5sum | cut -c1-32)
  printf 'XVTICK%08d' "$n" | dd of="$d" bs=512 seek=65536 count=1 conv=notrunc,sync 2>/dev/null
  sync; echo 3 > /proc/sys/vm/drop_caches
  w=$(dd if="$d" bs=512 skip=65536 count=1 2>/dev/null | head -c 14)
  echo "XV tick=$n disk=$d read=$r wrote=$w" > /dev/console
  sleep 5
done
) </dev/null >/dev/null 2>&1 &
EOF
  FLV=$(cli "openstack flavor create --ram $FLAVOR_RAM_MB --vcpus 1 --disk 0 --private --project $PROJECT_ID $PREFIX-flavor -f value -c id" | tail -1)
  net="--network $NETWORK_ID"; mv=; [ -n "$NETWORK_ID" ] || { net="--nic none"; mv="--os-compute-api-version 2.37"; }
  az=; [ -n "$AZ" ] && az="--availability-zone $AZ${SRC_COMPUTE_ID:+:$SRC_COMPUTE_ID}"
  cdr=; [ "$CONFIG_DRIVE" = true ] && cdr="--config-drive True"
  VM=$(cli "openstack $mv server create --flavor $FLV --volume $V_BOOT $net $az $cdr --user-data $RDIR/userdata.sh --wait $PREFIX-vm -f value -c id" | tail -1)
  [[ "$VM" =~ $UUID_RE ]] || VM=$(cli "openstack server list --all-projects --name '^$PREFIX-vm\$' -f value -c ID" | head -1)
  vs=$(cli "openstack server show ${VM:-none} -f value -c status" | tail -1); echo "  vm ${VM:-none}: $vs"
  if [ "$vs" != ACTIVE ]; then
    result X12 FAIL "in-use retype: not tested: VM not ACTIVE ($(cli "openstack server show ${VM:-none} -f value -c fault" | tail -1 | cut -c1-200))"
  else
    cli "openstack server add volume $VM $V_USE" | show; echo "  data volume: $(wait_vol "$V_USE")"
    t0=$SECONDS; good=
    while [ $((SECONDS - t0)) -lt 420 ]; do good=$(ticks | grep -F "read=$exp" | tail -1); [ -n "$good" ] && break; sleep 15; done
    echo "  guest probe: ${good:-not reporting after $((SECONDS - t0)) s}"
    [ -n "$good" ] || cli "openstack console log show $VM --lines 15" | sed 's/^/    console: /'
    t0=$SECONDS; o=$(cli "openstack volume set --type '$VOLUME_TYPE_B' --retype-policy on-demand $V_USE"); [ -n "$o" ] && show <<<"$o"
    x=$(wait_moved "$V_USE"); read -r s m sec _ srv <<<"$x"; el=$((SECONDS - t0))
    t1=$(ticks | tick_no); echo "  after $el s: status=$s migration=$m section=$sec attached to $srv; guest tick ${t1:-none}"
    logs_for "$V_USE"
    # Ticks after the retype ended: each must read the data and its own tick back.
    k=0; tk=; gok=0; gbad=0
    if [ -n "$good" ]; then
      while [ $k -lt 12 ]; do tk=$(ticks); [ "$(tick_no <<<"$tk")" -ge $((${t1:-0} + 2)) ] 2>/dev/null && break; k=$((k + 1)); sleep 5; done
      ga=$(awk -v t="${t1:-0}" -v r="read=$exp" '{split($2, a, "="); n = a[2] + 0; if (n <= t) next
        if (index($0, r) && index($0, sprintf("wrote=XVTICK%08d", n))) ok++; else bad++} END {print ok + 0, bad + 0}' <<<"$tk")
      read -r gok gbad <<<"$ga"; echo "  guest ticks after the retype: $gok good, $gbad bad"
    fi
    l=$(vrec "$V_USE"); sd=$(field side "$l"); pp=$(field path "$l")
    hr=$(rsum "$sd" "$pp"); ft=$(on "$(ssh_of "$sd")" "dd if='$pp' bs=512 skip=65536 count=1 iflag=direct 2>/dev/null | head -c 14" | tail -1)
    fn=-1; [[ "$ft" =~ ^XVTICK[0-9]{8}$ ]] && fn=$((10#${ft#XVTICK}))
    echo "  file on $sd: $pp, MD5 at 1 MiB $hr (expected $exp), tick in the file ${ft:-none}"
    attached=no; [[ ",$srv," == *",$VM,"* ]] && [ "$s" = in-use ] && attached=yes
    probe="the guest read the data and wrote after the swap ($gok ticks after tick ${t1:-?}, file tick $fn)"
    [ -n "$good" ] || probe="guest probe not reporting (console), so guest I/O was not checked"
    if [ "$sec" = "$SEC_B" ] && [ "$m" = success ]; then
      vd=$(vd_check B "$V_USE"); left=$(after_move "$V_USE" A "$nid")
      [[ "$vd" == found* ]] || vd="$vd (by name_id $(field name_id "$l"): $(helper B vd --backend "$SEC_B" "$(field name_id "$l")" | grep -m1 '^VD' | sed -E 's/.* (found=[0-9]+).*/\1/'))"
      echo "  VMstore B virtualDisk?uuid=$V_USE: $vd; left behind: ${left:-nothing}"
      if [ "$attached" != yes ] || [ "$hr" != "$exp" ]; then result X12 FAIL "in-use retype to B in $el s: attached $attached, data on B $([ "$hr" = "$exp" ] && echo matches || echo DIFFERS); $VMSTORES"
      elif [ -n "$good" ] && { [ "${gbad:-1}" != 0 ] || [ "${gok:-0}" -lt 1 ] || [ "$fn" -le "${t1:-0}" ]; }; then
        result X12 FAIL "in-use retype to B in $el s: guest I/O after the swap failed ($gok good, $gbad bad ticks; file tick $fn, swap ended at tick $t1); $VMSTORES"
      elif [[ "$vd" != found* ]]; then result X12 FAIL "in-use retype to B in $el s, $probe, but VMstore B virtualDisk?uuid=<volume id>: $vd; $VMSTORES"
      elif [ -n "$left" ]; then result X12 FAIL "in-use retype to B in $el s, $probe, but left behind: $left; $VMSTORES"
      elif [ -z "$good" ]; then result X12 SKIP "in-use retype to B in $el s: attached, data matches on B, VMstore B has the disk, but the $probe; $VMSTORES"
      else result X12 PASS "in-use retype to B in $el s (Nova swap volume): attached, $probe, data matches on B, VMstore B has the disk, no temporary volume left; $VMSTORES"; fi
    elif [ "$sec" = "$SEC_A" ]; then
      msg=$(grep -m1 -iE 'swap|refus|not supported|fail' <<<"$(logs_for "$V_USE")" | sed 's/^ *//' | cut -c1-160); [ -n "$msg" ] || msg=$(umsg "$V_USE")
      [ -n "$msg" ] || msg=${o:0:160}
      if [ "$attached" = yes ] && [ "$hr" = "$exp" ] && { [ -z "$good" ] || { [ "${gbad:-1}" = 0 ] && [ "${gok:-0}" -ge 1 ]; }; }; then
        result X12 PASS "in-use retype refused by the deployment (migration=$m${msg:+: $msg}); the volume is intact and still attached on A$([ -n "$good" ] && echo ", the guest still reads and writes it"); $VMSTORES"
      else result X12 FAIL "in-use retype not done (migration=$m on A${msg:+, $msg}) and the volume is not intact: attached $attached, data $([ "$hr" = "$exp" ] && echo matches || echo DIFFERS), guest ticks ${gok:-?} good ${gbad:-?} bad; $VMSTORES"; fi
    else result X12 FAIL "in-use retype ended status=$s migration=$m on $sec; $VMSTORES"; fi
    echo "  $(ts) delete the VM"; cli "openstack server delete --wait $VM" | show; VM=; echo "  data volume: $(wait_vol "$V_USE")"
  fi
fi
# X13 runs in cleanup: it needs every volume gone first.
