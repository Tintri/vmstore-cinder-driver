# Runbook: revert to snapshot lab test (VME-29)

Script: `test/lab/revert/run.sh`. Issue: VME-29.

## What it tests

`cinder revert-to-snapshot` (API 3.40) puts a volume back to its latest snapshot. Up to 3.0.11
the driver had no `revert_to_snapshot`, so what happened was decided by the PCD Cinder build,
not by the driver. Two labs, measured by hand on 2026-11-29:

- **PCD 2026.8, driver 3.0.9.** Cinder's `NfsDriver` has no NFS revert of its own:
  its `_revert_to_snapshot` raises `NotImplementedError`, and Cinder falls back to its generic
  revert (`_revert_to_snapshot_generic`): a temporary volume made from the snapshot (a VMstore
  clone, named `[revert] temporary volume created from snapshot <id>`), attached on the
  cinder-volume host and copied over the volume, exactly the volume size (`Volume copy
  1024.00 MB`), then deleted. No backup snapshot is taken (`snapshot_revert_use_temp_snapshot`
  is False for NFS drivers).
  - A **raw** file is exactly the volume size: it came back byte for byte as it was at
    snapshot time (same md5).
  - A **qcow2** file is larger than the volume size (preallocated metadata: 1 GiB plus
    384 KiB for a 1 GiB volume). The copy wrote the data back but cut the file to exactly
    1 GiB: the last 6 clusters (the last 384 KiB of the virtual disk) were mapped past the
    end of the file and `qemu-img check` reported 6 errors ("Data may be corrupted, or
    further writes to the image may corrupt it"). Anything stored there, for example a GPT
    backup header, is lost. Cinder still reported the revert as successful.
- **PCD 2026.12, driver 3.0.11.** Cinder declares
  `class NfsDriver(remotefs.RevertToSnapshotMixin, remotefs.RemoteFSSnapDriverDistributed)`.
  The mixin's revert first reads the volume's snapshot info file, `volume-<id>.info`. VMstore
  volumes never have one (their snapshots live on the array), so every revert failed at once
  with `FileNotFoundError` on that file. Cinder only falls back to the generic copy on
  `NotImplementedError` or `AttributeError`, so the volume went to `error`, the snapshot back
  to `available`, and the file was not touched. No user message is recorded.

The 3.0.12 driver implements `revert_to_snapshot` (VME-29). It reads the file's own header,
not the format record:

- raw: raises `NotImplementedError`, so Cinder's generic copy runs (byte-exact for raw);
- qcow2, or a file whose format cannot be read: refused before anything is touched, with
  `VolumeDriverException` "Cannot revert volume <id> to snapshot <id>: its file is qcow2.
  Only raw volume files can be reverted; ...". Cinder has no other state for a failed revert,
  so the volume ends in `error` with its file unchanged.

Defining the method also replaces the mixin's revert on Cinder builds that have it.

Each check writes the pattern `0x5a` in two 64 MiB regions of the volume file (at 64 MiB,
clear of the boot data an image volume holds at its start, and at 960 MiB, the end of the
1 GiB volume) with `qemu-io` in the file's real format, takes a snapshot, overwrites both
regions with `0xc3`, and reverts.

| Check | Volume | Passes when |
| --- | --- | --- |
| **V1** | A raw file with a raw format record, or none: normally the new empty volume, which 3.0.12 creates raw whatever `vmstore_qcow2_volumes` says (older drivers: when the option is off). | The volume ends `available`, both regions hold `5a` again, and the file size and first 4 bytes are unchanged. The result also says whether the md5 equals the file at snapshot time. |
| **V2** | A qcow2 file: the new empty volume, with a driver that still creates qcow2 files (3.0.12-rc1 or older, `vmstore_qcow2_volumes` on). | Refused: the volume ends `error`, the file is unchanged (md5, size, regions `c3 c3`), `qemu-img check` is clean, and the cinder-volume log has `Cannot revert volume <id>`. Also passes if a future driver reverts it correctly: `available`, both regions `5a`, `qemu-img check` clean, file not smaller than at snapshot time. Fails when the file was cut short or the data is wrong, or on any other error. |
| **V3** | A raw file whose format record says `qcow2`: a volume made from `IMAGE_ID`, which driver 3.0.9 wrote raw and recorded qcow2 on a backend with the option on. | As V1. Shows that the header decides, not the record. |

The suite makes two volumes, `<PREFIX>-empty` and `<PREFIX>-image`, and gives each to the check
its file header and record fit; the empty volume is used first. A check with no fitting
volume is SKIP, with the files it found in the reason. The suite never changes
`vmstore_qcow2_volumes` or the driver.

From 3.0.12-rc2 the driver ignores `vmstore_qcow2_volumes` and creates every new empty volume
as a raw file (VME-37), so with 3.0.12 V2 is SKIP whatever the option says: the suite cannot
make a qcow2 volume file any more. The refusal V2 checks was measured on 2026-11-29 with the
PR #37 build (the revert code of 3.0.12-rc1) and the option on (run history); rc2 does not
change the revert code. Turning the option on no longer covers V2.

## Expected results

| Driver and Cinder | V1 | V2 | V3 |
| --- | --- | --- | --- |
| 3.0.9, PCD 2026.8: generic copy | PASS, byte-exact (with the option on, new empty volumes are qcow2: V1 SKIPs and the raw case is V3) | FAIL: file cut short (1074135040 -> 1073741824 bytes), `qemu-img check` rc 2 (measured by hand) | PASS: byte-exact, the record stays `qcow2` (measured by hand) |
| 3.0.11, PCD 2026.12: `RevertToSnapshotMixin` | FAIL: volume `error`, `FileNotFoundError` on `volume-<id>.info`, data unchanged (measured by hand) | FAIL the same way: `error`, file unchanged, but not refused by the driver | as V1, when the image volume is recorded qcow2 |
| 3.0.12-rc1 (VME-29 change), either Cinder | PASS (generic copy) | PASS with the option on: refused, volume `error`, file unchanged, the log names the refusal; SKIP with it off | PASS (generic copy); SKIP when the image volume is not recorded qcow2 |
| 3.0.12-rc2 and later, either Cinder, any option value | PASS (generic copy, on the raw empty volume) | SKIP: no qcow2 volume file (new empty volumes are raw, VME-37) | SKIP: 3.0.12 records image volumes raw |

## Prerequisites

- The `cinder` command (python-cinderclient, API 3.40 or later) on the CLI host, next to
  `openstack`. The precheck checks it.
- ssh keys (BatchMode) to the CLI host, the cinder-volume host and the `LOG_SSH` hosts. Admin
  credentials stay on the CLI host (`CLI_RC` is sourced there, never copied).
- On the cinder-volume host: `qemu-io`, `qemu-img` and the cinder-volume service's Python
  (`CINDER_VENV`), and the type's share mounted. The format record is read with
  `test/lab/volume-migration/volume_record.py`, copied to `/root/<PREFIX>-lab` for the run.
- A readable cinder-volume log on at least one `LOG_SSH` host, for V2: a refused revert and a
  Cinder error both end in `error`, and only the log tells them apart. Without one, the
  precheck stops only when V2 can run (`vmstore_qcow2_volumes` on and a driver before
  3.0.12-rc2); otherwise it warns and goes on, since V2 SKIPs. Logs are filtered from the run
  start in each host's own time zone.
- Project quota for 3 volumes (2 plus Cinder's temporary volume) and 2 snapshots. The
  precheck prints the free quota when the CLI reports it.
- `IMAGE_ID` (a small image such as cirros) for V3; without it V3 SKIPs.
- No VM or Nova capacity is needed.

## Run

```bash
cd test/lab/revert
cp lab.env.example my-lab.env     # edit hosts, type, image
./run.sh my-lab.env               # about 7 minutes
```

Run it from a workstation; it drives everything over ssh. Output goes to the terminal and to
a log file under `$TMPDIR` (path printed at the end).

Exit codes: `0` every check passed (SKIP allowed), `1` a check failed, `2` precheck or setup
problem (nothing tested; the checks are reported as SKIP when the volumes could not be made).

To test a driver build, deploy it first with `test/lab/driver-swap/swap.sh deploy` and roll it
back after (`docs/runbooks/driver-swap.md`).

## Reading the output

- `### precheck`: the backend of the type and the hosts serving it, the backend's
  `vmstore_qcow2_volumes`, whether the installed driver makes every new empty volume raw
  whatever the option says (3.0.12-rc2 and later; read from the driver code, since rc1
  reports the same version), and the free quota.
- `driver on <host>` and `revert path`: what the installed driver resolves, read with the
  service's own Python: which class provides `revert_to_snapshot` and `_revert_to_snapshot`,
  and whether Cinder's `NfsDriver` has `RevertToSnapshotMixin`. `the driver's own
  revert_to_snapshot decides` is 3.0.12; `Cinder's NFS revert` is the PCD 2026.12 Cinder
  without it; `Cinder's generic copy` is the PCD 2026.8 Cinder without it.
- `### ... create volumes`: each volume's file format, size, first 4 bytes (`514649fb` is
  qcow2) and format record. These decide which check uses which volume.
- Per check: `file at snapshot time` and `file before the revert` as
  `<format> <bytes> <md5> <first 4 bytes>`, then `after:` with the volume and snapshot status,
  the file, the pattern each region holds (`5a`, `c3` or `none`) and the record. `temporary
  volume` shows whether Cinder's generic copy ran. `log` lines are the cinder-volume lines
  for the volume that mention a revert.
- `=== cleanup` and `=== summary`: what was deleted, whether any other volume or snapshot
  changed during the run, and the V1 to V3 table.

## Safety and cleanup

- Named objects: volumes `<PREFIX>-empty` and `<PREFIX>-image`, snapshots
  `<PREFIX>-v1-snap`, `<PREFIX>-v2-snap` and `<PREFIX>-v3-snap`. The precheck refuses to
  start if any volume or snapshot named `<PREFIX>-*` exists.
- Cleanup runs on any exit, including failure or Ctrl-C: any temporary volume Cinder's
  generic revert made from one of this run's snapshots and left behind (matched by the
  snapshot ID in its name; reset to `available` first if stuck), then every snapshot of this
  run's volumes, then the volumes (reset to `available` first if a refused revert left them
  in `error`; only this run's volumes), and the helper directory on the cinder-volume host.
