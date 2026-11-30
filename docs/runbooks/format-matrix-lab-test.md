# Runbook: NFS volume format matrix lab test (VME-29)

Script: `test/lab/format-matrix/run.sh`. Issue: VME-29.
Driver changes and option flips for a run: [driver-swap.md](driver-swap.md).

## What it tests

Platform9's "NFS Volume Format Matrix" follows a volume through common operations and
records, at each step, three formats that must agree:

- **Real file:** the format of the volume's active file on the share (qcow2 header or raw),
  read with `qemu-img` on a cinder-volume host. `qcow2-overlay` means qcow2 with a backing
  file.
- **Recorded:** the format Cinder stores in the volume's `admin_metadata['format']`; `none`
  when there is no record (attach then probes the file).
- **libvirt:** the driver type in the domain XML of the VM using the volume (`virsh
  dumpxml`), `-` when the volume is not attached.

A record that disagrees with the file breaks VMs on the next Nova refresh (cold or live
migration, resize, hard reboot) once Nova stops probing the file itself. Platform9 asked
Tintri to run the matrix on VMstore with `vmstore_qcow2_volumes = false` on PCD 2026.8 (driver
3.0.9, with Platform9's Nova file-format check) and on PCD 2026.12 (driver 3.0.11 or later,
without that check), and to report failures. This script runs the same steps and writes the same table.

## Modes

| Command | Steps |
| --- | --- |
| `./run.sh <lab.env>` | One host: Platform9 steps 1 to 19 |
| `./run.sh --two-host <lab.env>` | Two hosts: volume migrate to the other cinder-volume host, then move the VM (T1 to T9). `LIVE=1` live migrates instead of the cold migration in T5 |
| `./run.sh --flip-phase create <lab.env>` | Flip test, part 1 (option on, with a driver before 3.0.12 such as 3.0.9): VM, boot volume and an empty qcow2 volume, kept |
| `./run.sh --flip-phase after <lab.env>` | Flip test, part 2, after the switch to raw volumes (the option off, or 3.0.12 or later deployed, which ignores it) and a restart: F1 to F9 on the old volumes, then cleanup |
| `./run.sh --flip-phase check <lab.env>` | After the switch, instead of `after`: K1 to K15 on the kept volumes while their records are still what phase create left; keeps everything, so it can run again after a driver swap or an upgrade |
| `./run.sh --flip-phase cleanup <lab.env>` | Deletes what phase create and the checks kept |

### Steps and Platform9's numbers

