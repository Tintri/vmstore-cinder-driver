# Runbook: cross-VMstore lab test

Script: `test/lab/cross-vmstore/run.sh`, helper `test/lab/cross-vmstore/cross_lab.py`.

## What it tests

Every other lab suite uses one backend. This one works across two VMstore backends: A
(`VOLUME_TYPE`) and B (`VOLUME_TYPE_B`). It covers the cross-VMstore cases of a VMstore
engineer's sanity test plan (the TC id starts each row's reason) and checks retype across and
within backends.

Two different VMstores is the preferred setup. Two backends on one VMstore work too: the
helper compares the VMstore appliance UUIDs of A and B (as hashes) and the header and every
retype row say "same VMstore" or "different VMstores". Only X2 needs two VMstores (a
replication path joins two of them); on one VMstore it is SKIP with that reason.

| Row | TC | What is verified |
| --- | --- | --- |
| **X1** | TC-18 | Volume on B from a snapshot on A, with `cross_backend_clone_use_repl_path = false` (the default). Expected: the driver clones on A's VMstore and moves the file; the volume is available on B and holds the source data (MD5 of the file). |
| **X2** | TC-18 | The same with the option on and a VMstore replication path from A to B: remote clone over the path. |
| **X3** | TC-18 | The same with the option on and no replication path: the driver falls back to clone and move. |
| **X4** | TC-26 (a), TC-35 | Detached retype of a raw volume (`RAW_VOLUME_GB`, default 2) with a pattern written into it, A to B, `openstack volume set --type <B> --retype-policy on-demand` (the cinder CLI's `retype --migration-policy on-demand`). Cinder's generic copy moves it; it ends available on B, the MD5 of the whole file matches, VMstore B returns the disk for `GET /api/v310/virtualDisk?uuid=<volume id>`, and no temporary volume or source file is left. |
| **X5** | TC-39 | A snapshot and a clone of the migrated volume on B succeed; the clone holds the same data. The snapshot is then deleted (Cinder refuses to retype a volume with snapshots). |
| **X6** | TC-40 | The same volume back, B to A, with the X4 checks on A. |
| **X7** | TC-40 | A volume created from `IMAGE_ID`, A to B, with the X4 checks. |
| **X8** | TC-40 | That volume back, B to A. |
| **X9** | | Retype to a second type on A (`VOLUME_TYPE_A2`, or a private copy of `VOLUME_TYPE` with the same extra specs and QoS) with `--retype-policy never`: it succeeds at once with no migration; the file keeps its name, inode and mtime, the data its MD5, and VMstore A still has the disk. |
| **X10** | TC-26 (b) | Migration of a qcow2 volume file to B is refused (`VolumeMigrationFailed`), the volume stays available on A and its file is unchanged. Runs only when a new volume on A is a qcow2 file (`qemu-img info -U`), which needs a driver before 3.0.12 with `vmstore_qcow2_volumes` on; otherwise SKIP. |
| **X11** | TC-26 (c) | Migration to a destination whose pools report `vmstore_qcow2_volumes` True is refused. 3.0.12-rc2 and later report False whatever the option says, so this runs only when B runs an older build (3.0.12-rc1 with the option on); otherwise SKIP. |
| **X12** | | Retype of an attached volume, A to B: a cirros VM boots from a volume on A, the data volume is attached, and Cinder migrates it through Nova's swap volume. A probe in the guest (user data) reads 16 MiB of the volume and writes and reads back a tick every 5 s, and prints each result to the console. Passes when the volume ends attached on B, the guest still reads the data and its writes after the swap land in the file on B, VMstore B has the disk, and nothing is left. If the deployment refuses in-use migration, the refusal is the result: PASS when the volume is intact and still attached on A (the reason says so). |
| **X13** | | Leftovers: no temporary migration volume (migration status `target:<id>`) left in Cinder, and, after cleanup, no file or directory of any of the run's volumes (IDs and name IDs, temporary ones included) on A's or B's share. |

### How each check is made

- **Data:** the helper gives each volume's file path on the cinder-volume host that mounts
  its share; the script writes a pattern with `qemu-io` (start, middle and end of the
  volume) and compares the MD5 of the whole file, read with direct I/O, before and after.
- **VMstore view:** `cross_lab.py vd` on the destination's cinder-volume host calls
  `GET virtualDisk?uuid=<volume id>` through the driver's own client. VMstore answers a list
  with one item per disk (`path` is `<share directory>/volume-<id>`, `instanceUuid` and
  `uuid.uuid` are the volume ID) and an empty list for an unknown ID. The script waits up
  to `VD_WAIT` seconds (default 120) for the disk to appear. If it has not, it asks that
  VMstore for one hypervisor refresh (`cross_lab.py refresh`:
  `GET datastore/default/hypervisorManagerConfig/<id>?refresh=true` for each OpenStack
  manager, what Refresh does in the VMstore UI; `REFRESH=none` turns it off) and looks
  again until `VIEW_LIMIT` seconds (default 1200). A migrated volume's file keeps the
  temporary volume's name, and VMstore maps it to the volume ID at its full inventory, every
  9 minutes; a change made while one runs waits for the next, so 20 minutes covers two. The
  row says "found after N s (only after a hypervisor refresh at M s; not within 120 s)" when
  it needed more than `VD_WAIT`. For X12 it also reports a lookup by the volume's name ID.
- **Settled state:** after a retype the script reads the volume every 10 s until no retype
  or migration is in progress and two reads in a row agree. Cinder ends a migration in
  several writes (records swapped, then status and migration status, then the
  attachments), and a read between them looks final: `in-use`, migration `None`, no
  attachment.
- **Copy path:** taken from the cinder-volume logs ("using Cinder's generic migration", or
  "stays on VMstore share" when A and B share one export). When the types differ in more
  than the backend name, Cinder does not ask the driver (`migrate_volume`) and copies
  directly; the header says which case the types are.
- **Leftovers per move:** after a move, no live Cinder record with migration status
  `target:<volume id>` and no file of the volume's old name ID on the source share (each
  polled for up to 3 minutes, since Cinder deletes the source asynchronously).

