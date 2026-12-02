# Runbook: basic operations lab test, with the VMstore view

Script: `test/lab/basic-ops/run.sh`, helper `test/lab/basic-ops/basic_lab.py` (it also uses
`test/lab/snapshots/snapshot_lab.py`). Rows B1 to B19.

## Why this suite

A VMstore engineer asked two questions about the lab test set:

1. Does it cover the basic operations that the 3.0.12 changes do not touch: create and
   delete volumes, clones, snapshots, and so on?
2. Does it verify that VMstore discovered the volumes and the VMs?

The answer before this suite: (1) mostly, but only for formats and records, not for data
or for deletes; (2) no. The suites check VMstore only for snapshots: `snapshot_lab.py`
looks up the VMstore snapshot described `snapshot-<id>` in S1 to S4 and in the group
rows G3, G7 and G8. No suite asks VMstore for a virtual disk or a VM.

### Coverage before this suite

| Operation | Rows that exercise it | VMstore side checked |
| --- | --- | --- |
| Create empty | format matrix 1 (flip C1, F9, K15); setup of snapshots, extend, revert, groups | no |
| Create from image | format matrix 2, 18 (Nova), T1, T2; image cache C1, C3, C4; setup of extend, revert, migration | no |
| Clone | format matrix 6 (+1 GB), flip F5, K13; image cache C3, C4 (the cache path is a clone); groups G5 | no |
| Snapshot create | format matrix 4 (offline), 10 (online); snapshots S1 to S4; revert V1 to V3; groups G3 | yes: S1, G3 (VMstore snapshot exists) |
| Snapshot delete | format matrix 15; snapshots S1 to S4; groups G7, G8 | yes: S1 to S4, G7, G8 (VMstore snapshot gone) |
| Create from snapshot | format matrix 5 (+1 GB), flip F6; snapshots S3; groups G4 | no |
| Boot from a volume | format matrix 8, 18, T1, flip C2; setup of extend and migration | no |
| Attach and detach | format matrix 9, 16, T4, T7, flip F4, F8, K11, K14; extend E1 to E4; migration R3 | no |
| Extend | format matrix 3, 7, 14, T7, flip F7, K9, K12; extend E1 to E4; migration R4; image cache C4 | no |
| Delete | every suite's cleanup; checked only by groups G9 (files gone) and image cache C5, C7 (Cinder records) | no |
| Migrate | format matrix T3, K10; migration R1 to R4 | no |
| Retype | none | no |
| Upload to image | none | no |
| Backup | none | no |

The format matrix checks the file format, the Cinder record and the format libvirt opens,
not the data. Data is checked by extend E1 and E2, migration R2, revert V1 to V3, groups G2
to G5 and the flip spares (K10).

Gaps this suite closes: discovery of volumes and of the VM by VMstore; data after a clone
and a volume from a snapshot outside groups; larger copies (data and size); the file and
the VMstore entry gone after a plain delete; an over-capacity extend; leftover temporary
clone directories; pool statistics against the share; the VMstore password in the log.
Still not covered by any suite: retype, upload to image, backup.

## What it tests

Each row names the test cases (TC-nn) of the VMstore sanity test plan it covers.