One host (same numbers as Platform9's single-host tables):

| # | Operation | Volume shown |
| --- | --- | --- |
| 1 | Create empty volume | empty volume |
| 2 | Create from image | image volume |
| 3 | Extend, detached (1 to 2 GB) | image volume |
| 4 | Snapshot, offline | image volume |
| 5 | Create from snapshot (+1 GB) | new volume (disk must be 3 GB) |
| 6 | Clone (+1 GB) | clone (disk must be 3 GB) |
| 7 | Extend, detached, with a snapshot (2 to 3 GB) | image volume |
| 8 | Boot VM from the clone | clone |
| 9 | Attach empty volume | empty volume |
| 10 | Snapshot, online (boot volume, `--force`) | clone |
| 11, 12, 13 | Stop / start, soft reboot, hard reboot | clone; `b` rows: the empty volume |
| 14 | Extend, attached (1 to 2 GB, API 3.42) | empty volume |
| 15 | Delete online snapshot | clone |
| 16 | Detach | empty volume |
| 17 | Stop / start after all changes | clone |
| 18 | Boot from image, Nova creates the volume (on `VOLUME_TYPE`, compute API 2.67) | Nova's volume, renamed `<PREFIX>-nova-vol` |
| 19 | Stop / start, hard reboot that VM | Nova's volume |

Two hosts (Platform9's "volume migrate, then move the VM" table): T1 boot from image on SRC,
T2 data volume from image, T3 migrate it to the other cinder-volume host, T4 attach, T5 cold
migrate the VM to DST (live with `LIVE=1`), T6 stop / start and hard reboot on DST, T7 detach
and extend the migrated volume, T8 cold migrate back to SRC, T9 resize the VM to a 2-vCPU
flavor. `b` rows show the data volume. PCD confirms cold migrations and resizes by itself
within seconds, so T5, T8 and T9 pass on the result (the VM is ACTIVE on the target host, or
on the new flavor) whether or not the run saw `VERIFY_RESIZE`.

Flip test (Platform9's "created with qcow2 on, then switched off" table): C1 to C3 in phase
create (empty volume, VM booted from an image volume, empty volume attached); F1 cinder-volume
restarted with the VM running, F2 stop / start and hard reboot, F3 online snapshot of the old
volume then stop / start, F4 detach it, F5 clone it (+1 GB), F6 volume from that snapshot
(+1 GB), F7 extend the old volume detached while it has a snapshot, F8 attach the post-flip
clone and stop / start, F9 new empty volume.

Phase create also keeps, for phase check: C4 a data volume created from an image, attached to
the VM; C5 `FLIP_SPARES` (default 3) detached image volumes; C6 as many detached empty volumes
holding a data pattern (written with `qemu-io` on the cinder-volume host, right after
creation). Each check uses one spare of each kind.

Out-of-sync check (phase check): what works while volumes created before the switch keep the
records they were created with (with the option on, drivers before 3.0.11, 3.0.9.1 excepted,
recorded image volumes as qcow2 although their files are raw), for example between a driver
swap or a PCD upgrade and Platform9's database fix. Rows `K<n>`, `K<n>b` and `K<n>c` show the
boot volume, the data volume from an image and the empty volume. K1 VM running at the start,
K2 stop / start, K3 soft reboot, K4 hard reboot; with `DST_COMPUTE_ID`: K5 cold migrate the VM to the other host (live with
`LIVE=1`), K6 hard reboot there, K7 resize (1 to 2 vCPUs, or back), K8 cold migrate back;
K9 extend a spare image volume detached (+1 GB); with two `VOLUME_HOSTS`: K10 move a spare
empty volume to the other cinder-volume host and check its data, K11 attach it and hard
reboot, K12 detach and extend it (+1 GB); K13 clone the data volume (+1 GB), K14 attach the
clone and hard reboot, K15 new empty volume. K10 to K12 run last, after K15. K11 and K12 run
whenever the move completed, even if K10 found the data damaged: they record what an attach
and a detached extend do with the file as the move left it. If the VM is not ACTIVE after
K12, the check resets it and hard reboots it, so the next check starts from a running VM.
Rows the lab cannot run (one compute or cinder-volume host) are n/a. The report states the driver, the option and whether Nova
probes the file format (Platform9's Nova file-format check, in PCD 2026.8 releases).

### Result of a row

| Result | Rule | Counts as |
| --- | --- | --- |
| match | file, record (or none) and libvirt (or not attached) agree, and after an extend or a "+1 GB" create the disk has the Cinder size | PASS |
| unexpected format | a new empty volume (rows 1, C1, F9, K15) is not in the format the driver and option give: raw with 3.0.12 and later whatever the option says (VME-37), qcow2 with an older driver and the option on, raw with the option off. Not checked when the driver version or the option cannot be read, or hosts disagree on an older driver | FAIL |
| record drift | a record exists and differs from the real file | FAIL |
| libvirt mismatch | libvirt opens the volume with a type other than the real file | FAIL |
| silent failure | the operation succeeded but the disk's virtual size is not the Cinder size | FAIL |
| failed | the operation ended in an error state, timed out, or the volume file is missing | FAIL |
| not run | an earlier step it depends on failed | FAIL |
| n/a | the API did not apply an in-use extend and the volume stayed `in-use` at its old size (backend without online extend, for example 3.0.9) | not counted |

`qcow2-overlay` matches a `qcow2` record. The libvirt column reads `unchecked` when the
compute host has no ssh access; those rows are judged on file and record only.

## Expected results

From the code, not measured. The run history below records what was measured.

| Driver, option | Expected |
| --- | --- |
| 3.0.9, on | 2 record drift (image volume: raw file recorded qcow2); 3 and 7 failed (`Image is not in qcow2 format`); 18 record drift (libvirt still raw: the Nova patch probes the file); 14 n/a; the rest match. Clones and volumes from snapshots (5, 6) have no record |
| 3.0.9, off | every row match except 14 n/a |
| 3.0.11, on | 2, 3, 7 and 18 match (image volumes recorded raw); 14 n/a (online extend arrives in 3.0.12) |
| 3.0.12-rc1, on | 1 unexpected format: the empty volume is qcow2, recorded qcow2 (rc1 still honoured the option but reports 3.0.12); every other row match |
| 3.0.12-rc2 and later, on, off or unset | every row match; 1 is a raw file recorded raw whatever the option says (VME-37 acceptance: run it with the option on); 14 extends in use; T3 and T7 are the volume migration cases VME-29 fixes |
| Flip test: create with 3.0.9 and the option on, then 3.0.12-rc2 or later (option on or off) | C1 and C3 qcow2 recorded qcow2; C2, C4, C5 record drift (raw files recorded qcow2); after the switch F9 and K15 are raw files recorded raw; the old qcow2 volume and its clone (F5) and volume from snapshot (F6) stay qcow2 with no record on the copies; the image volumes keep their record drift until Platform9's database fix |

## Prerequisites

- ssh keys (BatchMode) to the CLI host (admin credentials in `CLI_RC`, sourced there, never
  copied) and to a cinder-volume host for `VOLUME_TYPE` (`CINDER_SSH`, required: the file
  and record columns come from it). ssh to the compute hosts for the libvirt column.
- One VM at a time of `FLAVOR_RAM_MB` on SRC (two-host: also on DST), a small bootable image
  (cirros), a VM network. The CLI must accept compute API 2.67 for step 18 and T1 (`--block-device
  ...,volume_type=...`) and volume API 3.42.
- Two-host: two cinder-volume hosts serving the backend (`VOLUME_HOSTS`) and two compute hosts.
  Live migration (`LIVE=1`) needs DST to offer SRC's QEMU machine type; the precheck checks it.

The precheck prints, for every host in `LOG_SSH`, the effective `vmstore_qcow2_volumes` for the
backend (read from the config directory in the order cinder-volume reads it; nothing else is
read) and the driver version from the last start line in the log, then the format new empty
volumes must have (`new empty volumes must be: raw` with 3.0.12 and later). The same values
head `matrix.md`. Hosts that disagree are reported.

## Run

```bash
cd test/lab/format-matrix
cp lab.env.example my-lab.env           # placeholders: fill in your lab; keep it out of the repo
PCD_RELEASE="2026.8" ./run.sh my-lab.env            # one host, about 30 minutes
./run.sh --two-host my-lab.env                      # two hosts, about 30 minutes
```

Flip test. Phase create needs the option on and a driver that still creates qcow2 volumes,
that is a driver before 3.0.12 (3.0.9 in the full suite): 3.0.12 creates raw volumes whatever
the option says, so phase create refuses to start with it. Phases after and check need the
backend to create raw volumes: the option off, or 3.0.12 or later deployed (it ignores the
option, so it may stay on, as after an upgrade that leaves the blueprint unchanged). `FORCE=1`
overrides both checks.

```bash
../driver-swap/swap.sh deploy my-lab.env v3.0.9 <host> ...       # every host serving the backend, option on
./run.sh --flip-phase create my-lab.env
../driver-swap/swap.sh deploy my-lab.env <3.0.12 ref> <host> ... # or switch the option off instead
./run.sh --flip-phase after my-lab.env
../driver-swap/swap.sh rollback my-lab.env <host> ...            # back to the pre-test driver
```

To switch a backend to raw volumes for good, remove the `vmstore_qcow2_volumes` line (leave it
unset rather than `false`) on every cinder-volume host serving the backend and restart
cinder-volume. On PCD change it in the cluster blueprint: a hand edit of `cinder.conf` is
rewritten within seconds (see `driver-swap.md`). oslo.config logs its own deprecation notice
whenever the option is present, even when it is false; the driver's warning appears only when
it is true, and from 3.0.12-rc2 says that it is ignored.

Out-of-sync check instead of phase after (two-host lab.env for K5 to K8 and K10 to K12):

```bash
./run.sh --flip-phase create my-lab.env                        # option on, driver before 3.0.12
# deploy 3.0.12 or switch the option off, then as often as needed (after a driver swap, an upgrade):
LABEL="3.0.9, records as created" ./run.sh --flip-phase check my-lab.env
./run.sh --flip-phase cleanup my-lab.env
```

Phase create keeps its objects and writes a state file under `${TMPDIR:-/tmp}/<PREFIX>-flip/`;
use the same `PREFIX` and `TMPDIR` for phase after. If phase after finds that new volumes would
still be qcow2 (the option on with a driver before 3.0.12), it stops without deleting anything,
so the switch can be done and phase after rerun.

Output: the run log and `matrix.md` in the output directory (path printed at the end). Send
`matrix.md` to Platform9 as it is. Do not commit run outputs to this repository.

Exit codes: `0` every row matched (n/a allowed), `1` a row failed, `2` precheck or setup problem.

## Safety and cleanup

- Only `<PREFIX>-*` objects are created; Nova's boot volume is renamed `<PREFIX>-nova-vol` as
  soon as it exists. The precheck refuses to start if `<PREFIX>-*` objects exist (except flip
  phases after, check and cleanup, which use the kept ones).
- Nothing is written to volume files, except the data pattern flip phase create writes into
  its own spare empty volumes (`qemu-io`, detached, right after creation); other file checks
  use `qemu-img info -U`, `qemu-img check -U` and `qemu-io -r -U` (read-only).
- Phase check keeps everything. A volume a check leaves in `error_extending` (an extend that
  failed) is reset to `available`, so later checks and cleanup can use it.
- Cleanup runs on any exit: VMs, then volumes newest first, then snapshots, repeated until
  nothing is left (a volume with snapshots is deleted in the next round). Snapshots are
  deleted after the volumes made from them because VMstore refuses to delete a snapshot a
  clone still uses, and drivers before 3.0.12 then report it deleted while the array keeps it.
- Other servers, volumes and snapshots are listed before and after the run and any difference
  is reported.

Manual cleanup after a hard interruption, on the CLI host:

```bash
source /root/admin.rc; export OS_REGION_NAME=<region>
openstack server list --all-projects --name '^<PREFIX>-'          # delete --wait each
openstack volume list --all-projects --long | grep ' <PREFIX>-'   # volumes from snapshots and clones first
openstack volume snapshot list --all-projects | grep ' <PREFIX>-'
openstack flavor list --all | grep <PREFIX>-
```

and remove `/root/<PREFIX>-lab` on the cinder-volume host and `${TMPDIR:-/tmp}/<PREFIX>-flip`
on the workstation.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| 18 or T1 not run, `--block-device` or `volume_type` rejected | The CLI or Nova does not accept compute API 2.67. Update python-openstackclient on the CLI host. |
| T5 or T8 `VM ERROR`, `No valid host` | DST (or SRC) has no placement memory for the flavor. Free capacity or lower `FLAVOR_RAM_MB`. |
| T5 or T8 `VM on <host>, not <target>` | Nova did not move the VM (scheduling failed, the VM stays ACTIVE where it was). Check placement capacity on the target and the nova-conductor log. |
| T9 `flavor still ...` | The resize did not apply. Check that SRC has capacity for 2 vCPUs. |
| T3 `migration error` | `VOLUME_HOSTS` must be cinder-volume host names serving the same backend, both up. |
| libvirt column `unchecked` | No `SRC_COMPUTE_SSH` / `DST_COMPUTE_SSH`, or the VM runs on a host not in the env file. |
| precheck: hosts disagree on `vmstore_qcow2_volumes` | Finish or roll back the option change on every host serving the backend first. With 3.0.12 on every host it does not matter: the option is ignored. |
| row 1, C1, F9 or K15 `unexpected format` | The new empty volume is not in the format the driver and option give. With 3.0.12 it is a qcow2 file: a host serving the backend runs a build that still honours the option (3.0.12-rc1 also reports 3.0.12, or an older driver); check every host with `swap.sh status`. |
| phase create: `needs a driver before 3.0.12` | 3.0.12 creates raw volumes whatever the option says. Deploy 3.0.9 (or another driver before 3.0.12) on every host serving the backend for phase create, then the driver under test. |

## Run history

| Date | Lab | Release | Driver | Option | Mode | Match | Failed | n/a | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