## Expected results

| Setup | X1 | X2, X3 | X4 to X9 | X10 | X11 | X12 | X13 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3.0.12-rc2 or later on both backends, two VMstores, default Cinder settings (from the code, not measured) | SKIP: Cinder's API refuses a volume from a snapshot with a type for another backend (see "TC-18 and Cinder") | SKIP: the option is off, and TxOS 6.0.x does not support replication paths | PASS | SKIP: new volumes are raw | SKIP: B reports False | PASS, or PASS as a refusal if the deployment does not allow in-use migration | PASS |

A row that fails says what it found: the status and backend after the retype, the MD5s,
the VMstore answer, or what was left behind.

### TC-18 and Cinder

Cinder decides where a volume from a snapshot goes before the driver is asked:

- The API refuses a type whose `volume_backend_name` differs from the snapshot volume's type
  ("requested type is not compatible", HTTP 400), when the region has more than one
  cinder-volume service.
- With `snapshot_same_host = true` (the default, read by cinder-api), the scheduler only
  considers the snapshot's own backend.

So `openstack volume create --snapshot <A snapshot> --type <VOLUME_TYPE_B>` never reaches the
driver's cross-backend path in a default deployment, and X1 is SKIP with that reason. The
path is reachable only when A and B share one `volume_backend_name`, `snapshot_same_host` is
false, and the scheduler picks B. The driver documentation says the same: the cross-backend
clone is not supported for production in 3.0.12. When the create does reach the driver, the
row checks the volume ends on B with the source data, and the path in B's log ("Cloning on
source and moving" for clone and move, "Replication paths found" for the remote clone). The
driver also needs, in the cinder-volume service serving B, a section for A's `nas_host` in
`enabled_backends`; the header prints whether it has one. When A and B use the same
`nas_host`, the driver treats the snapshot as its own backend's and clones on that VMstore.

## Prerequisites and access levels

- ssh key (BatchMode) to the CLI host (`CLI_SSH`) with admin credentials in `CLI_RC` (sourced
  there, never copied) and python-cinderclient (`cinder get-pools --detail` gives each
  backend's section, driver version and `vmstore_qcow2_volumes` capability; without it these
  are unknown and the capability-based SKIPs are not applied).
- Two VMstore volume types with different `volume_backend_name`s, and a cinder-volume service
  up for each.
- ssh key to a cinder-volume host of A (`CINDER_SSH`) and of B (`CINDER_SSH_B`, default the
  same host), with the service's Python and environment (`CINDER_VENV`, `CINDER_CONF_DIR`;
  the defaults are PCD paths), `qemu-img`, `qemu-io` and `md5sum`, and the backend's share
  mounted. The run copies `cross_lab.py` to `/root/<PREFIX>-lab` there and removes it at the
  end. The helper reads Cinder records, the service configuration, the root of a share, and
  VMstore with GET requests through the driver's own client (which logs in as the driver
  does). Its one action is `refresh`: a hypervisor refresh on that VMstore when a disk is not
  listed within `VD_WAIT` (`REFRESH=none` turns it off). Credentials stay in the configuration and are never printed; addresses and
  the VMstore identity appear only as short hashes.