| Row | TC | What is verified |
| --- | --- | --- |
| **B1** | TC-08, TC-30 | Empty volume (1 GB): `available`, a 1 GiB file `volume-<id>` on the share, VMstore lists a virtual disk whose UUID is the volume ID. |
| **B2** | TC-09, TC-30 | Volume from the image (cirros), `--bootable`: `available`, bootable, 1 GiB file, VMstore lists it. |
| (setup) | | 16 MiB of 0x5a at offset 0 and of 0xa5 at 1008 MiB are written into B1's file (qemu-io, detached). |
| **B3** | TC-12, TC-34 | Snapshot of B1 (a volume VMstore lists): `available`, and its `provider_id` is the VMstore snapshot described `snapshot-<id>`. |
| **B4** | TC-12 | Volume from the snapshot, same size: size, file, data equal to B1's, VMstore lists it. |
| **B5** | TC-14 | Volume from the snapshot, 2 GB: 2 GiB in Cinder and on the share, data, the added space reads zero, VMstore lists it. |
| **B6** | TC-13, TC-34 | Clone of B1, same size: as B4. |
| **B7** | TC-14 | Clone of B1, 2 GB: as B5. |
| **B8** | TC-11, TC-29, TC-31 | VM booted from B2 on `SRC_COMPUTE_ID`: `ACTIVE`; VMstore shows B2's disk under the instance (the disk's `instanceUuid` is the Nova server ID) and lists the instance as a VM. |
| **B9** | TC-10, TC-31 | B1 attached: the guest is given 1 GiB (`virsh domblkinfo`); 16 MiB of 0xc3 at 64 MiB are written through the VM's QEMU; VMstore shows B1 under the instance; detach; the file holds every pattern; the next attach reads 0xc3 back through QEMU. |
| **B10** | TC-16 | While B1 is attached, an extend beyond its pool's capacity as Cinder's scheduler sees it (`total_capacity_gb` x `max_over_subscription_ratio` for a thin pool, `total_capacity_gb` for a thick one, plus 2 GB; `OVERSIZE_GB` sets a size instead): refused, the volume stays `in-use` at 1 GB, the file and the guest's disk keep their size. The row says the size, the limit and who refused (the API, for example the quota, or a user message after the request). SKIP when the backend reports `online_extend_support` False (drivers before 3.0.12): Cinder's scheduler then refuses every extend of an attached volume, whatever its size, so the capacity check is never reached. |
| **B11** | none | B1 detached, extended 1 to 2 GB: 2 GiB in Cinder and on the share, every pattern kept, the added space reads zero, VMstore still lists it. |
| **B12** | TC-32 | The VM is deleted; VMstore no longer lists it as a VM. |
| **B13** | TC-32 | B4 to B7 deleted: gone in Cinder, files gone from the share, VMstore lists none of them. |
| **B14** | none | Snapshot deleted: gone in Cinder and on VMstore. |
| **B15** | TC-32 | B2 (the boot volume) deleted, as B13. |
| **B16** | TC-08, TC-32 | B1 deleted, as B13. |
| **B17** | TC-23 | No temporary clone directory (`*-vol-*`, `clone-*`) at the share root that was not there before the run. |
| **B18** | TC-28 | Every pool of the backend in `cinder get-pools --detail` reports `total_volumes` and `provisioned_capacity_gb` equal to the share's `volume-*` files and the sum of their sizes, counted as the driver counts them. Retried every 30 s for `STATS_TIMEOUT` s (stats are periodic). |
| **B19** | TC-19 | No line of the cinder-volume log on any `LOG_SSH` host holds the backend's VMstore password. The helper reads the password from the backend's section in place and only counts lines; it never prints, copies or returns the value. SKIP when the log has no DEBUG line since the start (debug off): the check means little without debug. |

TC-01 (VMstore model and OS version) is the helper's `appliance-info` command, printed at the
start of every run. The full-suite runner can call it in its preflight:

```bash
(set -a; . /opt/pf9/pf9-cindervolume-base/cinder.env; set +a;
 /opt/pf9/pf9-cindervolume-base/bin/python basic_lab.py \
     --conf-dir /opt/pf9/etc/pf9-cindervolume-base/conf.d appliance-info)
# APPLIANCE backend=<section> model=<model> os=<VMstore OS> api=<REST version> openstack_managers=<n>
# END
```

Without `--backend` it prints one line per VMstore backend enabled in the service
configuration; with `--backend <section>`, that one. Exit 1 when a backend could not be read.

## How VMstore is checked

| Question | Request (GET only) | Answer |
| --- | --- | --- |
| Did VMstore discover the volume? | `/api/v310/virtualDisk?uuid=<volume id>` | A virtual disk whose `uuid.uuid` is the volume ID. The filter is a case-insensitive substring match, so the helper keeps only exact matches. |
| Is the disk under the instance? | same | That disk's `instanceUuid` is the Nova server ID. |
| Is the instance a VM? | `/api/v310/vm?name=<server name>` | A VM, not deleted, whose `vmware.instanceUuids` holds the server ID (the full list is searched once more at the timeout, in case VMstore names it differently). |
| Gone after a delete? | same requests | No such disk, or no such VM that is not deleted. |
| Snapshot | `/api/v310/snapshot?contain=snapshot-<id>` (`snapshot_lab.py`) | A snapshot described `snapshot-<id>`. |

What VMstore returns, from a read-only look at a lab (VMstore OS 6.0.2, REST v310.205) and
the VMstore code:

- **Detached volume:** a virtual disk with `uuid` = the volume ID, `path` =
  `<share subdirectory>/volume-<id>`, `name`, `displayName` and `vmName` = the volume's
  display name, `instanceUuid` = the volume ID, `vmUuid` = a VMstore UUID of the form
  `<appliance uuid>-VIM-<n>`. Its VM has `vmware.hypervisorType` OPENSTACK,
  `vmware.hypervisorPath` "Synthetic OpenStack VM manager", `vmware.instanceUuids` = [the
  volume ID], `isLive` true.
- **Volume attached to an instance** (from the VMstore code; the lab had no attached volume
  to look at): after a full inventory refresh the disk belongs to a VM that stands for the
  Nova server (`vmName` the server's name, `instanceUuid` the server ID). The refresh the
  driver sends for one volume (`POST /api/v310/cinder/host/refresh`) always files the
  volume as detached, so a later driver refresh can move the disk back to a synthetic VM
  until the next full refresh. B8 and B9 measure this.
- **When:** VMstore refreshes the inventory of OpenStack managers every 9 minutes
  (`tintri.hypervisor.refresh.interval.ms`, 540000). The driver asks for a refresh of the
  one volume after each create, clone and volume from a snapshot, and after a virtual disk
  lookup that found nothing (at most once per `vmstore_refresh_cooldown`). VMS-4997: a
  file is not discovered until the first refresh.

The checks poll every 3 s with GET requests only and never pass `refresh=true`, so they
measure VMstore with nothing but the driver's own refreshes. Each row also says how many
refreshes the driver logged for its volume ("Refreshing hypervisor for volume <id>") and
how many of its virtual disk lookups found nothing ("VirtualDisk for <id> not found").

When a check times out (`DISCOVER_TIMEOUT`, or `GONE_TIMEOUT` after a delete) and
`REFRESH=hypervisor` (the default), the run asks VMstore for one hypervisor refresh,
`GET /api/v310/datastore/default/hypervisorManagerConfig/<manager id>?refresh=true` for
each OpenStack hypervisor manager (those of the driver's `vmstore_refresh_openstack_region`
when it is set). This is what Refresh does in the VMstore UI; the call returns when the
refresh is complete. It then looks again until `VIEW_LIMIT` s (1200, 20 minutes) after the
step, and at least `REFRESH_TIMEOUT` s. VMstore's full inventory runs every 9 minutes, and
some changes only show after it: in the first lab runs (PCD 2026.8, VMstore 6.0.3.2), a deleted detached
volume stayed listed for minutes after a hypervisor refresh, and an attached data volume did
not move under its instance VM. A change made while an inventory is running can wait for the
next one: four volumes deleted in one step were still listed 13 minutes later and gone
afterwards, while single deletes took 9 to 11 minutes. 20 minutes covers two inventories
with margin. The row reads
"with no refresh from this run (... s)" or "only after a hypervisor refresh at ... s (not
within ... s; at ... s after the step)". A check that is still not met then fails, and the
row says "expected: ...; not reached within ... s of the step" with how many IDs missed.
Every refresh is logged (`vmstore: REFRESH manager=...`) and counted in the summary line.

Times are seconds from the moment the script saw the volume `available` (or deleted), on
the helper host's clock; the script's own polling of Cinder adds up to 10 s.

## Prerequisites and access levels

- **Required:** ssh key (BatchMode) to the CLI host (`CLI_SSH`) with admin credentials in
  `CLI_RC` (sourced there, never copied); a VMstore-backed volume type (`VOLUME_TYPE`);
  a small bootable image (cirros, `IMAGE_ID`), a network (`NETWORK_ID`), the project of
  the credentials (`PROJECT`, owns the private flavor) and a compute host
  (`SRC_COMPUTE_ID`, in `AZ`). Quota for six volumes (nine GB in all), one snapshot and
  one VM.
- **Required:** ssh to a host running cinder-volume for the type (`CINDER_SSH`), with the
  service's Python and environment (`CINDER_VENV`, `CINDER_CONF_DIR`; PCD paths by
  default), `qemu-io` and `qemu-img`. The run copies `basic_lab.py` and `snapshot_lab.py`
  to `/root/<PREFIX>-lab` there, and on every `LOG_SSH` host, and removes them at the end.
- **Optional:** ssh to the compute host (`SRC_COMPUTE_SSH`) with `virsh`: B9 and B10 then
  check the guest's disk size and the data written through QEMU. Without it they check
  Cinder, the file and VMstore only, and say so.
- **Optional:** `LOG_SSH`, every host serving the type (default `CINDER_SSH`), and
  `CINDER_LOG` (default `/var/log/pf9/cindervolume-base.log`): driver refresh counts and
  B19.
