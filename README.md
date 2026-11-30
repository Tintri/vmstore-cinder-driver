# VMstore Openstack cinder driver (NFS)

## Compatibility matrix

|Vmstore version|Cinder driver version|
|---|---|
|>=6.0.1.1|>=3.0.10|

## Prerequisites

Install NFS client

```bash
apt install nfs-common
```

## Installation

Clone Vmstore driver for the desired version:

```bash
git clone -b <branch> https://github.com/Tintri/vmstore-cinder-driver.git
```

Create vmstore folder and copy the files

```bash
mkdir -p /usr/lib/python3/dist-packages/cinder/volume/drivers/vmstore
cp -r vmstore-cinder-driver/* /usr/lib/python3/dist-packages/cinder/volume/drivers/vmstore/
```

Note: the exact cinder location might differ depending on your installation.

Configure `/etc/cinder/cinder.conf` to use the Vmstore cinder driver.
Example configuration:

```conf
[DEFAULT]
default_volume_type = vmstore
enabled_backends = vmstore

[vmstore]
volume_driver = cinder.volume.drivers.vmstore.nfs.VmstoreNfsDriver
nas_host = <VMstoreDataIP>
nas_share_path = <VMstoreSharePath>  # example: /tintri/cinder
nfs_mount_options = vers=3
vmstore_user = <VMstore_UserName>
vmstore_password = <VMstore_Password>
vmstore_rest_address = <VMstoreAdminIP, or FQDN>
volume_backend_name = vmstore
# vmstore_qcow2_volumes is deprecated and ignored: leave it unset (new volumes are raw).
```

**Cinder `snapshot_same_host`:** keep it `true` (the Cinder default, `[DEFAULT]` section of `cinder.conf`). With `true`, Cinder creates a volume from a snapshot on the snapshot's own backend, so the driver clones it on the VMstore array. `false` lets the scheduler place the new volume on another backend, and the driver then uses the cross-backend path (clone on the source array and move the file, see [Cross-backend clone](#cross-backend-clone)), which is not supported for production in 3.0.12.

### List of configuration Parameters