- The run writes to volume files directly only for its own volumes (pattern fill with
  `qemu-io`); every other file access is read-only (`md5sum`, `qemu-io -r`, `qemu-img check
  -U`).
- The suite never changes a driver, an option or a service.
- The script lists all other volumes and snapshots before and after, and reports any
  difference. With `image_volume_cache_enabled`, the first volume made from `IMAGE_ID` can add
  a Cinder image-cache volume (`image-<image id>`, in Cinder's internal project); it shows up
  in that difference and is Cinder's to keep, the suite leaves it.

### Manual cleanup after a hard interruption

If the workstation or ssh session dies (cleanup cannot run), on the CLI host:

```bash
source /root/admin.rc; export OS_REGION_NAME=<region>
openstack volume list --all-projects --long | grep -e ' vme29-' -e '\[revert\]'   # temporary volumes name a snapshot ID
openstack volume snapshot list --all-projects | grep ' vme29-'                     # delete these after any temporary volume
openstack volume set --state available <id>                                         # only for this run's volumes left in error
openstack volume delete <id>
```

Then remove `/root/vme29-lab` on the cinder-volume host. Replace `vme29` with your `PREFIX`.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `'cinder' (python-cinderclient) with revert-to-snapshot (API 3.40) not working` | Install python-cinderclient on the CLI host, or use a CLI host that has it. |
| V1 or V3 FAIL `volume error: [Errno 2] No such file or directory: 'volume-<id>.info'` | Cinder's NFS revert (`RevertToSnapshotMixin`) ran: a driver without `revert_to_snapshot` (3.0.11 or older) on a Cinder build that gives `NfsDriver` the mixin. Deploy 3.0.12. |
| V2 FAIL `file cut short`, `qemu-img check rc=2` | Cinder's generic copy ran on a qcow2 file: a driver without `revert_to_snapshot` on a Cinder build without the mixin. Deploy 3.0.12. |
| V2 FAIL `volume error, file unchanged, but not refused by the driver` | The revert failed in Cinder, not in the driver; the reason is in the result. With 3.0.12 installed, check the `revert path` line: another driver is loaded. |
| V2 FAIL with no refusal although `revert path` names the driver | The `LOG_SSH` host that handled the request has no readable log, or `CINDER_LOG` is wrong: the refusal is only in the cinder-volume log. |
| A refused revert in production | The volume is in `error` and its file is unchanged. Reset it with `openstack volume set --state available <id>` and create a new volume from the snapshot instead. |
| V1 SKIP `no raw volume file` | New empty volumes are qcow2 (a driver before 3.0.12-rc2, `vmstore_qcow2_volumes` on) and the image volume is recorded qcow2: the raw case is V3. |
| V2 SKIP `needs a qcow2 volume file` | New empty volumes are raw: expected with 3.0.12-rc2 and later, which ignore `vmstore_qcow2_volumes`, and with older drivers when the option is off. See "What it tests". |
| `other volumes or snapshots changed` lists `image-<image id>` | Cinder's image cache added an entry for `IMAGE_ID` (see "Safety and cleanup"). |

## Run history

| Date | Lab | Driver | V1 | V2 | V3 | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-11-29 | lab B, PCD 2026.12, `vmstore_qcow2_volumes = false` | 3.0.12 with this change (b441f77) | PASS | SKIP | SKIP | V1 reverted by Cinder's generic copy, md5 equal to the file at snapshot time; the same Cinder failed every revert with 3.0.11 (missing `.info` file). V2: no qcow2 files with the option off. V3: 3.0.12 records image volumes raw. Cleanup complete. |
| 2026-11-29 | lab A, PCD 2026.8, `vmstore_qcow2_volumes = true` | 3.0.12 with this change | PASS | PASS | SKIP | V1 on the image volume (raw file recorded raw): reverted byte-exact. V2: refused, volume `error`, qcow2 file unchanged (md5, 1074135040 bytes, `qemu-img check` clean); with 3.0.9 the same revert cut the file to 1073741824 bytes. V3: 3.0.12 records image volumes raw. Cleanup complete. |