- python-cinderclient on the CLI host: B18 needs `cinder get-pools --detail` (SKIP
  without it).
- VMstore needs the OpenStack cloud registered as a hypervisor manager; otherwise it cannot
  map files to Cinder volumes, and the start of the run warns.

## Run

```bash
cd test/lab/basic-ops
cp lab.env.example my-lab.env     # edit hosts, volume type, image, PREFIX
./run.sh my-lab.env               # about 30 minutes; up to about 90 when checks wait for VMstore's inventory
```

Run it from a workstation; it drives everything over ssh. Output goes to the terminal and to
a log file under `$TMPDIR` (path printed at the end). Settings (environment or env file):
`DISCOVER_TIMEOUT` (120), `GONE_TIMEOUT` (120), `REFRESH` (`hypervisor` or `none`),
`REFRESH_TIMEOUT` (60), `VIEW_LIMIT` (1200), `STATS_TIMEOUT` (300), `OVERSIZE_GB` (auto).
To see what VMstore's own inventory does without the run's refresh, run with `REFRESH=none`.

Exit codes: `0` every check passed (SKIP allowed), `1` a check failed, `2` precheck or
setup problem (nothing tested).

## Reading the output

- `### precheck`: CLI access, volume type and backend, services, image, network, leftover
  `<PREFIX>-*` objects, the helper hosts and the timeouts.
- `### ... VMstore, driver and share before the run`: model and OS of the VMstore
  (`APPLIANCE`), the driver installed and the one running, the share (`SHARE`) and the
  temporary clone directories already there.
- `### B1` to `### B19`: per row, Cinder states, `FILE` lines (the file on the share),
  `data (...)` (the patterns read back), `vmstore:` lines (`WAIT <kind> <id> ok|timeout
  s=<seconds> first=<yes|no> vm=... instance=...`), `REFRESH` lines when a refresh was
  needed, then `RESULT`. "not tested" in a FAIL means an earlier step failed, not this one.
- `=== cleanup` and `=== summary`: what was deleted, whether any other server, volume or
  snapshot changed during the run (an image cache volume that Cinder makes for B2 shows
  here), the hypervisor refreshes asked of VMstore, and the B1 to B19 table.

## Safety and cleanup

- Objects: volumes `<PREFIX>-empty`, `-image`, `-from-snap`, `-from-snap-2g`, `-clone`,
  `-clone-2g`; snapshot `<PREFIX>-snap`; VM `<PREFIX>-vm`; flavor `<PREFIX>-flavor`. The
  precheck refuses to start if any `<PREFIX>-*` server, volume, snapshot or flavor exists.
- The rows delete what they create; cleanup runs on any exit, including failures and
  Ctrl-C: the VM, then the volumes newest first, the snapshot, the flavor. Test volumes
  and snapshots in an error state are reset to `available` first. A VMstore snapshot of the
  test snapshot that outlived it is deleted through `snapshot_lab.py`.