|Configuration Option|Type|Default Value|Required|Description|
|-|-|-|-|-|
|`vmstore_rest_address`|String|-|yes|IP address or hostname for management communication with Vmstore REST API interface.|
|`vmstore_rest_protocol`|String|`https`|no|Vmstore RESTful API interface protocol.|
|`vmstore_rest_port`|Integer|`443`|no|Vmstore RESTful API interface port.|
|`nas_host`|String|-|yes|Vmstore data IP for volume mount, IO operations.|
|`vmstore_user`|String|`admin`|yes|Username to connect to Vmstore REST API interface.|
|`vmstore_password`|String|-|yes|User password to connect to Vmstore RESTful API interface.|
|`vmstore_rest_connect_timeout`|Float|`30`|no|Specifies the time limit (in seconds) to establish connection to Vmstore REST API interface.|
|`vmstore_rest_read_timeout`|Float|`300`|no|Specifies the time limit (in seconds) for Vmstore REST API interface to send a response.|
|`vmstore_rest_backoff_factor`|Float|`1`|no|Specifies the backoff factor to apply between connection attempts to Vmstore REST API interface.|
|`vmstore_rest_retry_count`|Int|`5`|no|Number of extra attempts for a VMstore REST API request, with exponential backoff (`vmstore_rest_backoff_factor`). A request is sent again when it did not reach VMstore (connection refused, host name not resolved, or connect timeout), whatever its method. GET and DELETE requests are also sent again after a 5xx answer or a dropped connection. Never sent again: 4xx answers (after a 401 the driver logs in again and sends the request once more), read timeouts, and TLS errors. POST requests that create snapshots or clones (`cinder/snapshot`, `cinder/clone`, and `vm` for remote clones) are never sent again once they may have reached VMstore. Driver setup also tries this many more times to reach VMstore. 0: one attempt.|
|`vmstore_refresh_retry_count`|Int|`1`|no|Number of extra attempts for the hypervisor refresh request (`POST cinder/host/refresh`), with the backoff of `vmstore_rest_backoff_factor`. VMstore ignores a refresh for a host already in its queue, so the request is sent again when it did not reach VMstore (connection refused, host name not resolved, or connect timeout), after a dropped connection, and after a 5xx answer (VMstore answers a full refresh queue with HTTP 500 ERR-API-9926) or HTTP 429. Never sent again: other 4xx answers (after a 401 the driver logs in again and sends the request once more), read timeouts, and TLS errors. 0: one attempt.|
|`vmstore_qcow2_volumes`|Boolean|`False`|no|**Deprecated since 3.0.12 and ignored from 3.0.12 (rc2 and later): remove the line, leave it unset.** New volumes are always raw; `True` only logs a warning. Before 3.0.12 it created new volumes as qcow2 files. See [Volume format: raw](#volume-format-raw).|
|`vmstore_mount_point_base`|String|`$state_path/mnt`|no|Base directory containing NFS share mount points.|
|`vmstore_sparsed_volumes`|Boolean|`True`|no|Defines whether the volumes need to be thin-provisioned.|
|`vmstore_dataset_description`|String|-|no|Human-readable description for the backend.|
|`vmstore_refresh_openstack_region`|String|``|no|OpenStack region for Vmstore hypervisor refresh call.|
|`vmstore_openstack_hostname`|String|-|no|OpenStack controller hostname or IP. Used for VMstore hypervisor refresh. If not set, attempts to resolve from Keystone config.|
|`vmstore_stats_cache_period`|Int|59|no|Period in seconds for caching volume statistics. Stats will be refreshed only if the cache is older than this value. Set to 0 to disable caching.|
|`vmstore_online_extend_nova_check`|Boolean|`True`|no|When extending an attached qcow2 volume, ask Nova whether every attached instance is shut off and, if so, resize the file in the driver. Requires the `[nova]` section credentials. If disabled, attached qcow2 volumes are always left to Nova to resize.|
|`vmstore_nova_api_timeout`|Int|`30`|no|Timeout in seconds for the Nova API call used by `vmstore_online_extend_nova_check`.|
|`vmstore_get_vd_timeout`|Int|`8`|no|Cap in seconds on the sleep between two virtual disk lookups. The sleep starts at `vmstore_snapshot_poll_initial_delay` and doubles after each failed lookup. Despite its name, it is not a timeout on a lookup request.|
|`vmstore_virtual_disk_retries`|Int|`3`|no|Number of virtual disk lookups before failing (lookups, not retries: `3` means at most 3 lookups). The sleep between lookups grows exponentially up to `vmstore_get_vd_timeout`; a failed lookup triggers a hypervisor refresh, limited by `vmstore_refresh_cooldown`.|
|`vmstore_refresh_cooldown`|Int|`600`|no|After a failed virtual disk lookup, refresh the hypervisor for that volume at most once per this many seconds; lookups still retry. `0` refreshes before every retry, as before 3.0.12.|
|`vmstore_snapshot_poll_timeout`|Int|`30`|no|Maximum total time in seconds to poll for a snapshot by name when the driver has no VMstore UUID for it (see [Snapshot polling](#snapshot-polling)).|
|`vmstore_snapshot_poll_initial_delay`|Float|`0.5`|no|First sleep in seconds between two snapshot polls, doubled after each up to `vmstore_snapshot_max_delay`. Also the first sleep between two virtual disk lookups, doubled up to `vmstore_get_vd_timeout`.|
|`vmstore_snapshot_max_delay`|Float|`12.0`|no|Cap in seconds on the sleep between two snapshot polls.|
|`vmstore_use_volume_locks`|Boolean|`True`|no|When True, coordination locks are scoped per volume, allowing concurrent operations on different volumes. Set to False for legacy backend-wide locking.|
|`cross_backend_clone_use_repl_path`|Boolean|`False`|no|Controls how a volume is created from a snapshot that resides on a different VMstore backend. When False (default), the clone is created on the source backend and the file is moved to the destination. When True, the driver attempts to use a VMstore replication path to remotely clone the data, and falls back to the file-move workflow if no replication path from the source to the destination backend exists. **Not supported for production in 3.0.12** (see [Cross-backend clone](#cross-backend-clone)): leave it `False`, and do not set it to `True` on TxOS 6.0.x.|
|`vmstore_task_timeout`|Int|`86400`|no|Maximum time in seconds to wait for a VMstore async task (such as a replication-path remote clone) to complete. Defaults to 24 hours.|
|`vmstore_task_poll_interval`|Int|`5`|no|Interval in seconds between polls while waiting for a VMstore async task to complete.|

### Volume format: raw

From 3.0.12 (rc2 and later) every new empty volume that is not encrypted is a raw file recorded `raw`, whatever `vmstore_qcow2_volumes` says, and so is every volume created from an image. Encrypted volumes start differently and are handled as raw; see the bullet below. The option is deprecated and ignored: a backend with it set to `True` logs one warning that it is ignored, and the backend always reports the pool capability `vmstore_qcow2_volumes: False`. VMstore takes snapshots and clones on the array and raw volumes are sparse files, so qcow2 adds nothing, while with qcow2 the format Cinder records can drift from the file and break VMs on their next migrate, resize or hard reboot.

- **Remove the option.** Delete the `vmstore_qcow2_volumes` line from the backend's section on every cinder-volume host that serves the backend, then restart cinder-volume on each of them. Leave it unset rather than `False`: oslo.config logs its own deprecation notice whenever the option is present, even when it is `False`; the driver's warning appears only when it is `True`. On Platform9 PCD, change it in the cluster blueprint: a hand edit of `cinder.conf` is rewritten.
- **Clones and volumes from snapshots** are array copies of their source file, so they are not always raw. A copy of an existing qcow2 volume is still a qcow2 file, and it gets no format record: a new volume inherits its source's record only when that record is `raw`.
- **Existing qcow2 volumes keep working** side by side with raw ones (attach, extend, snapshots, clones, migration within the share), except for revert: **in 3.0.12, revert to snapshot works for raw files only.** A qcow2 file is refused and left unchanged; Cinder marks the volume `error`, and since its data is intact an administrator can set it back with `cinder reset-state --state available <volume>`. To get the snapshot's data, create a new volume from the snapshot.
- **Old format records.** With `vmstore_qcow2_volumes` on, every driver before 3.0.11 except 3.0.9.1 recorded volumes created from an image as `qcow2`, although their files are raw. 3.0.12 handles them as raw (attach, extend and migrate trust a raw file over a stale `qcow2` record) but never rewrites a record. The platform operator has to correct the Cinder and Nova records; on Platform9 PCD that is a Platform9 database update.
- **Volume migration (3.0.12):** moving a volume to a host that serves the same VMstore share copies nothing; the file stays and only the volume's host changes, so qcow2 volumes keep their format and record. To another share or array, a qcow2 file is refused (Cinder's generic copy would cut it). A raw file is left to Cinder's generic copy; when the destination is a VMstore backend, only if it reports creating raw volumes (`vmstore_qcow2_volumes: False`, 3.0.12 or later). Cinder skips `migrate_volume` and goes straight to its generic copy for `--force-host-copy` and for a retype that migrates the volume: from 3.0.12-rc2 the driver refuses that copy for a qcow2 file, and any generic copy that would change the volume's encryption.
- **Encrypted volumes** (a volume type with encryption) do not start as raw files, and the driver handles them as raw whatever their format record says:
  - Cinder creates a new empty encrypted volume as a small qcow2 placeholder with LUKS inside (about 2.3 MB for a 1 GB volume), recorded `raw`. Drivers before 3.0.12 could record `qcow2` for it; the record does not matter.
  - On its first attach, before Nova opens it, the driver grows the file to the volume size and logs the warning `smaller than its size` for it. Nova then reformats it as a raw LUKS file, and the guest sees the volume size minus the LUKS header.
  - A volume created from an image with an encrypted volume type is written by the driver as a raw LUKS file of the volume size (3.0.12-rc2 and later).
  - Extend grows the file with `truncate`, revert goes through Cinder's generic copy, and migration follows the raw rules above. Cinder's generic copy is refused when it would change the volume's encryption (a retype between an encrypted and an unencrypted type, or between different encryption settings).
- **Converting existing qcow2 volumes to raw** is a separate, VMstore-side procedure, not part of the driver.

Design and plan (deprecated in 3.0.12, raw enforced for new volumes from 3.0.12 rc2, then removal): [ADR-0005](docs/adr/0005-raw-volumes-qcow2-deprecated.md).

### Performance Tuning

After a volume or snapshot is created, VMstore may take a moment to populate its internal index. The driver uses exponential backoff and retries to wait for this, controlled by the options below. These defaults are calibrated for a local-network deployment; high-latency or bursty environments benefit from higher values.

#### Virtual disk rediscovery

When a create or clone operation completes, the driver queries VMstore for the resulting virtual disk. If it is not yet visible, the driver fires a hypervisor refresh (at most once per `vmstore_refresh_cooldown` per volume) and retries with exponential backoff:

- `vmstore_virtual_disk_retries`: how many lookups before failing, the first one included (default: 3)
- `vmstore_get_vd_timeout`: cap in seconds on the sleep between two lookups (default: 8). The sleep starts at `vmstore_snapshot_poll_initial_delay` and doubles after each failed lookup; this is not a timeout on the lookup request
- `vmstore_refresh_cooldown`: at most one hypervisor refresh per volume in this many seconds (default: 600). A volume that stays missing is usually one whose association VMstore has lost (alert LOG-VCACHE-0067); refreshing it before every retry only loads the array.

#### Snapshot polling

`create_snapshot` does not poll: it takes the VMstore snapshot UUID from VMstore's answer and records it in the Cinder snapshot's `provider_id`, and deleting the snapshot or creating a volume from it uses that UUID. The driver polls the snapshot list by name only when it has no UUID for a snapshot: a snapshot created by a driver before 3.0.12 (no `provider_id`), the temporary snapshot of a volume clone when VMstore's answer holds no UUID, and the source snapshot of a cross-backend clone. Backoff starts at `vmstore_snapshot_poll_initial_delay` and doubles each cycle, capped at `vmstore_snapshot_max_delay`, until `vmstore_snapshot_poll_timeout` is reached:

- `vmstore_snapshot_poll_timeout`: total polling window in seconds (default: 30)
- `vmstore_snapshot_poll_initial_delay`: first poll delay in seconds (default: 0.5)
- `vmstore_snapshot_max_delay`: maximum single sleep in seconds (default: 12.0)

#### Concurrency

`vmstore_use_volume_locks` (default True) scopes coordination locks per volume so that operations on different volumes can proceed in parallel. Set to False only if you need the legacy single-lock behaviour for compatibility with older deployments.

#### Cross-backend clone

When a volume is created from a snapshot that lives on a *different* VMstore backend, the driver clones the data across backends.

**Not supported for production in 3.0.12.** Keep Cinder's `snapshot_same_host = true` (the default, see the note under [Installation](#installation)): Cinder then creates a volume from a snapshot on the snapshot's own backend and never takes this path. Do not set `cross_backend_clone_use_repl_path = true` on TxOS 6.0.x.

Two workflows are available, selected per backend by `cross_backend_clone_use_repl_path`:

- **File move (default, `False`):** the driver clones the snapshot on the source VMstore, then moves the resulting file to the destination share. This works between any two backends with no additional VMstore configuration.
- **Replication path (`True`):** the driver uses the VMstore's native replication infrastructure to remotely clone the snapshot directly to the destination. This requires a configured replication path from the source to the destination VMstore; if none exists, the driver logs a warning and falls back to the file-move workflow above. The wait for the remote clone task is bounded by `vmstore_task_timeout` and polled every `vmstore_task_poll_interval` seconds; a task that does not end in success fails the create.

#### Environment profiles

| Environment | Suggested overrides |
|---|---|
| Standard LAN deployment | Defaults are appropriate |
| High-latency or WAN-linked controller (e.g. PF9 multi-region) | `vmstore_snapshot_poll_timeout = 120`, `vmstore_virtual_disk_retries = 5`, `vmstore_rest_retry_count = 10` |
| Large deployment with many concurrent volumes | Keep `vmstore_use_volume_locks = True`; raise `vmstore_stats_cache_period` to 120–300 |

### Extending attached volumes

Since 3.0.12 the driver reports `online_extend_support`, so `cinder extend` (API microversion 3.42 or later) works on `in-use` volumes. The guest sees the new size without a restart; growing the partition and filesystem inside the guest is still up to the user.

- **raw volumes:** the driver grows the file, then Nova resizes the guest disk.
- **qcow2 volumes:** the driver never modifies the file while an instance may be using it (VMstore shares are mounted `nolock`, so the Cinder host cannot see qemu's lock). Nova/qemu resizes it. If the instance is shut off, Nova skips the resize; the driver then resizes the file itself after Nova confirms the instance is shut off (`vmstore_online_extend_nova_check`). Otherwise the file is grown before the volume's next attach (attach, unshelve or cold migration); starting or rebooting the instance does not apply it.
- **Attach-time grow:** on a new attach, a file smaller than the volume size is grown first, under the volume lock, unless another attachment is already attached. The driver logs a warning: `Volume <id> file is <n> bytes, smaller than its size <size>G (an online extend Nova did not apply, or an encrypted volume before its first attach); growing it before attach.` Every encrypted volume logs it once, on its first attach (see [Volume format: raw](#volume-format-raw)).
- For a running instance, Cinder reports success once it has notified Nova; if Nova's resize then fails, the error is only in Nova's instance actions and logs.
- The driver never shrinks a file: an extend to a size smaller than the current file fails.
- A failed extend leaves the volume at its original size and data; Cinder marks it `error_extending`, and an administrator can recover it with `cinder reset-state --state in-use <volume>`. The exception is an instance started while its qcow2 file was being resized offline: the extend fails after the resize, and the image should be checked with `qemu-img check` first.
- Before 3.0.12, extending a *detached* volume created from an image could fail with `Image is not in qcow2 format` (VMTS-252): with `vmstore_qcow2_volumes` on, drivers before 3.0.11 (except 3.0.9.1) recorded image volumes as `qcow2` although their files are raw. 3.0.11 records `raw` for volumes created from then on; 3.0.12 also handles volumes created earlier as raw, without rewriting their records (see [Volume format: raw](#volume-format-raw)). See ADR-0004.

Design and lab evidence: [docs/adr/0004-online-extend-of-attached-volumes.md](docs/adr/0004-online-extend-of-attached-volumes.md).

### Restart Openstack Cinder service

```bash
sudo systemctl restart openstack-cinder-volume.service
```

---

## Testing

The test strategy is described in [docs/testing-plan.md](./docs/testing-plan.md).
At the moment, Level 1 and Level 2 from that plan are implemented.

### Implemented levels

| Level | Status | Description |
|---|---|---|
| Level 1 | Implemented | Unit tests for `nfs.py`, `api.py`, and `utils.py` with VMstore and Cinder dependencies mocked. |
| Level 2 | Implemented | In-process Cinder functional tests using the official `cinder/tests/functional/` infrastructure with the VMstore REST API mocked in-process. |
| Level 3 | Planned | Containerized multi-service integration environment. |
| Level 4 | Planned | DevStack plus a real VMstore appliance for release validation. |

### Test environment

All automated tests are intended to run inside the test container. The host does
not need a Python virtualenv or local dependency installation for the unit and
functional suites.

The container build does the following:

- Clones the `cinder` repository into the image at a release tag: `26.4.0` by default, the last 2025.1 release (the series Platform9 PCD is built on). A tag never moves, unlike a branch (upstream renamed `stable/2025.1` to `unmaintained/2025.1`); bump it on purpose when PCD's base moves.
- Installs Cinder test dependencies inside the image, pinned with the matching OpenStack upper-constraints.
- Copies the driver code from this repository into the cloned Cinder tree.
- Copies the VMstore unit and functional tests into the cloned Cinder tree.

### Run tests

Build the test image:

```bash
docker compose -f test/docker-compose.yml build tests
```

To test against another Cinder release or branch, set `CINDER_REF` and its series `CINDER_SERIES` (which picks the upper-constraints file) when building:

```bash
CINDER_REF=master CINDER_SERIES=master docker compose -f test/docker-compose.yml build tests
CINDER_REF=27.2.0 CINDER_SERIES=2025.2 docker compose -f test/docker-compose.yml build tests
```

Run Level 1 unit tests:

```bash
docker compose -f test/docker-compose.yml run --rm tests unit
```

Run Level 2 functional tests:

```bash
docker compose -f test/docker-compose.yml run --rm tests functional
```

Run both suites in sequence:

```bash
docker compose -f test/docker-compose.yml run --rm tests all
```

### What Level 2 covers

The Level 2 suite runs against Cinder's official in-process functional harness.
It starts the Cinder API, scheduler, and volume service in-process, uses SQLite,
loads the real VMstore driver, and replaces only the external seams:

- VMstore REST API calls are mocked in-process.
- NFS mount handling is redirected to a temporary local directory.
- File lifecycle operations still run for real inside that temporary directory.

The current functional coverage includes:

- Create and delete volume
- Create and delete snapshot
- Create volume from snapshot
- Create cloned volume
- Multiple independent volume lifecycles

### Test Runtime notes

**Note 01**

Level 2 is slower than the unit suite because each test starts the in-process
Cinder stack. In the current implementation, the full functional suite takes
about 5 minutes and 23 seconds in the container. This is the main residual risk
for pre-merge feedback time.

**Note 02**

  For this test setup, **warnings are expected**.

```text
warnings.warn(
  /usr/local/lib/python3.10/site-packages/eventlet/__init__.py:83: DeprecationWarning: Using fork() is a bad idea, and there is no guarantee eventlet will work. See https://eventlet.readthedocs.io/en/latest/fork.html for more details.
    warnings.warn(
  /usr/local/lib/python3.10/site-packages/eventlet/__init__.py:83: DeprecationWarning: Using fork() is a bad idea, and there is no guarantee eventlet will work. See https://eventlet.readthedocs.io/en/latest/fork.html for more details. 
```

  They are coming from upstream Cinder’s current functional test infrastructure, not from the VMstore driver:

  - cinder/cinder/service.py:543 is Cinder starting its in-process API/service stack with Eventlet-backed server code.
  - eventlet ... Using fork() is a bad idea appears because the functional harness starts services in a way that triggers Eventlet’s deprecation warnings.

  What they mean:

  - OpenStack Cinder still uses Eventlet in parts of its test/runtime stack.
  - Eventlet is deprecated upstream, so newer dependencies now emit warnings loudly.
  - The tests can still pass correctly; these are warning-level signals about future migration work in Cinder, not evidence that our Level 2 tests are broken.

  What matters for this repo:

  - They do not indicate a VMstore driver defect.
  - They do not invalidate the containerized unit/functional results.
  - They are effectively noise from the upstream cinder/tests/functional harness we rely on.