- Optional: ssh to every host serving A (`LOG_SSH`) and B (`LOG_SSH_B`) for log lines and the
  copy path.
- A cirros image (`IMAGE_ID`) for the image volumes and the VM; for X12 at least one
  nova-compute service up, and Nova's swap volume allowed for Cinder's service user (the
  default).
- Project quota of the CLI credentials: about 11 volumes, 2 snapshots and
  `3 x RAW_VOLUME_GB + 2 x IMAGE_VOLUME_GB + 7` GiB free (temporary migration volumes do not
  count). The precheck checks this.
- Admin rights to create a private volume type and flavor (deleted at the end).

## Environment

All variables are in `test/lab/cross-vmstore/lab.env.example`. Backend A uses the variables
of the other suites; the B ones are new.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CLI_SSH`, `CLI_RC`, `REGION` | required | CLI host, admin rc file on it, region |
| `VOLUME_TYPE` | required | type of backend A |
| `VOLUME_TYPE_B` | required | type of backend B (another `volume_backend_name`) |
| `CINDER_SSH`, `CINDER_VENV`, `CINDER_CONF_DIR` | required | cinder-volume host of A and the service's paths |
| `CINDER_SSH_B`, `CINDER_VENV_B`, `CINDER_CONF_DIR_B` | the A values | cinder-volume host of B and its paths |
| `LOG_SSH`, `LOG_SSH_B`, `CINDER_LOG` | `CINDER_SSH`; `LOG_SSH` or `CINDER_SSH_B`; PCD path | hosts whose cinder-volume log is searched |
| `IMAGE_ID` | required | cirros image |
| `IMAGE_VOLUME_GB` | 1 | size of the image volumes |
| `RAW_VOLUME_GB` | 2 | raw volume of X4 to X6, 1 to 10 |
| `VOLUME_TYPE_A2` | none | second type on A for X9; without it a private copy of `VOLUME_TYPE` is made and deleted |
| `REPL_PATH_OPTION` | off | `on` when B has `cross_backend_clone_use_repl_path = true`: X2 or X3 runs, by whether a replication path from A to B exists |
| `VD_WAIT` | 120 | seconds to wait for VMstore to show a disk before the refresh |
| `REFRESH` | hypervisor | `none`: no hypervisor refresh on VMstore when `VD_WAIT` runs out |
| `VIEW_LIMIT` | 1200 | seconds from the first look to the last: two 9-minute VMstore inventories, with margin |
| `INUSE` | on | `off` skips X12 (no VM) |
| `NETWORK_ID`, `AZ`, `SRC_COMPUTE_ID`, `FLAVOR_RAM_MB`, `CONFIG_DRIVE` | none, none, none, 256, true | VM placement; without a network the VM boots with no NIC; the probe comes as user data on a config drive unless `CONFIG_DRIVE=false` |
| `PREFIX` | required | every object is named `<PREFIX>-*` |

## Run

```bash
cd test/lab/cross-vmstore
cp lab.env.example my-lab.env     # edit hosts, types, PREFIX
./run.sh my-lab.env               # about 30 to 45 minutes, most of it copies and the VM
```

Run it from a workstation; it drives everything over ssh. Output goes to the terminal and to
a log file under `$TMPDIR` (path printed at the end).

Exit codes: `0` every check passed (SKIP allowed), `1` a check failed, `2` precheck or setup
problem (nothing tested).

From the full-suite runner, the suite prefix is `<prefix>xv`.

## Reading the output

- `### precheck`: CLI, both types and their backends, cinder-volume services, image,
  leftover `<PREFIX>-*` objects, quota, helper hosts, log access.
- `### setup: backends`: per backend the section, driver version (reported and installed),
  `vmstore_qcow2_volumes` capability and `cross_backend_clone_use_repl_path`; "same VMstore"
  or "different VMstores"; whether A and B share a `nas_host` or a share; whether the types
  differ only in the backend name; whether B's service knows A's `nas_host` (TC-18).
- `### X1` to `### X12`: per row, the retype, Cinder state after it, cinder-volume log lines,
  the file, MD5s, the VMstore answer, what was left behind, then `RESULT`. "not tested" in a
  FAIL means a setup step failed, not the driver.