- Writes outside Cinder's API, only to this run's objects: the data pattern into B1's file
  while it is detached (`basic_lab.py pattern write` refuses any volume not named
  `<PREFIX>-*` or not detached), and 16 MiB through the test VM's QEMU (`virsh
  qemu-monitor-command <vm> --hmp 'qemu-io -d <device> "write ..."'`, which libvirt marks as
  a custom monitor command on that domain). `<device>` is the device that holds the
  disk's block backend, which depends on the disk bus: the run asks QEMU (QMP `query-block`,
  read-only, QEMU 2.10 or later) and falls back to the libvirt alias, then
  `<alias>/virtio-backend` (virtio-blk, Nova's default). The first device that takes the
  command is used, so the data is written once. Where QEMU prints the result depends on its
  version: some answer on the monitor, others (QEMU 8.2, for one) print it on QEMU's
  standard output, which libvirt keeps in the domain log
  (`/var/log/libvirt/qemu/<domain>.log`). The run reads the monitor first, then the log
  lines written after the command. If neither has the report, the row says so under "not
  checked" and the file check after detach decides whether the data went through. It works
  on any VMstore: only the compute host's libvirt and QEMU are involved.
- On VMstore: GET requests, plus the hypervisor refreshes described above. Nothing else.
- The script lists all other servers, volumes and snapshots before and after, and reports
  any difference.

### Manual cleanup after a hard interruption

If the workstation or ssh session dies, on the CLI host:

```bash
source /root/admin.rc; export OS_REGION_NAME=<region>
openstack server list --all-projects | grep ' bops-'             # delete the VM first
openstack volume list --all-projects | grep ' bops-'             # delete -from-snap*, -clone*, then -image
openstack volume snapshot list --all-projects | grep ' bops-'    # then the snapshot, then -empty
openstack flavor list --all | grep ' bops-'
```

and remove `/root/bops-lab` on the cinder-volume and `LOG_SSH` hosts. Replace `bops` with
your `PREFIX`.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `VMstore not reachable with the driver's client` | `CINDER_SSH` does not serve the backend, `CINDER_CONF_DIR` is not the service's configuration directory, or the volume type's `volume_backend_name` is not the name of the backend's section. |
| `warning: VMstore has no OpenStack hypervisor manager` | Register the cloud on VMstore (Keystone address, region, credentials): without it no volume is discovered. |
| Every discovery check needs the refresh | The driver's refresh did not reach VMstore or found nothing: look for "Async hypervisor refresh failed" in the cinder-volume log, and check `vmstore_openstack_hostname` and `vmstore_refresh_openstack_region` against the manager registered on VMstore. |
| B8 or B9 "under the instance VM" only after a refresh | Expected from the VMstore code: the driver's single-volume refresh files volumes as detached; only a full refresh (every 9 minutes, or the run's) puts an attached disk under its instance. |
| B13 or B16 "no longer lists" only after several minutes | Seen in the first lab runs (PCD 2026.8, VMstore 6.0.3.2): a deleted detached volume left VMstore's list only at the full inventory, not after the run's hypervisor refresh, and a delete made during an inventory waited for the next one. The row passes within `VIEW_LIMIT` (two inventories) and gives the time. |
| B9 "Device does not have a block device backend" | No candidate device took the command (query-block's device, the alias, `<alias>/virtio-backend`): check `virsh qemu-monitor-command <vm> '{"execute":"query-block"}'` on the compute host and python3 there. The row shows the last error. |
| B9 "write through the hypervisor failed ()" (empty) | Runs before this fix: QEMU printed the report in the domain log, not on the monitor. Look for `wrote 16777216/16777216 bytes` in `/var/log/libvirt/qemu/<domain>.log` on the compute host. |
| B9 "not checked: QEMU's report of the write" | The command ran but no report was found on the monitor or in the domain log (another log location, or the host's log is not readable). The file check after detach still decides. Runs before the locale fix also landed here, with `REPORT none` after three devices: virsh's "setlocale: No such file or directory" (a locale such as `LC_CTYPE=UTF-8` sent by a macOS ssh client) looked like an error answer. |
| B12 "VM unknown after delete" | The CLI's answer for a deleted server was not recognised (for example "No Server found for <id>" from newer clients). |
| `hypervisor refresh failed` | The VMstore user of the backend may not be allowed to refresh managers, or the REST version is older than v310.171. Run with `REFRESH=none`. |
| B10 SKIP "online_extend_support False" | Expected with drivers before 3.0.12, which cannot extend an attached volume: Cinder refuses every such extend before it checks capacity. |
| B10 FAIL `error_extending` | The size fitted the pool as the scheduler sees it, so Cinder passed the extend and the driver failed to grow the file: VMstore refuses files that large (a 100,000 GB file on VMstore 6.0.3.2). Happens with an `OVERSIZE_GB` below the pool's thin limit; leave it `auto`. The volume's data is unchanged; B16 still deletes it. |
| B10 PASS "refused by the API" | The project's gigabytes quota refused it before the scheduler. Raise the quota to test the backend's capacity check. |
| B18 SKIP | No python-cinderclient on the CLI host. |
| B19 SKIP | Debug logging is off on cinder-volume; the check is only meaningful with debug on. |

## Open questions for VMstore

- What should count as "discovered": a virtual disk with the volume's UUID (what B1 to B7
  check), its VM, or the disk under the instance's VM once attached?
- How long after a create, attach or delete should VMstore show it, with the driver's
  refresh and without it? The run passes anything within 20 minutes (two 9-minute
  inventories with margin) and reports the time; tighten `VIEW_LIMIT` once this is agreed.
- Is the move of an attached disk to the instance VM expected only after a full refresh,
  and should a later single-volume refresh move it back to a synthetic VM?

## Run history

| Date | Lab | Driver | Result | Notes |
| --- | --- | --- | --- | --- |
| | | | | Not run on a lab yet. |