- `=== cleanup` and `=== summary: <n> PASS, <n> FAIL, <n> SKIP; <same VMstore|different
  VMstores>`: what was deleted, X13, whether any other server, volume or snapshot changed,
  and the rows.

## Safety and cleanup

- Objects: volumes `<PREFIX>-x1-src`, `-x1-dst`, `-raw`, `-x5-clone`, `-img`, `-same`, `-fmt`,
  `-qcap` (X11 only), `-boot`, `-inuse`; snapshots `<PREFIX>-x1-snap`, `-x5-snap`; server
  `<PREFIX>-vm`; private flavor `<PREFIX>-flavor`; private type `<PREFIX>-type2` (without
  `VOLUME_TYPE_A2`). Temporary migration volumes carry the name of their source. The precheck
  refuses to start if any `<PREFIX>-*` server, volume, snapshot, flavor or type exists.
- Cleanup runs on any exit, including failures and Ctrl-C: the VM, volumes made from a
  snapshot or a volume, snapshots, the other volumes, the type and the flavor. Test volumes
  in an error or busy state are reset to `available`, and a temporary migration volume's
  migration status is cleared (`cinder reset-state --reset-migration-status`) so it can be
  deleted; these are only the run's own objects. A volume still being migrated is waited for
  first.
- Writes outside Cinder's API: the pattern and marker writes into the run's own volume files
  (the guest probe writes its ticks into its own data volume). The helper writes nothing.
- The script lists all other servers, volumes and snapshots before and after, and reports
  any difference (Cinder's image cache volume for `IMAGE_ID` is not counted).

### Manual cleanup after a hard interruption

If the workstation or ssh session dies (cleanup cannot run), on the CLI host:

```bash
source /root/admin.rc; export OS_REGION_NAME=<region>
openstack server list --all-projects | grep ' xvlab-'            # delete the VM first
openstack volume list --all-projects | grep ' xvlab-'            # delete -x1-dst and -x5-clone first
openstack volume snapshot list --all-projects | grep ' xvlab-'
openstack volume type list | grep ' xvlab-'; openstack flavor list --all | grep ' xvlab-'
```

A volume Cinder refuses to delete because of its migration status:
`cinder reset-state --reset-migration-status <id>`, then delete it. Remove
`/root/xvlab-lab` on the cinder-volume hosts and the CLI host. Replace `xvlab` with your
`PREFIX`.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `VOLUME_TYPE and VOLUME_TYPE_B both name backend ...` | B must be another backend (another `volume_backend_name`). |
| `the share of <section> is not mounted on <host>` | `CINDER_SSH` (or `CINDER_SSH_B`) does not serve that backend: point it at a host that does. |
| `helper failed ... no [<section>] section` | The host does not have that backend in its configuration, or `CINDER_CONF_DIR` is wrong. |
| X1 SKIP "Cinder's API refuses it" | Expected with distinct backend names: see "TC-18 and Cinder". |
| X4 or X7 SKIP "the pools of B report vmstore_qcow2_volumes ..." | The 3.0.12 source refuses to copy to a destination that does not report False; X11 covers that case. |
| A retype row FAIL with "virtualDisk?uuid=...: not found" | VMstore did not associate the moved file with the volume within `VIEW_LIMIT`, even after the run's hypervisor refresh. Check whether the clone in X5 or a later snapshot works (the driver refreshes the hypervisor then), and look for the disk by its file name (`volume-<name id>`) in the VMstore UI. |
| A retype row PASS "only after a hypervisor refresh" | Seen in the first lab runs (PCD 2026.8, VMstore 6.0.3.2): the moved file was mapped to the volume ID only at VMstore's inventory. The row gives the time. |
| X12 FAIL "ended status=in-use migration=None ... attached to -" | Runs before the settled-state fix: the script read the volume while Cinder was finishing the swap. The data, the section and the guest ticks in the log show whether the swap worked. |
| X12 "guest probe not reporting" | The VM did not run its user data: check the console lines printed, `CONFIG_DRIVE`, and that `IMAGE_ID` is cirros. The row is SKIP when the move itself checked out. |
| X12 PASS "refused by the deployment" | Nova or Cinder did not allow the in-use migration; the reason quotes the log line or user message. |
| X13 FAIL | The reason lists the temporary volume records or the files left; look for them in the logs of the retype that made them. |

## Run history

| Date | Lab | Driver | Result | Notes |
| --- | --- | --- | --- | --- |
| | | | | Not run yet. |
