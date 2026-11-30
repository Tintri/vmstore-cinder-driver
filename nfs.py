# Copyright 2026 DDN, Inc. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""VMstore NFS Volume Driver for Cinder."""

import functools
import hashlib
import os
import re
import shutil
import time
from typing import List

from castellan import key_manager
from os_brick.remotefs import remotefs
from oslo_concurrency import processutils
from oslo_config import cfg
from oslo_log import log as logging
from oslo_utils import timeutils
from oslo_utils import units

from cinder.compute import nova
from cinder import context
from cinder import coordination
from cinder import exception
from cinder.i18n import _
from cinder.image import image_utils
from cinder import interface
from cinder import objects
from cinder.objects import fields
from cinder import utils as cinder_utils
from cinder.volume.drivers import nfs
from cinder.volume.drivers.vmstore import api
from cinder.volume.drivers.vmstore import options
from cinder.volume.drivers.vmstore import utils
from cinder.volume import volume_types
from cinder.volume import volume_utils

LOG = logging.getLogger(__name__)
CONF = cfg.CONF

# nova.compute.power_state.SHUTDOWN
_NOVA_POWER_STATE_SHUTDOWN = 4


@interface.volumedriver
class VmstoreNfsDriver(nfs.NfsDriver):
    """Executes volume driver commands on VMstore Appliance.

    Version history:

    .. code-block:: none

        3.0-beta - Initial driver version.
        3.0.2 - Added vmstore_refresh_openstack_region parameter for
              hypervisor refresh API.
              - Added vmstore_refresh_retry_count specific for hypervisor
              refresh API.
        3.0.3 - refresh_hypervisor: poll for virtual disk after the API call
              to cinder/refresh and retry if not available.
        3.0.4 - Added logging, removed refresh_hypervisor from delete_volume
        3.0.5 - Moved all provisioning properties to pool in
              _update_volume_stats for thin provisioning.
        3.0.6 - Cache volume stats. Added filtering for all list snapshots
              operations.
        3.0.7 - Fix coordination lock held during VirtualDisk discovery.
              Extracted _wait_for_virtual_disk() helper; VD polling now
              occurs outside the lock in create_snapshot and
              create_cloned_volume. Fix infinite busy-wait loop in
              create_volume_from_snapshot (replaced with single-shot
              check). Fix undefined self.project in api.py lock key
              (now uses appliance UUID only). Add vmstore_get_vd_timeout
              config option.
        3.0.7a - Add exponential backoff with jitter to snapshot polling and
              virtual disk retrieval to reduce load on appliance and avoid
                thundering herd issues. Add more detailed logging around these
                operations to aid in troubleshooting. Add configuration options
                for tuning backoff parameters and timeouts. Ensure that locks are
                not held during backoff sleep periods to allow better concurrency.
        3.0.7b - Fix lock_key parameter in create_snapshot.
        3.0.7c - Fix create_volume_from_snapshot to use unique clone name.
        3.0.7d - Fix BUG: wrong volume name (should use unique clone name),
                 Fix BUG: Handle None from Virtual Disk Api Call ( _get_virtual_disk_with_retry ),
                   logs error and raises exception VmstoreException NotFound instead of AttributeError,
                 Add Option for max delay in snapshot polling to avoid excessively long waits in case of issues,
                 Refactor: add TINTRI_PATH_PREFIX constant
        3.0.8 - Release version for April 2026
        3.0.9  - [VMS-4184]: Pass volume.id while querying virtual disk information. Also, populate
                    volumeId parameter in payload to /host/refresh API in refresh_hypervisor function.
        3.0.10 - [VMS-4243]: Call extend_volume when creating a volume from a
                    snapshot or clone and specifying a larger size for the new volume.
                 [VMS-4180]: Added _get_capacity_info and _get_provisioned_capacity overrides to avoid
                    the expensive du traversal. Uses os.stat() per volume file instead.
                 [VMS-4127] Update README and added extra documentation to repository.
                 Fix BUG: _get_provisioned_capacity was passing nas_path instead of host:path
                    to _get_mount_point_for_share, causing incorrect mount resolution.
                 Refactor: _get_virtual_disk_with_retry uses configuration vmstore_snapshot_poll_initial_delay
                    and vmstore_get_vd_timeout for consistency
                 Refactor: Removed custom implementations of copy_image_to_volume, copy_volume_to_image,  _mount_share,
                    _ensure_share_mounted, _local_volume_dir, _do_create_volume, extend_volume methods,
                    reducing code duplication and potential maintenance overhead.
                 Refactor: _update_volume_stats to call super() to stay in the Cinder parent stats chain.
                 [VMTS-120] Support for create volume from snapshot with snapshot on different backend, even
                 with snapshot_same_host=false
                 [VMS-1277] Perf: collapse the three per-refresh walks of the share root into a single
                    os.scandir() pass. _get_capacity_info, _get_provisioned_capacity and the
                    total_volumes count previously each walked the directory and the first two
                    each issued one stat() per volume file. _scan_share() now does one pass and
                    memoises it for the rest of the refresh, halving the stat round trips when
                    nfs_sparsed_volumes is enabled. _get_capacity_info never reads the memo, so
                    capacity checks on the volume-create path still see current allocation.
        3.0.12 - [VMTS-243]: Extend attached (in-use) volumes; reports
                    online_extend_support. raw: the driver grows the file,
                    then Nova resizes the guest disk. qcow2: the driver never
                    modifies the file while a VM may hold it (the share is
                    mounted nolock, so qemu's lock is invisible here);
                    Nova/qemu resizes it, or the driver does once Nova
                    confirms every attached instance is shut off.
                    initialize_connection grows a file smaller than the
                    volume size before a new attach. See docs/adr/0004.
                 - [VMTS-252]: Detached extend no longer trusts the recorded
                    format, which is qcow2 for volumes created from an
                    image on a backend with vmstore_qcow2_volumes on;
                    copy_image_to_volume now records raw.
                 - [VMTS-225]: A failed volume-from-snapshot or clone no
                    longer leaves its temporary clone directory on the
                    array, where it counted as a clone reference and blocked
                    deleting the snapshot (ERR-API-3107). DB reads such as
                    snapshot['volume_name'] happen before the clone request,
                    and any failure from the request to the rename removes
                    the directory. Clone requests are not retried on
                    ERR-API-3206: the array has already retried them.
                 - [VME-4]: As in 3.0.11, clones and volumes from snapshot
                    inherit their source's recorded format when it is raw.
                    The source's record is read with an admin context, so
                    this also applies to requests from non-admin users.
                 - [VME-34]: Snapshot delete reports success only when the
                    VMstore snapshot is gone. VMstore can answer NotFound
                    for a snapshot that still exists, so a NotFound is
                    checked against a fresh listing; every other failure is
                    raised with the Cinder snapshot name, the VMstore
                    snapshot UUID and VMstore's reason. Every DELETE 404 is
                    typed NotFound and is no longer retried.
                    create_snapshot records the VMstore snapshot UUID in
                    provider_id; delete uses it and falls back to the name
                    for snapshots created by older drivers. Every delete
                    VMstore refuses with ERR-API-3107 is refused with
                    SnapshotIsBusy and the snapshot stays available, instead
                    of being reported deleted while the VMstore snapshot
                    stayed on the array; 3107 is no longer retried. That
                    covers volumes created from the snapshot and filesystem
                    error 27035 (a live file still shares the snapshot),
                    which VMstore also answers with 3107. The SnapshotIsBusy
                    message quotes VMstore's reason (for example "its live
                    VM is still present" or "Filesystem is not running")
                    and says to delete the volumes created from the
                    snapshot or to retry later; the related log lines quote
                    the reason too (VME-48). The message also names any
                    leftover <snapshot>-vol-* clone directory on the share,
                    which the driver never removes (VME-49).
                 - [VME-34]: A failed virtual disk lookup refreshes the
                    hypervisor for that volume at most once per
                    vmstore_refresh_cooldown seconds (default 600; 0 keeps
                    the old refresh before every retry). Lookups still
                    retry. The final warning names the volume and the
                    VMstore alert to check (LOG-VCACHE-0067, VMTS-279).
                 - [VME-33]: vmstore_qcow2_volumes is deprecated for
                    removal; a backend with it set to True logs a warning
                    at startup. New volumes should be raw. Existing qcow2
                    volumes keep working with the option off (docs/adr/0005).
                 - [VME-29]: migrate_volume. A move to a host serving the
                    same VMstore share copies nothing: the file stays and
                    Cinder only changes the volume's host, so a qcow2
                    volume keeps its format and record. Elsewhere a qcow2
                    file is refused instead of being cut by Cinder's
                    generic byte copy, and a raw file is left to that copy.
                    A VMstore destination must also report creating raw
                    volumes (new pool capability vmstore_qcow2_volumes);
                    other backends, such as Ceph or LVM, are not asked for
                    it (VME-49). The generic copy is guarded by
                    before_volume_copy: a source handled as qcow2, or a copy
                    that changes encryption, is refused (VME-49 below).
                 - [VME-38]: delete_group_snapshot. A group snapshot whose
                    snapshots still have volumes created from them is
                    refused before any snapshot is touched: Cinder keeps it
                    (status error) and its snapshots (available). Cinder's
                    generic group delete dropped those snapshot records
                    while VMstore kept the snapshots. Other group calls
                    still use Cinder's generic group code.
                 - [VME-29]: revert_to_snapshot. A raw volume file is
                    reverted by Cinder's generic copy (byte-exact). A file
                    with a qcow2 header is refused before it is touched:
                    that copy writes exactly the volume size and cut qcow2
                    files short, losing the end of the disk. Replaces the
                    NFS revert of Cinder builds that give NfsDriver
                    RevertToSnapshotMixin, which needs a snapshot info file
                    VMstore volumes never have and left every revert in
                    error.
                 - [VME-37]: New non-encrypted volumes are always raw files
                    recorded raw: vmstore_qcow2_volumes is ignored (from
                    3.0.12 rc2), with one warning per backend, and the pool
                    capability vmstore_qcow2_volumes is always False. A new
                    encrypted volume starts as Cinder's small qcow2
                    placeholder with LUKS inside, recorded raw; it is
                    handled as raw, and the driver grows the file to the
                    volume size before the first attach (VME-48 below).
                    Existing qcow2 volumes keep their per-volume handling
                    (extend, attach, migrate and revert refusal). Clones and
                    volumes from snapshots are still array copies of their
                    source file. See docs/adr/0005, step 3.
                 - [VME-48]: Volume from snapshot on the same backend
                    clones the VMstore snapshot recorded in provider_id at
                    create, as delete does, instead of polling the snapshot
                    list by name; snapshots created by drivers before
                    3.0.12 are still found by name. If that VMstore
                    snapshot is gone, the error names it and the Cinder
                    snapshot; the driver does not look for another snapshot
                    by name.
                 - [VME-48]: Remote clone over a replication path
                    (cross_backend_clone_use_repl_path) fails the create
                    when the VMstore task ends FAILED or CANCELLED, reports
                    an error, cannot be read or does not end in time.
                    Before, any ended task counted as a success, and the
                    file the array left was moved into the volume.
                 - [VME-48]: Volume from snapshot: the source volume's
                    provider_location is split at the first ':/', so an
                    IPv6 nas_host stays whole. A missing or empty
                    enabled_backends, or a listed section without options,
                    no longer fails the create. A source host that matches
                    no section is logged at WARNING and handled as this
                    backend, as before.
                 - [VME-48]: Encrypted volumes are handled as raw whatever
                    their file probes as or their format record says.
                    Cinder creates one as a small qcow2 placeholder with
                    LUKS inside, recorded raw, and Nova reformats that file
                    as raw LUKS on the first attach. The driver reports the
                    volume to Nova as raw and grows the file to the volume
                    size before the first attach, so the guest gets the
                    full volume less the LUKS header. Extend, attached or
                    not, grows the file with truncate. Revert to snapshot
                    uses Cinder's generic copy, and so does migration to
                    another share (guarded: see VME-29 and VME-49).
                    3.0.9 and 3.0.11 reported the probed qcow2, which failed
                    the first attach; the next attach gave the guest a disk
                    of a few hundred KiB. With vmstore_qcow2_volumes on,
                    drivers before 3.0.12 recorded qcow2 for every
                    encrypted volume created after a qcow2 volume in the
                    same cinder-volume process. Such a volume failed its
                    first attach ("not in qcow2 format"), was extended with
                    qemu-img resize, which needs the LUKS secret, was
                    refused for migration to another share, and was refused
                    for revert, which left it in error.
                 - [VME-48]: vmstore_refresh_retry_count (default 1) works:
                    the hypervisor refresh is sent again after no
                    connection (refused, connect timeout), a dropped
                    connection, a 5xx answer (VMstore answers a full
                    refresh queue with HTTP 500 ERR-API-9926) or HTTP 429.
                    Other 4xx answers, TLS errors and read timeouts are not
                    retried. It never retried before.
                 - [VME-49]: VMstore REST client: transport errors
                    (connection refused, timeouts, dropped connections) are
                    raised as VmstoreException with the codes
                    CONNECTION_ERROR, CONNECTION_ABORTED, TIMEOUT and
                    TRANSPORT_ERROR, never RESOURCE_NOT_FOUND. A volume
                    delete whose snapshot sweep cannot reach VMstore logs it
                    and deletes the file, as 3.0.9 did, instead of leaving
                    the volume in error_deleting. A request is sent again
                    only when it never reached VMstore (any method), or for
                    GET and DELETE after a 5xx answer or a dropped
                    connection. No 4xx answer is sent again (a 401 logs in
                    again and resends once), nor a read timeout, and
                    snapshot and clone POSTs (cinder/snapshot, cinder/clone,
                    vm) are never sent again once they may have reached
                    VMstore. vmstore_rest_retry_count and
                    vmstore_refresh_retry_count have a minimum of 0.
                 - [VME-49]: copy_image_to_encrypted_volume. An encrypted
                    volume created from an image is written by qemu-img as
                    a raw LUKS file of the volume size, encrypted with the
                    volume's key, and recorded raw; Nova opens it as it is.
                    Cinder's generic copy attached the file through
                    os-brick's dm-crypt encryptor, which replaced it with a
                    symlink, and the image was lost. qemu-img without the
                    luks format is refused before the download. A volume
                    from the image of an encrypted volume is copied as is
                    and grown as raw (it failed in qemu-img resize). An
                    encrypted volume never attached (still Cinder's qcow2
                    placeholder) is refused for upload with the reason.
                 - [VME-49]: Data-safety guards. delete_volume refuses with
                    VolumeIsBusy while Cinder still has snapshots of the
                    volume: a cascade delete that met a snapshot VMstore
                    refused as busy deleted the volume and orphaned the
                    snapshot. before_volume_copy refuses Cinder's generic
                    migration copy of a file handled as qcow2, and of a copy
                    that changes encryption (os-brick's LUKS encryptor
                    replaces an NFS file with a symbolic link); the same
                    encryption on both sides is a byte copy and is allowed.
                    It also covers --force-host-copy and retypes that
                    migrate, which skip migrate_volume. A backup of a volume
                    file handled as qcow2 is refused in
                    initialize_connection while the volume is backing-up.
                    The migrate_volume and snapshot delete changes are in
                    the VME-29 and VME-34 entries.
                 - [VME-49]: Docs: the README, the rst, the option help and
                    the ADRs describe encrypted volumes, the retry rules of
                    vmstore_rest_retry_count and vmstore_refresh_retry_count
                    and the migration checks. Keep Cinder's
                    snapshot_same_host true (its default): cross-backend
                    clone is not supported for production in 3.0.12.

    """

    VERSION = '3.0.12'
    CI_WIKI_NAME = 'Vmstore_CI'

    vendor_name = 'DDN'
    product_name = 'VMstore'
    storage_protocol = 'NFS'
    driver_prefix = 'vmstore'
    driver_volume_type = 'nfs'
    TINTRI_PATH_PREFIX = '/tintri/'

    # Bound on remembered lookup refreshes; expired ones are dropped at it.
    _LOOKUP_REFRESHES_MAX = 1024

    def __init__(self, execute=processutils.execute, *args, **kwargs):

        self._remotefsclient = None
        # Volume id -> time of the last hypervisor refresh after a failed
        # virtual disk lookup; see _refresh_after_failed_lookup.
        self._lookup_refreshes = {}
        # Whether this backend has logged that vmstore_qcow2_volumes is
        # ignored; see _warn_if_qcow2_volumes.
        self._qcow2_option_warned = False
        super().__init__(*args, **kwargs)
        if not self.configuration:
            code = 'ENODATA'
            message = (_('%(product_name)s %(storage_protocol)s '
                         'backend configuration not found')
                       % {'product_name': self.product_name,
                          'storage_protocol': self.storage_protocol})
            raise api.VmstoreException(code=code, message=message)

        self.configuration.append_config_values(options.VMSTORE_NFS_OPTS)
        root_helper = cinder_utils.get_root_helper()
        mount_point_base = self.configuration.vmstore_mount_point_base
        self.mount_point_base = os.path.realpath(mount_point_base)
        self.mount_options = (
            self.configuration.safe_get('nfs_mount_options') or '')
        self._mounted_shares = []

        required_mount_opts = [
            'lookupcache=pos', 'nolock', 'noacl', 'proto=tcp']
        for option in required_mount_opts:
            if option not in self.mount_options.split(','):
                if not self.mount_options:
                    self.mount_options = option
                else:
                    self.mount_options += ',%s' % option

        self._remotefsclient = remotefs.RemoteFsClient(
            self.driver_volume_type,
            root_helper, execute=execute,
            nfs_mount_point_base=self.mount_point_base,
            nfs_mount_options=self.mount_options)
        self.nas_driver = self.__class__.__name__
        self.ctxt = None
        self.backend_name = self._get_backend_name()
        self.nas_host = self.configuration.nas_host
        self.nas_path = self.configuration.nas_share_path
        self.nas_stat = None
        self.nas_share = None
        self.nas_mntpoint = None
        self.vmstore = None
        # Stats caching
        self._stats_cache = None
        self._stats_cache_timestamp = 0
        # Share scan memo: (mount_point, volume_count, provisioned_bytes),
        # valid only for the duration of one _update_volume_stats call.
        self._share_scan = None

    @staticmethod
    def get_driver_options():
        LOG.info('VmstoreNfsDriver get_driver_options')
        return options.VMSTORE_NFS_OPTS

    def initialize_connection(self, volume, connector):
        """Allow connection to connector and return connection info.

        NO LOCK NEEDED in the normal case - this is a read-only operation on
        the file system and concurrent connections can be initialized safely.
        The exception is a file smaller than the volume size (an online
        extend that Nova did not apply, or an encrypted volume before its
        first attach); _reconcile_size_before_attach grows it under the
        volume lock before the new consumer opens it.

        A volume file handled as qcow2 is refused while the volume is
        backing-up (VME-49): see _refuse_backup_of_non_raw.

        :param volume: volume reference
        :param connector: connector reference
        :returns: dictionary of connection information
        :raises InvalidVolume: the file is neither raw nor qcow2, or a
                               backup would copy a non-raw file
        """
        LOG.info('Initialize volume connection for volume %(vol)s with '
                 'connector %(conn)s', {'vol': volume.name, 'conn': connector})
        LOG.debug('Initialize volume connection for %(volume)s',
                  {'volume': volume.name})
        volume_name = volume.name
        volume_dir = self._local_volume_dir(volume)
        path_to_vol = os.path.join(volume_dir, volume_name)
        info = self._qemu_img_info(path_to_vol, volume_name)
        # The format Nova opens the file with: a guest-written qcow2 header
        # must not turn a raw volume into a qcow2 one (VMTS-252).
        file_format = self._volume_file_format(volume, info.file_format)

        if file_format not in ['raw', 'qcow2']:
            msg = _('nfs volume must be a valid raw or qcow2 image.')
            raise exception.InvalidVolume(reason=msg)
        self._refuse_backup_of_non_raw(volume, file_format)

        if (self._volume_file_size(path_to_vol, file_format, info)
                < volume.size * units.Gi):
            self._reconcile_size_before_attach(
                volume, path_to_vol, file_format,
                self._get_volume_lock_key(volume.id))

        data = {
            'export': self._get_share_path(),
            'name': volume_name,
            'format': file_format
        }
        encryption_key_id = volume.encryption_key_id
        data['encrypted'] = encryption_key_id is not None

        if self.mount_options:
            data['options'] = '-o %s' % self.mount_options
        info = {
            'driver_volume_type': self.driver_volume_type,
            'mount_point_base': self.mount_point_base,
            'data': data
        }
        LOG.debug('conn_info: %s', info)
        return info

    @staticmethod
    def _refuse_backup_of_non_raw(volume, file_format: str) -> None:
        """Refuse to attach a non-raw volume file for a backup (VME-49).

        Cinder's backup service attaches the volume, or for an in-use
        volume or a snapshot a temporary volume cloned from it, with
        initialize_connection while its status is backing-up, and backs up
        the bytes of the file. A qcow2 file is backed up as its qcow2
        container, and a restore writes that container into a volume
        recorded raw, which the guest cannot use.

        This is the first driver call of a backup whose error reaches the
        backup service. get_backup_device is a cast: an error there would
        leave the backup creating and the volume backing-up. An error here
        makes Cinder set the backup to error with this reason, put the
        volume back in its previous status and delete any temporary volume.

        Nova never attaches a volume while it is backing-up, and the format
        is the attach rule's (_volume_file_format): encrypted volumes and
        raw volumes whose guest wrote a qcow2 header are raw.

        :param volume: the volume being attached
        :param file_format: the format the file is handled as
        :raises InvalidVolume: a backup of a non-raw file
        """
        if (volume.get('status') != fields.VolumeStatus.BACKING_UP
                or file_format == 'raw'):
            return
        msg = (_('Cannot back up volume %(vol)s: its file is %(fmt)s. A '
                 'backup copies the file as it is, and a restore would '
                 'record the copy as raw, so the restored volume could not '
                 'be used. Only raw volume files can be backed up; convert '
                 'the volume to raw first, for example by uploading it to '
                 'an image and creating a new volume from that image.') %
               {'vol': volume.id, 'fmt': file_format})
        LOG.error(msg)
        raise exception.InvalidVolume(reason=msg)

    def _get_volume_lock_key(self, volume_id):
        """Generate volume-specific lock key.

        :param volume_id: Volume UUID or ID
        :returns: Lock key string for coordination
        """
        if self.configuration.vmstore_use_volume_locks:
            return f"{self.vmstore.lock}:volume:{volume_id}"
        # Fall back to backend-wide lock for compatibility
        return self.vmstore.lock

    def _get_snapshot_lock_key(self, snapshot_id):
        """Generate snapshot-specific lock key.

        :param snapshot_id: Snapshot UUID or ID
        :returns: Lock key string for coordination
        """
        if self.configuration.vmstore_use_volume_locks:
            return f"{self.vmstore.lock}:snapshot:{snapshot_id}"
        # Fall back to backend-wide lock for compatibility
        return self.vmstore.lock

    def _wait_for_snapshot(self, snapshot_name, vm_uuid=None, timeout=None, vmstore_proxy=None):
        """Poll for snapshot with exponential backoff.

        :param snapshot_name: Name/description of snapshot to find
        :param vm_uuid: Optional VM UUID for filtering
        :param timeout: Maximum time to wait in seconds (uses config default)
        :param vmstore_proxy: Optional VmstoreProxy to use (defaults to self.vmstore)
        :returns: snapshot UUID or None
        """
        if timeout is None:
            timeout = self.configuration.vmstore_snapshot_poll_timeout

        if vmstore_proxy is None:
            vmstore_proxy = self.vmstore

        max_delay = self.configuration.vmstore_snapshot_max_delay  # Cap backoff at configured max delay
        delay = self.configuration.vmstore_snapshot_poll_initial_delay
        elapsed = 0
        start_time = time.time()

        while elapsed < timeout:
            # Single API call with filtering
            filters = {'contain': snapshot_name}
            if vm_uuid:
                filters['vmUuid'] = vm_uuid

            snapshots = vmstore_proxy.snapshots.list(filters)

            for snap in snapshots:
                if snap.get('description') == snapshot_name:
                    LOG.debug(
                        'Found snapshot %(name)s after %(elapsed).2f sec.',
                        {'name': snapshot_name, 'elapsed': elapsed})
                    return snap['uuid']['uuid']

            # Exponential backoff with cap
            sleep_time = min(delay, max_delay)
            LOG.debug(
                'Snapshot %(name)s not found, waiting %(sleep).2f seconds '
                '(elapsed: %(elapsed).2f/%(timeout)s)',
                {'name': snapshot_name, 'sleep': sleep_time,
                 'elapsed': elapsed, 'timeout': timeout})
            time.sleep(sleep_time)
            elapsed = time.time() - start_time
            delay *= 2  # Exponential backoff

        LOG.warning('Snapshot %(name)s not found after %(timeout)s seconds', {'name': snapshot_name, 'timeout': timeout})
        return None

    @staticmethod
    def _parse_provider_location(provider_location):
        """Split a provider_location into its nas_host and export path.

        create_volume writes provider_location as '<nas_host>:<share path>'
        with the configured strings, and the share path starts with '/'.
        So the host ends at the first ':/'. That keeps the colons of an
        IPv6 nas_host, bracketed ('[2001:db8::10]:/share') or not, in the host
        part. The host is returned exactly as written, brackets included,
        to be compared with the nas_host strings in the configuration.

        :param provider_location: string in the form 'host:/path'
        :returns: tuple (nas_host, nas_path), or (None, None) if it cannot
                  be split: no ':/', an empty host, or a host with an
                  unbalanced '[' or ']'
        """
        if not provider_location:
            return None, None

        host, sep, path = provider_location.partition(':/')
        if (not sep or not host
                or host.startswith('[') != host.endswith(']')):
            return None, None

        return host, '/' + path

    def _get_source_backend_info(self, snapshot):
        """Get backend configuration and share info for snapshot's source volume.

        :param snapshot: Snapshot reference
        :returns: Tuple of (backend_config, source_share) or (None, None) if source is current backend
        """
        source_volume = snapshot.volume
        if not source_volume or not source_volume.provider_location:
            LOG.warning('Snapshot %(snap)s source volume has no provider_location',
                        {'snap': snapshot['name']})
            return None, None

        source_nas_host, source_nas_path = self._parse_provider_location(
            source_volume.provider_location)

        if not source_nas_host:
            LOG.warning('Snapshot %(snap)s source volume has a '
                        'provider_location %(loc)s that is not '
                        '<nas_host>:/<path>; treating the snapshot as one '
                        'on this backend.',
                        {'snap': snapshot['name'],
                         'loc': source_volume.provider_location})
            return None, None

        # If source is on current backend, no cross-backend handling needed
        if source_nas_host == self.nas_host:
            LOG.debug('Snapshot %(snap)s is on current backend %(host)s',
                      {'snap': snapshot['name'], 'host': self.nas_host})
            return None, None

        # Find the backend config for the source
        backend_config = utils.find_backend_config_by_nas_host(source_nas_host)

        if not backend_config:
            LOG.warning('Snapshot %(snap)s source volume is on nas_host '
                        '%(host)s, which is not this backend (%(own)s) and '
                        'not the nas_host of any section in '
                        'enabled_backends; treating the snapshot as one on '
                        'this backend.',
                        {'snap': snapshot['name'], 'host': source_nas_host,
                         'own': self.nas_host})
            return None, None

        source_share = '%(host)s:%(path)s' % {
            'host': source_nas_host,
            'path': source_nas_path
        }

        LOG.info('Snapshot %(snap)s resides on different backend: %(host)s',
                 {'snap': snapshot['name'], 'host': source_nas_host})

        return backend_config, source_share

    def do_setup(self, ctxt) -> None:
        LOG.info('VmstoreNfsDriver do_setup for context: %s', ctxt)
        self.ctxt = ctxt
        self._validate_required_options()
        self._warn_if_qcow2_volumes()
        max_retries = self.configuration.vmstore_rest_retry_count
        retries = 0
        while not self._do_setup():
            retries += 1
            if retries > max_retries:
                raise exception.VolumeBackendAPIException(
                    data=_('Failed to initialize VMstore backend after '
                           '%d retries') % max_retries)
            if self.vmstore:
                self.vmstore.delay(retries)
            else:
                time.sleep(retries)
        # Mount the NFS share so _mounted_shares is populated before
        # _report_driver_status calls get_volume_stats. Without this,
        # the first stats report has zero capacity and the scheduler
        # rejects the backend until a volume create triggers mounting.
        self._ensure_shares_mounted()

    def _warn_if_qcow2_volumes(self) -> None:
        """Warn once per backend that vmstore_qcow2_volumes is ignored.

        Deprecated in 3.0.12 (VME-33) and ignored from 3.0.12 rc2 (VME-37):
        _do_create_volume makes every new volume a raw file. Called at setup
        and on every create, so a backend logs it once even if its setup
        did not run. oslo.config logs its own deprecation notice whenever
        the option is present, even when it is False. See docs/adr/0005.
        """
        if (self._qcow2_option_warned
                or self.configuration.vmstore_qcow2_volumes is not True):
            return
        self._qcow2_option_warned = True
        LOG.warning('vmstore_qcow2_volumes = True is deprecated and ignored: '
                    'backend %(backend)s creates new volumes as raw files. '
                    'Remove the option from the backend section on every '
                    'cinder-volume host serving it; existing qcow2 volumes '
                    'keep their format.',
                    {'backend': self.configuration.safe_get(
                        'volume_backend_name')})

    def _validate_required_options(self) -> None:
        """Validate that required configuration options are set."""
        LOG.info('VmstoreNfsDriver _validate_required_options')
        required_opts = ['vmstore_password', 'vmstore_rest_address']
        missing = []
        for opt in required_opts:
            if not getattr(self.configuration, opt, None):
                missing.append(opt)
        if missing:
            raise exception.InvalidConfigurationValue(
                option=', '.join(missing),
                value='<not set>',
                reason=_('Required VMstore configuration options are missing')
            )

    def _do_setup(self) -> bool:
        LOG.info('VmstoreNfsDriver _do_setup')
        try:
            self.vmstore = api.VmstoreProxy(
                self.driver_volume_type,
                self.backend_name,
                self.configuration,
                client_version='Tintri-Cinder-Driver-%s' % self.VERSION,
            )
        except api.VmstoreException as error:
            LOG.error('Failed to initialize RESTful API for backend '
                      '%(backend_name)s on host %(host)s: %(error)s',
                      {'backend_name': self.backend_name,
                       'host': self.host,
                       'error': error})
            return False
        return True

    def check_for_setup_error(self) -> None:
        LOG.info('Checking for setup error')
        max_retries = self.configuration.vmstore_rest_retry_count
        retries = 0
        while not self._check_for_setup_error():
            retries += 1
            if retries > max_retries:
                raise exception.VolumeBackendAPIException(
                    data=_('VMstore appliance not accessible after '
                           '%d retries') % max_retries)
            self.vmstore.delay(retries)

    def _check_for_setup_error(self):
        LOG.info('VmstoreNfsDriver _check_for_setup_error')
        appliance = self.vmstore.appliance.get(None)
        if appliance:
            return True
        return False

    def _get_backend_name(self) -> str:
        LOG.info('VmstoreNfsDriver _get_backend_name')
        backend_name = self.configuration.safe_get('volume_backend_name')
        if not backend_name:
            LOG.error('Failed to get configured volume backend name')
            backend_name = '%(product)s_%(protocol)s' % {
                'product': self.product_name,
                'protocol': self.storage_protocol
            }
        return backend_name

    def _ensure_shares_mounted(self) -> None:
        """Look for remote shares in the flags and mount them locally."""
        LOG.info('VmstoreNfsDriver _ensure_shares_mounted')
        mounted_shares: List[str] = []
        self._load_shares()

        for share in self.shares:
            try:
                self._ensure_share_mounted(share)
                mounted_shares.append(share)
            except Exception as exc:
                LOG.error('Exception during mounting %s', exc)

        self._mounted_shares = mounted_shares

        LOG.debug('Available shares %s', self._mounted_shares)

    def _load_shares(self) -> None:
        LOG.info('VmstoreNfsDriver _load_shares')
        self.shares = {}

        if all((self.configuration.nas_host,
                self.configuration.nas_share_path)):
            LOG.debug('Using nas_host and nas_share_path configuration.')

            share_address = self._get_share_path()

            if not re.match(self.SHARE_FORMAT_REGEX, share_address):
                msg = _('Share %(share)s ignored due to invalid format. '
                        'Must be of form address:/export. Please check '
                        'the nas_host and nas_share_path settings.'
                        ) % {'share': share_address}
                raise exception.InvalidConfigurationValue(msg)

            self.shares[share_address] = getattr(
                self.configuration, 'nas_mount_options', None)

        else:
            msg = 'nas_host or nas_share_path not configured.'
            LOG.error(msg)
            raise exception.InvalidConfigurationValue(msg)

        LOG.debug('shares loaded: %s', self.shares)

    def _mount_share(self, share) -> str:
        """Ensure that share is mounted on the host.

        :param share: nfs share
        :returns: mount point
        """
        LOG.info('VmstoreNfsDriver _mount_share for share: %s', share)
        return super()._mount_share(share)

    def refresh_hypervisor(self, volume):
        """Refresh VMstore hypervisor for the given volume.

        :param volume: volume reference
        """

        LOG.info('Refreshing hypervisor for volume %(vol)s', {'vol': volume.id})

        try:
            vmstore_subdir = self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)
            volume_path = os.path.join(vmstore_subdir, volume['name'])

            hostname = self.configuration.safe_get(
                'vmstore_openstack_hostname')
            if not hostname:
                hostname = utils.get_keystone_hostname()
            if not hostname:
                LOG.warning("No OpenStack hostname configured and "
                            "auto-discovery failed. Skipping refresh.")
                return

            payload = {
                'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                           'beans.cinder.OpenStackHostRefreshSpec'),
                'hostname': hostname,
                'volumeFilePath': volume_path,
                'region': self.configuration.vmstore_refresh_openstack_region,
                'volumeId': volume['id'],
            }

            # Call refresh API
            self.vmstore.cinder_refresh.create(payload)
            LOG.debug('Async hypervisor refresh initiated for %s', volume.id)
            return

        except Exception as e:
            # In async mode, just log and continue
            LOG.warning("Async hypervisor refresh failed for %(vol)s: %(err)s",
                        {'vol': volume.id, 'err': e})

    def _get_virtual_disk_with_retry(self, volume):
        """Get virtual disk with exponential backoff retry
        and refresh hypervisor if not found.

        This is an improvement on previous version 3.0.7 _wait_for_virtual_disk to reduce load on appliance
        and avoid thundering herd issues.

        :param volume: volume reference
        :returns: Virtual disk info or None
        """
        max_retries = self.configuration.vmstore_virtual_disk_retries
        delay = self.configuration.vmstore_snapshot_poll_initial_delay
        max_delay = self.configuration.vmstore_get_vd_timeout
        for attempt in range(max_retries):
            vd = self.vmstore.virtual_disk.get(volume.id)
            if vd:
                LOG.debug('Found virtual disk for %(id)s on attempt %(attempt)s',
                          {'id': volume.id, 'attempt': attempt + 1})
                self._lookup_refreshes.pop(volume.id, None)
                return vd

            if attempt < max_retries - 1:
                LOG.debug(
                    'Virtual disk for %(id)s not found, retry %(attempt)s/%(max)s '
                    'after %(delay).2f seconds',
                    {'id': volume.id, 'attempt': attempt + 1,
                     'max': max_retries, 'delay': delay})
                LOG.info('VirtualDisk for %s not found, sleeping %d', volume.id, delay)
                self._refresh_after_failed_lookup(volume)
                sleep_time = min(delay, max_delay)
                time.sleep(sleep_time)
                delay *= 2  # Exponential backoff

        LOG.warning(
            'Virtual disk for volume %(id)s (%(name)s) not found after '
            '%(retries)s lookups. If this persists, VMstore may no longer '
            'associate the volume file with its virtual disk (check VMstore '
            'for alert LOG-VCACHE-0067). Hypervisor refreshes for this '
            'volume are limited to one every %(cooldown)s s '
            '(vmstore_refresh_cooldown).',
            {'id': volume.id, 'name': volume['name'], 'retries': max_retries,
             'cooldown': self.configuration.vmstore_refresh_cooldown})
        return None

    def _refresh_after_failed_lookup(self, volume) -> bool:
        """Refresh the hypervisor after a failed virtual disk lookup.

        At most once per vmstore_refresh_cooldown seconds per volume
        (VME-34). A volume whose association is broken on VMstore
        (VMTS-279) was refreshed before every retry of every attempt, up to
        440 refreshes an hour on one deployment. The window lives in this
        process only and is cleared when the disk is found.

        :param volume: volume reference
        :returns: True if a refresh was sent
        """
        cooldown = self.configuration.vmstore_refresh_cooldown
        now = timeutils.utcnow()
        last = self._lookup_refreshes.get(volume.id)
        if cooldown and last and (now - last).total_seconds() < cooldown:
            LOG.debug('Not refreshing the hypervisor for %(id)s: last '
                      'refresh %(age)d s ago (vmstore_refresh_cooldown '
                      '%(cooldown)s s)',
                      {'id': volume.id, 'cooldown': cooldown,
                       'age': (now - last).total_seconds()})
            return False
        if len(self._lookup_refreshes) >= self._LOOKUP_REFRESHES_MAX:
            self._lookup_refreshes = {
                vol_id: when for vol_id, when in self._lookup_refreshes.items()
                if (now - when).total_seconds() < cooldown}
        self._lookup_refreshes[volume.id] = now
        self.refresh_hypervisor(volume)
        return True

    def _scan_share(self, mount_point: str) -> tuple[int, int]:
        """Walk the share root once and collect both volume metrics.

        A single pass yields everything the stats chain needs: how many
        Cinder volumes exist and the sum of their logical sizes. Scanning is
        the expensive part on a VMstore NFS share (one stat round trip per
        volume file), so the result is memoised in self._share_scan for
        _cached_scan to reuse within the same stats refresh.

        :param mount_point: local mount point of the share
        :returns: (volume_count, provisioned_bytes); (0, 0) if unreadable
        """
        volume_count = 0
        provisioned_bytes = 0
        try:
            with os.scandir(mount_point) as entries:
                for entry in entries:
                    name = entry.name
                    if (not name.startswith('volume-') or
                            name.endswith('.info')):
                        continue
                    volume_count += 1
                    try:
                        provisioned_bytes += entry.stat().st_size
                    except OSError:
                        # Volume unlinked mid-scan; skip its size.
                        continue
        except OSError:
            LOG.warning('Unable to scan share root %s for volume files',
                        mount_point)
            return 0, 0

        self._share_scan = (mount_point, volume_count, provisioned_bytes)
        return volume_count, provisioned_bytes

    def _cached_scan(self, mount_point: str) -> tuple[int, int]:
        """Return the current refresh's scan, scanning only if there is none.

        Only safe for callers that run inside _update_volume_stats, which
        clears the memo before delegating to the parent chain. Callers on the
        volume-create path must use _scan_share directly so that capacity
        checks always see current allocation.
        """
        scan = self._share_scan
        if scan is not None and scan[0] == mount_point:
            return scan[1], scan[2]
        return self._scan_share(mount_point)

    def _get_provisioned_capacity(self) -> float:
        """Sum of logical sizes of volume files, in GiB.

        NfsDriver._update_volume_stats calls this immediately after the
        _get_capacity_info loop, so the shared scan is normally already
        memoised and this adds no filesystem work.
        """
        share_string = self._get_share_path()
        mount_point = self._get_mount_point_for_share(share_string)
        _volume_count, provisioned_bytes = self._cached_scan(mount_point)
        return round(provisioned_bytes / float(units.Gi), 2)

    def _get_capacity_info(self, nfs_share: str) -> tuple[float, float, float]:
        """Calculate available space on the NFS share.

        Overrides base class to calculate provisioned capacity for thin
        provisioning support instead of actual disk usage (du).

        :param nfs_share: example 172.18.194.100:/var/nfs
        :returns: (total_size, total_available, provisioned_capacity)
        """
        mount_point = self._get_mount_point_for_share(nfs_share)

        # Get filesystem capacity using stat
        df, _ = self._execute('stat', '-f', '-c', '%S %b %a', mount_point,
                              run_as_root=self._execute_as_root)
        block_size, blocks_total, blocks_avail = map(float, df.split())
        total_available = block_size * blocks_avail
        total_size = block_size * blocks_total

        # Provisioned capacity: sum of logical sizes of volume files.
        # st_size reports logical/promised size for thin-provisioned files on
        # VMstore NFS. VMstore snapshots are appliance-internal and not visible
        # as NFS files, so volume-* at the share root is a complete inventory.
        #
        # Always scan rather than reuse the memo: the parent class also calls
        # this from _find_share and _is_share_eligible on the volume-create
        # path, where a stale total_allocated would weaken the
        # oversubscription check.
        _volume_count, provisioned_bytes = self._scan_share(mount_point)

        return total_size, total_available, provisioned_bytes

    def get_volume_stats(self, refresh=False) -> dict:
        """Get volume stats.

        Stats are cached based on vmstore_stats_cache_period configuration.
        """
        LOG.info('VmstoreNfsDriver get_volume_stats, refresh: %s', refresh)

        cache_period = self.configuration.vmstore_stats_cache_period
        current_time = time.time()
        cache_age = current_time - self._stats_cache_timestamp

        if (not self._stats_cache or refresh or
                cache_period == 0 or cache_age >= cache_period):
            LOG.debug('Updating volume stats: cache_age=%.2f, '
                      'cache_period=%d',
                      cache_age, cache_period)
            self._update_volume_stats()
            self._stats_cache = self._stats
            self._stats_cache_timestamp = current_time
        else:
            LOG.debug('Using cached volume stats: cache_age=%.2f, '
                      'cache_period=%d',
                      cache_age, cache_period)
            self._stats = self._stats_cache

        return self._stats

    def migrate_volume(self, context, volume, host):
        """Move a volume to another backend host (VME-29).

        Cinder calls this only for a volume without attachments; Nova copies
        an attached one and keeps the guest's format. Without it, Cinder's
        generic migration byte-copies the file into a volume the destination
        creates, which cut qcow2 files at the volume size and left the
        destination's qcow2 record on raw data (lab, 2026-11-19).

        - Same VMstore share: the file stays where it is and nothing is
          copied; Cinder only moves the volume to the other host. This is a
          move between cinder-volume hosts serving one backend.
        - Another share or array: a qcow2 file is refused, because the
          generic copy would cut it. A raw file goes to the generic copy,
          which before_volume_copy guards. A VMstore destination must also
          report creating raw volumes (vmstore_qcow2_volumes false), or it
          is refused, because it would record qcow2 for raw data. Other
          backends (Ceph, LVM) never report that capability and are not
          asked for it (VME-49).

        Refusing ends the migration in error without any copy: Cinder does
        not fall back to the generic copy when this raises. --force-host-copy
        skips this method, but before_volume_copy still refuses a qcow2
        file.

        :param context: request context
        :param volume: volume to move
        :param host: destination; host['host'] is host@backend#pool and
                     host['capabilities'] its reported capabilities
        :returns: (moved, model_update)
        """
        caps = host.get('capabilities') or {}
        dest_pool = volume_utils.extract_host(host['host'], level='pool')
        here = (volume.provider_location or '').rstrip('/')
        if (dest_pool and dest_pool.rstrip('/') == here
                and caps.get('vendor_name') == self.vendor_name):
            LOG.info('Volume %(vol)s stays on VMstore share %(share)s; '
                     'moving it to %(host)s without copying.',
                     {'vol': volume.id, 'share': here, 'host': host['host']})
            return True, None

        file_format = self._format_for_copy(volume)
        if file_format != 'raw':
            reason = _("volume %(vol)s is a %(fmt)s file, which Cinder's "
                       "generic migration would cut at the volume size. "
                       "Move it to a host serving the same VMstore share, "
                       "or convert it to raw first.") % {
                'vol': volume.id, 'fmt': file_format}
        elif caps.get('vendor_name') != self.vendor_name:
            LOG.info("Volume %(vol)s is raw and %(host)s is not a VMstore "
                     "backend; using Cinder's generic migration.",
                     {'vol': volume.id, 'host': host['host']})
            return False, None
        elif caps.get('vmstore_qcow2_volumes') is not False:
            reason = _('destination %(host)s does not report creating raw '
                       'volumes (vmstore_qcow2_volumes false, driver 3.0.12 '
                       'or later), so it would record qcow2 for the raw '
                       'data of volume %(vol)s.') % {
                'host': host['host'], 'vol': volume.id}
        else:
            LOG.info('Volume %(vol)s is raw and %(host)s creates raw '
                     "volumes; using Cinder's generic migration.",
                     {'vol': volume.id, 'host': host['host']})
            return False, None
        LOG.error('Refusing to migrate volume %(vol)s to %(host)s: '
                  '%(reason)s', {'vol': volume.id, 'host': host['host'],
                                 'reason': reason})
        raise exception.VolumeMigrationFailed(reason=reason)

    def revert_to_snapshot(self, context, volume, snapshot):
        """Revert a raw volume with Cinder's generic copy; refuse qcow2.

        There is no VMstore revert in the driver yet. For a raw file this
        raises NotImplementedError, so Cinder runs its generic revert: a
        temporary volume from the snapshot (a VMstore clone) copied over
        the volume, exactly the volume size. That is the whole of a raw
        file, and the result matched the snapshot byte for byte (lab, PCD
        2026.8). A qcow2 file is larger than the volume size, so the same
        copy cut it short and the end of the disk was lost: a file with a
        qcow2 header is refused before it is touched, and so is a file
        whose format cannot be read. The header decides, not the recorded
        format: a qcow2 file recorded raw would be cut the same way, and a
        guest-written qcow2 header on a raw volume only costs a refusal.

        An encrypted volume always goes to the generic copy, whatever its
        header says (see _volume_file_format). Its only qcow2 file is the
        small placeholder Cinder creates before the first attach, which
        holds no guest data and is shorter than the volume size, so the
        copy takes all of it.

        Defining this also replaces the NFS revert that some Cinder builds
        give NfsDriver (RevertToSnapshotMixin, PCD 2026.12). It reads a
        snapshot info file VMstore volumes never have, so every revert
        failed and left the volume in error (lab, PCD 2026.12).

        A refused revert leaves the volume in error in Cinder with its file
        unchanged; Cinder has no other state for a failed revert.

        :param context: the request context
        :param volume: the volume to revert
        :param snapshot: its latest snapshot
        :raises NotImplementedError: raw file or encrypted volume, Cinder's
                                     generic revert runs
        :raises VolumeDriverException: qcow2 or unreadable file, nothing
                                       changed
        """
        if volume.encryption_key_id is not None:
            LOG.info('Reverting encrypted volume %(vol)s to snapshot '
                     '%(snap)s with Cinder\'s generic copy; its file is '
                     'handled as raw.',
                     {'vol': volume.id, 'snap': snapshot.id})
            raise NotImplementedError()
        path = os.path.join(self._local_volume_dir(volume),
                            self.get_active_image_from_info(volume))
        try:
            file_format = self._qemu_img_info(path, volume.name).file_format
        except Exception as error:
            file_format = None
            detail = _('its file format cannot be read (%s)') % error
        else:
            detail = _('its file is %s') % file_format
        if file_format == 'raw':
            LOG.info('Reverting raw volume %(vol)s to snapshot %(snap)s '
                     'with Cinder\'s generic copy',
                     {'vol': volume.id, 'snap': snapshot.id})
            raise NotImplementedError()
        msg = (_('Cannot revert volume %(vol)s to snapshot %(snap)s: '
                 '%(detail)s. Only raw volume files can be reverted; '
                 'Cinder\'s copy would cut a qcow2 file short. The volume '
                 'file is unchanged; create a new volume from the snapshot '
                 'instead.') % {'vol': volume.id, 'snap': snapshot.id,
                                'detail': detail})
        LOG.error(msg)
        raise exception.VolumeDriverException(message=msg)

    def _format_for_copy(self, volume) -> str:
        """Format of a volume's file, for deciding whether to byte-copy it.

        Uses the same rule as extend: raw wins if the probe, the record or
        an attachment says raw (a guest can write a qcow2 header into a raw
        volume, never the reverse), and an encrypted volume is always raw.
        Any doubt refuses the move.

        :param volume: volume reference
        :returns: 'raw' or the probed format
        """
        path = os.path.join(self._local_volume_dir(volume),
                            self.get_active_image_from_info(volume))
        try:
            info = self._qemu_img_info(path, volume.name)
        except Exception as error:
            reason = _('cannot read the format of volume %(vol)s '
                       '(%(err)s)') % {'vol': volume.id, 'err': error}
            LOG.error('Refusing to migrate: %s', reason)
            raise exception.VolumeMigrationFailed(reason=reason)
        return self._volume_file_format(volume, info.file_format)

    def before_volume_copy(self, context, src_vol, dest_vol, remote=None):
        """Refuse a generic copy of a volume that would lose data (VME-49).

        Cinder's generic migration calls this on the source host before it
        byte-copies the volume into a temporary volume the destination
        created. That copy runs for a migration migrate_volume left to
        Cinder, and for --force-host-copy or a retype that changes
        encryption, which both skip migrate_volume. It copies volume.size
        bytes into a volume recorded raw, so:

        - a source file handled as qcow2 (_format_for_copy) is refused: it
          would be cut at the volume size and presented raw;
        - a change of encryption is refused: Cinder then attaches both
          volumes through os-brick's LUKS encryptor, which replaces the NFS
          volume file with a symbolic link to its dm-crypt device, so the
          data never reaches the file.

        With the same encryption on both sides Cinder attaches no encryptor
        (_copy_volume_data checks volume_types_encryption_changed) and the
        destination gets the source's key: an encrypted volume is copied as
        the bytes of its raw LUKS file, which keeps the data. That copy, and
        the copy of an unencrypted raw file, are left to Cinder.

        A refusal fails the migration before any data is copied: Cinder
        deletes the temporary volume, keeps the source volume where it was
        and sets its migration status to error.

        :param context: request context of the migration
        :param src_vol: the volume being migrated, on this backend
        :param dest_vol: the temporary volume on the destination
        :param remote: which of the two volumes are on another host
        :raises VolumeMigrationFailed: the copy would lose data
        """
        src_encrypted = src_vol.encryption_key_id is not None
        dest_encrypted = dest_vol.encryption_key_id is not None
        if (src_encrypted != dest_encrypted
                or volume_types.volume_types_encryption_changed(
                    context, src_vol.volume_type_id,
                    dest_vol.volume_type_id)):
            reason = _('the copy of volume %(src)s to %(dest)s changes its '
                       'encryption, so Cinder would copy it through '
                       'dm-crypt, which replaces an NFS volume file with a '
                       'link to the device: the data would be lost. Create '
                       'a volume of the new type and copy the data from an '
                       'instance instead.') % {
                'src': src_vol.id, 'dest': dest_vol.id}
        else:
            file_format = self._format_for_copy(src_vol)
            if file_format == 'raw':
                return
            reason = _("volume %(src)s is a %(fmt)s file, which Cinder's "
                       "generic copy would cut at the volume size and "
                       "present as raw. Convert it to raw first, for "
                       "example by uploading it to an image and creating a "
                       "new volume from that image.") % {
                'src': src_vol.id, 'fmt': file_format}
        LOG.error('Refusing to copy volume %(src)s to %(dest)s: %(reason)s',
                  {'src': src_vol.id, 'dest': dest_vol.id, 'reason': reason})
        raise exception.VolumeMigrationFailed(reason=reason)

    def _update_volume_stats(self) -> None:
        LOG.info('VmstoreNfsDriver _update_volume_stats')

        # Drop any memo from a previous refresh (or from a capacity check on
        # the create path) so this refresh scans the share exactly once.
        self._share_scan = None

        # Run the standard NFS stats chain. Our overridden _get_capacity_info
        # and _get_provisioned_capacity are called here, so no du is invoked.
        # _get_capacity_info performs the single scan; _get_provisioned_capacity
        # and the volume count below reuse it.
        super()._update_volume_stats()
        data = self._stats

        # Volume count is not tracked by the parent chain, but
        # _get_capacity_info already counted while summing sizes, so reuse
        # that scan instead of walking the share a second time.
        share_string = self._get_share_path()
        mount_path = self._get_mount_point_for_share(share_string)
        total_volumes, _provisioned_bytes = self._cached_scan(mount_path)

        location_info = '%(driver)s:%(host)s:%(path)s' % {
            'driver': self.nas_driver,
            'host': self.nas_host,
            'path': self.nas_path
        }
        display_name = 'Capabilities of %(product)s %(protocol)s driver' % {
            'product': self.product_name,
            'protocol': self.storage_protocol
        }

        # There will always be exactly 1 pool for NFS driver.
        # VMstore always uses thin provisioning regardless of nfs_sparsed_volumes.
        pool = {
            'pool_name': share_string,
            'total_capacity_gb': data['total_capacity_gb'],
            'free_capacity_gb': data['free_capacity_gb'],
            'reserved_percentage': data['reserved_percentage'],
            'provisioned_capacity_gb': data['provisioned_capacity_gb'],
            'max_over_subscription_ratio': data['max_over_subscription_ratio'],
            'thin_provisioning_support': True,
            'thick_provisioning_support': False,
            'total_volumes': total_volumes,
            'multiattach': False,
            'QoS_support': False,
            'online_extend_support': True,
            # Format new volumes get here: always raw (VME-37), whatever
            # vmstore_qcow2_volumes says. migrate_volume on a 3.0.12 source
            # refuses to byte-copy a raw volume to a destination that does
            # not report False, so keep reporting it after the option goes.
            'vmstore_qcow2_volumes': False,
            'consistencygroup_support': False,
            'consistent_group_snapshot_enabled': False,
        }

        self._stats = {
            'backend_state': 'up',
            'driver_version': self.VERSION,
            'vendor_name': self.vendor_name,
            'storage_protocol': self.storage_protocol,
            'volume_backend_name': self.backend_name,
            'location_info': location_info,
            'display_name': display_name,
            'sparse_copy_volume': True,
            'pools': [pool],
        }
        LOG.debug('Updated volume backend statistics for host %(host)s '
                  'and volume backend %(backend_name)s: %(stats)s',
                  {'host': self.host,
                   'backend_name': self.backend_name,
                   'stats': self._stats})

    def create_volume(self, volume: objects.Volume) -> dict:
        """Creates a volume.

        :param volume: volume reference
        :returns: provider_location update dict for database
        """

        LOG.info('Creating volume %s', volume.name_id)
        if volume.encryption_key_id and not self._supports_encryption:
            message = _('Encryption is not yet supported.')
            raise exception.VolumeDriverException(message=message)

        LOG.debug('Creating volume %(vol)s', {'vol': volume.name_id})
        self._ensure_shares_mounted()

        volume.provider_location = self._get_share_path()

        LOG.info('casted to %s', volume.provider_location)

        self._do_create_volume(volume)
        self.refresh_hypervisor(volume)
        return {'provider_location': volume.provider_location}

    def _do_create_volume(self, volume: objects.Volume) -> None:
        """Create a new volume file, always raw (VME-37, ADR-0005 step 3).

        Replaces RemoteFSDriver._do_create_volume, which creates a qcow2
        file when vmstore_qcow2_volumes is True and then leaves self.format
        at 'qcow2', instance state that every later record on the backend
        used. Here the option is ignored, with one warning per backend, and
        the rest is Cinder's raw branch: a sparse file with
        vmstore_sparsed_volumes, a regular one otherwise, the file
        permissions, then the format record saved as admin. self.format is
        never changed.

        Encrypted volumes keep Cinder's encrypted branch, which never read
        the option.

        :param volume: volume reference
        """
        self._warn_if_qcow2_volumes()
        if volume.encryption_key_id is not None:
            super()._do_create_volume(volume)
            return

        volume_path = self.local_path(volume)
        if getattr(self.configuration,
                   self.driver_prefix + '_sparsed_volumes', False):
            self._create_sparsed_file(volume_path, volume.size)
        else:
            self._create_regular_file(volume_path, volume.size)
        self._set_rw_permissions(volume_path)
        # Saved as admin, as Cinder does: a non-admin save fails here when
        # the volume is being created from an image.
        self._set_volume_format(volume, 'raw')

    def delete_volume(self, volume):
        """Deletes a logical volume.

        Refused with VolumeIsBusy while Cinder still has snapshots of the
        volume (VME-49): see _refuse_delete_with_snapshots.

        :param volume: volume reference
        :raises VolumeIsBusy: Cinder still has snapshots of the volume
        """

        LOG.info('Deleting volume %s', volume.name_id)
        LOG.debug('Deleting volume %(vol)s, provider_location: %(loc)s',
                  {'vol': volume.name_id, 'loc': volume.provider_location})
        self._refuse_delete_with_snapshots(volume)

        if not volume.provider_location:
            LOG.warning('Volume %s does not have provider_location '
                        'specified, skipping', volume.name)
            return

        # Delete all VMstore snapshots associated with this volume
        self._delete_volume_snapshots(volume)

        info_path = self._local_path_volume_info(volume)
        info = self._read_info_file(info_path, empty_if_missing=True)

        if info:
            base_volume_path = os.path.join(self._local_volume_dir(volume),
                                            info['active'])
            self._delete(info_path)
        else:
            base_volume_path = self._local_path_volume(volume)

        volume_path = base_volume_path
        self._delete(volume_path)

    @staticmethod
    def _refuse_delete_with_snapshots(volume) -> None:
        """Raise VolumeIsBusy while Cinder still has snapshots of a volume.

        A cascade delete (volume delete --cascade) calls delete_snapshot for
        each snapshot of the volume, then delete_volume whatever happened.
        A snapshot VMstore refuses to delete because volumes created from it
        still exist raises SnapshotIsBusy, and Cinder sets it back to
        available. Deleting the volume then left that snapshot available
        with no volume: it could be neither used nor deleted. VolumeIsBusy
        makes Cinder set the volume back to available instead, with nothing
        deleted on VMstore or the share.

        No other delete reaches the driver with snapshots: the API refuses
        to delete a volume that has any unless the delete is a cascade, and
        the volumes Cinder creates and deletes itself (migration, backup
        and generic revert temporary volumes) never have snapshots. Unmanage
        does not call delete_volume. The snapshots are read with an admin
        context, as the manager does.

        :param volume: the volume to be deleted
        :raises VolumeIsBusy: Cinder still has snapshots of the volume
        """
        snapshots = objects.SnapshotList.get_all_for_volume(
            context.get_admin_context(), volume.id)
        if not snapshots:
            return
        msg = (_('Volume %(vol)s is not deleted: Cinder still has its '
                 'snapshots %(snaps)s. VMstore refuses to delete a snapshot '
                 'while volumes created from it exist; delete those '
                 'volumes, then the snapshots, then this volume.') %
               {'vol': volume.id,
                'snaps': ', '.join(snapshot.id for snapshot in snapshots)})
        LOG.warning(msg)
        raise exception.VolumeIsBusy(message=msg, volume_name=volume.name)

    def _delete_volume_snapshots(self, volume):
        """Delete all VMstore snapshots associated with the volume.

        :param volume: volume reference
        """
        LOG.info('VmstoreNfsDriver _delete_volume_snapshots for volume: %s',
                 volume.name_id)
        volume_id = volume.name_id
        LOG.debug('Checking for VMstore snapshots associated with '
                  'volume %(vol)s', {'vol': volume_id})
        try:
            snapshots = self.vmstore.snapshots.list({'contain': volume_id})
            for vmstore_snapshot in snapshots:
                if vmstore_snapshot.get('vmName') == volume_id:
                    snap_uuid = vmstore_snapshot['uuid']['uuid']
                    LOG.debug('Deleting VMstore snapshot %(snap_uuid)s '
                              'for volume %(vol)s',
                              {'snap_uuid': snap_uuid, 'vol': volume_id})
                    try:
                        self.vmstore.snapshots.delete(snap_uuid)
                    except api.VmstoreException as e:
                        LOG.warning('Could not delete VMstore snapshot '
                                    '%(snap)s of volume %(vol)s (%(reason)s); '
                                    'deleting the volume anyway, the '
                                    'snapshot stays on VMstore.',
                                    {'snap': snap_uuid, 'vol': volume_id,
                                     'reason': self._vmstore_reason(e)})
        except api.VmstoreException as e:
            LOG.warning('Failed to list snapshots for volume %(vol)s: %(err)s',
                        {'vol': volume_id, 'err': e})

    def _get_share_path(self):
        LOG.info('VmstoreNfsDriver _get_share_path')
        nas_host = self.configuration.nas_host
        nas_share_path = self.configuration.nas_share_path

        return '%s:%s' % (nas_host, nas_share_path)

    def _check_snapshot_support(self, setup_checking=False):
        LOG.info('VmstoreNfsDriver _check_snapshot_support, '
                 'setup_checking: %s', setup_checking)
        return True

    def create_snapshot(self, snapshot):
        """Creates a snapshot.

        VirtualDisk discovery is performed outside the coordination lock
        via _get_virtual_disk_with_retry() to avoid blocking other Cinder workers
        during potentially long VMstore cache population waits.

        :param snapshot: snapshot reference
        """
        LOG.info('Creating snapshot %s', snapshot['name'])
        volume = snapshot.volume

        # Get virtual disk with retry and hypervisor refresh
        vd = self._get_virtual_disk_with_retry(volume)
        if not vd:
            msg = f'Virtual disk for volume {volume["name"]} not found, cannot create snapshot'
            LOG.error(msg)
            raise api.VmstoreException(code='NotFound', message=msg)

        lock_key = self._get_snapshot_lock_key(snapshot.id)
        return self._create_snapshot_locked(snapshot, vd, lock_key)

    @coordination.synchronized('{lock_key}')
    def _create_snapshot_locked(self, snapshot, vd, lock_key):
        """Creates a snapshot.

        Uses volume-level lock to allow concurrent snapshots of different volumes.

        :param snapshot: snapshot reference
        :param vd: virtual disk info for the snapshot's volume
        :param lock_key: coordination lock key
        :returns: {'provider_id': <VMstore snapshot UUID>} when VMstore
                  returns the UUID, otherwise None (delete then finds the
                  snapshot by name)
        """
        LOG.debug('Creating snapshot (with locking) after aquiring vd %s', snapshot['name'])
        volume = snapshot.volume
        vmstore_subdir = self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)
        volume_path = os.path.join(vmstore_subdir, volume['name'])
        payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                       'beans.cinder.CinderSnapshotSpec'),
            'file': volume_path,
            'vmName': vd[0]['vmName'],
            'description': snapshot['name'],
            'vmTintriUuid': vd[0]['vmUuid']['uuid'],
            'instanceId': vd[0]['instanceUuid'],
            'snapshotCreator': 'Vmstore cinder driver',
            'deletionPolicy': 'DELETE_ON_EXPIRATION'
        }
        resp = self.vmstore.snapshots.create(payload)
        snap_uuid = self._snapshot_uuid_from_response(resp)
        LOG.info('Snapshot %(name)s created successfully, VMstore '
                 'snapshot %(uuid)s',
                 {'name': snapshot['name'], 'uuid': snap_uuid or 'unknown'})
        if snap_uuid:
            return {'provider_id': snap_uuid}
        return None

    @staticmethod
    def _snapshot_uuid_from_response(resp):
        """Return the VMstore snapshot UUID from a cinder/snapshot response.

        VMstore answers with a list holding the UUID, as a string or as a
        Uuid object. Anything else gives None.
        """
        if not isinstance(resp, list) or not resp:
            return None
        first = resp[0]
        if isinstance(first, str):
            return first or None
        if isinstance(first, dict) and isinstance(first.get('uuid'), dict):
            return first['uuid'].get('uuid') or None
        return None

    @staticmethod
    def _snapshot_in_use(error):
        """True if VMstore refused a snapshot delete because of clones.

        VMstore answers a refused snapshot delete with ERR-API-3107 and the
        reason in causeDetails. Clones and leftover clone directories give
        "its live VM is still present" (filesystem error 27035, which clears
        once the live file sharing the snapshot is deleted) or "has younger
        or older siblings". The text check matches the 27035 reason
        whatever the code.
        """
        return (error.code == 'ERR-API-3107'
                or 'VM is still present' in str(error))

    @staticmethod
    def _vmstore_reason(error):
        """Return VMstore's reason for a refused request, for messages.

        VMstore puts it in causeDetails: after "Reason: " when the answer
        names the object ("Failed to delete snapshot (ID=...) of VM ....
        Reason: Cannot delete the shared snapshot because its live VM is
        still present"), otherwise on its own ("Filesystem is not running.
        Please retry").
        """
        details = getattr(error, 'cause_details', None) or str(error)
        return ' '.join(details.rsplit('Reason:', 1)[-1].split())

    @classmethod
    def _snapshot_busy_message(cls, name, snap_uuid, error):
        """Message for a snapshot delete VMstore refused (VME-48)."""
        return (f'VMstore refused to delete snapshot {snap_uuid} for Cinder '
                f'snapshot {name} ({cls._vmstore_reason(error)}). If volumes '
                f'were created from this snapshot, delete them first; '
                f'otherwise retry the delete later.')

    @staticmethod
    def _snapshot_provider_id(snapshot):
        """Return the VMstore snapshot UUID recorded at create, or None."""
        provider_id = getattr(snapshot, 'provider_id', None)
        if isinstance(provider_id, str) and provider_id:
            return provider_id
        return None

    def _find_vmstore_snapshot(self, name):
        """Return the UUID of the VMstore snapshot described as name, or None.

        Raises when VMstore cannot answer the query: a NotFound on the
        listing does not show that the snapshot is gone.
        """
        try:
            snapshots = self.vmstore.snapshots.list({'contain': name})
        except api.VmstoreException as e:
            msg = f'Cannot look up VMstore snapshot {name}: {e}'
            LOG.error(msg)
            raise api.VmstoreException(code=e.code, message=msg)
        for item in snapshots or []:
            if isinstance(item, dict) and item.get('description') == name:
                return item['uuid']['uuid']
        return None

    @staticmethod
    def _snapshot_delete_error(name, snap_uuid, error, reason=None):
        """Log and return one error naming both snapshots and VMstore's answer."""
        detail = f'{reason}: {error}' if reason else str(error)
        msg = (f'Failed to delete VMstore snapshot {snap_uuid} for Cinder '
               f'snapshot {name}: {detail}')
        LOG.error(msg)
        return api.VmstoreException(code=error.code, message=msg)

    def delete_snapshot(self, snapshot):
        """Deletes a snapshot.

        Uses snapshot-level lock to allow concurrent deletion of different snapshots.
        A delete VMstore refuses as busy names any leftover clone directory
        of the snapshot on the share (VME-49, _busy_with_leftover_clone_dirs).

        :param snapshot: snapshot reference
        """
        lock_key = self._get_snapshot_lock_key(snapshot.id)
        try:
            return self._delete_snapshot_locked(snapshot, lock_key)
        except exception.SnapshotIsBusy as busy:
            leftovers = self._leftover_clone_dirs(snapshot['name'])
            if not leftovers:
                raise
            raise self._busy_with_leftover_clone_dirs(
                snapshot['name'], busy, leftovers) from busy

    def _leftover_clone_dirs(self, snapshot_name: str) -> List[str]:
        """Return the leftover temporary clone directories of a snapshot.

        A volume create from a snapshot has VMstore clone it into
        <share>/<snapshot name>-vol-<volume id>/, then moves the file out
        and removes the directory. Drivers before 3.0.12 left the directory
        when the create failed (VMTS-225); this one leaves it only when
        removing it fails, and logs an error. VMstore counts it as a clone of
        the snapshot and refuses every delete of the snapshot
        (ERR-API-3107) until it is removed. The directories are only
        reported, never removed here: the driver cannot tell whether
        anything still uses the file in one.

        :param snapshot_name: the Cinder snapshot name
        :returns: local paths of the directories, sorted; empty when there
                  are none or the share cannot be listed
        """
        prefix = '%s-vol-' % snapshot_name
        try:
            mount_dir = self._get_mount_point_for_share(
                self._get_share_path())
            with os.scandir(mount_dir) as entries:
                return sorted(entry.path for entry in entries
                              if entry.name.startswith(prefix)
                              and entry.is_dir(follow_symlinks=False))
        except Exception as error:
            LOG.debug('Could not look for leftover clone directories of '
                      'snapshot %(snap)s: %(err)s',
                      {'snap': snapshot_name, 'err': error})
            return []

    @staticmethod
    def _busy_with_leftover_clone_dirs(snapshot_name, busy, leftovers):
        """SnapshotIsBusy that adds the leftover clone directories to busy.

        :param snapshot_name: the Cinder snapshot name
        :param busy: the SnapshotIsBusy the delete raised
        :param leftovers: paths from _leftover_clone_dirs
        :returns: a SnapshotIsBusy with busy's message and the directories
        """
        if len(leftovers) == 1:
            hint = _('A leftover clone directory %s from an earlier failed '
                     'volume create still uses this snapshot; remove it '
                     'once no volume uses it.') % leftovers[0]
        else:
            hint = _('Leftover clone directories %s from earlier failed '
                     'volume creates still use this snapshot; remove them '
                     'once no volume uses them.') % ', '.join(leftovers)
        message = str(busy).rstrip()
        if not message.endswith('.'):
            message += '.'
        message = '%s %s' % (message, hint)
        LOG.warning('Snapshot %(snap)s: %(hint)s',
                    {'snap': snapshot_name, 'hint': hint})
        return exception.SnapshotIsBusy(message=message,
                                        snapshot_name=snapshot_name)

    @coordination.synchronized('{lock_key}')
    def _delete_snapshot_locked(self, snapshot, lock_key):
        """Deletes a snapshot with coordination lock.

        The VMstore snapshot is the one recorded in provider_id at create,
        or else the one whose description is the Cinder snapshot name. The
        delete reports success only when that snapshot is gone (VME-34):
        VMstore can answer NotFound for a snapshot that still exists, for
        example while its VM association is broken (VMTS-279), so a
        NotFound is checked against a fresh listing. A snapshot that clones
        still use is refused with SnapshotIsBusy, whose message quotes
        VMstore's reason: Cinder keeps it available and the VMstore
        snapshot is deleted once its clones are gone.
        Reporting success there left the VMstore snapshot on the array for
        good.

        :param snapshot: snapshot reference
        :param lock_key: coordination lock key
        """
        name = snapshot['name']
        LOG.info('Deleting snapshot %s', name)
        snap_uuid = (self._snapshot_provider_id(snapshot)
                     or self._find_vmstore_snapshot(name))
        if not snap_uuid:
            LOG.info('Did not find snapshot %(name)s, '
                     'this is ok for deletion.', {'name': name})
            return

        try:
            self.vmstore.snapshots.delete(snap_uuid, missing_ok=False)
        except api.VmstoreException as e:
            if self._snapshot_in_use(e):
                msg = self._snapshot_busy_message(name, snap_uuid, e)
                LOG.warning(msg)
                raise exception.SnapshotIsBusy(message=msg,
                                               snapshot_name=name)
            if e.code != 'RESOURCE_NOT_FOUND':
                raise self._snapshot_delete_error(name, snap_uuid, e)
            remaining = self._find_vmstore_snapshot(name)
            if remaining:
                raise self._snapshot_delete_error(
                    name, remaining, e,
                    'VMstore answered NotFound but still lists the snapshot')
            LOG.info('Snapshot %(name)s (VMstore %(uuid)s) is no longer '
                     'on VMstore', {'name': name, 'uuid': snap_uuid})
            return
        LOG.info('Snapshot %(name)s (VMstore %(uuid)s) deleted successfully',
                 {'name': name, 'uuid': snap_uuid})

    def delete_group_snapshot(self, context, group_snapshot, snapshots):
        """Delete a group snapshot, or refuse while volumes use its snapshots.

        The driver has no other group calls, so Cinder runs groups through
        its generic code on top of the single-volume calls. Cinder's generic
        group snapshot delete takes SnapshotIsBusy from a member and then
        destroys every member record anyway, so a snapshot that volumes
        created from it still use stayed on VMstore with no Cinder record
        (lab test G8, VME-38).

        Here the delete is refused before any snapshot is touched when
        volumes were created from one of its snapshots. A refused group
        delete can only end in error, so Cinder keeps the group snapshot
        with status error and its snapshots available; deleting it again
        once those volumes are gone works. Otherwise each snapshot is
        deleted with delete_snapshot; if VMstore still refuses one as busy
        (a clone Cinder has no record of), the delete is reported failed
        and Cinder keeps the records.

        :param context: the request context (elevated by Cinder)
        :param group_snapshot: the group snapshot
        :param snapshots: its snapshots
        :returns: model update for the group snapshot, model updates for its
                  snapshots
        """
        in_use = self._snapshots_with_volumes(context, snapshots)
        if in_use:
            LOG.warning(
                'Group snapshot %(group_snapshot)s not deleted: volumes '
                'created from its snapshots still exist (%(in_use)s). Delete '
                'those volumes, or the group created from it, then delete '
                'the group snapshot again.',
                {'group_snapshot': group_snapshot.id,
                 'in_use': '; '.join(in_use)})
            return ({'status': fields.GroupSnapshotStatus.ERROR},
                    [{'id': snapshot.id,
                      'status': fields.SnapshotStatus.AVAILABLE}
                     for snapshot in snapshots])

        model_update = {'status': group_snapshot.status}
        snapshot_updates = []
        for snapshot in snapshots:
            update = {'id': snapshot.id}
            try:
                self.delete_snapshot(snapshot)
                update['status'] = fields.SnapshotStatus.DELETED
            except exception.SnapshotIsBusy as busy:
                LOG.warning('Group snapshot %(group_snapshot)s: snapshot '
                            '%(snapshot)s stays available: %(err)s',
                            {'group_snapshot': group_snapshot.id,
                             'snapshot': snapshot.id, 'err': busy})
                update['status'] = fields.SnapshotStatus.AVAILABLE
                model_update['status'] = fields.GroupSnapshotStatus.ERROR
            except Exception as e:
                LOG.error('Group snapshot %(group_snapshot)s: snapshot '
                          '%(snapshot)s not deleted: %(err)s',
                          {'group_snapshot': group_snapshot.id,
                           'snapshot': snapshot.id, 'err': e})
                update['status'] = fields.SnapshotStatus.ERROR
                model_update['status'] = fields.GroupSnapshotStatus.ERROR
            snapshot_updates.append(update)
        return model_update, snapshot_updates

    @staticmethod
    def _snapshots_with_volumes(ctxt, snapshots):
        """Return '<snapshot id>: <volume ids>' for each snapshot in use.

        A snapshot is in use while Cinder has a volume created from it; the
        array refuses to delete it (ERR-API-3107). Read with an admin
        context: the volumes may belong to another project.
        """
        admin_context = ctxt.elevated()
        in_use = []
        for snapshot in snapshots:
            volumes = objects.VolumeList.get_all(
                admin_context, filters={'snapshot_id': snapshot.id})
            if volumes:
                in_use.append('%s: %s' % (
                    snapshot.id, ', '.join(v.id for v in volumes)))
        return in_use

    def copy_image_to_volume(self,
                             context: context.RequestContext,
                             volume: objects.Volume,
                             image_service,
                             image_id: str,
                             disable_sparse: bool = False) -> None:
        """Fetch the image from image_service and write it to the volume.

        An encrypted volume gets here only from an encrypted image; see
        _copy_luks_image_to_volume.
        """
        LOG.info('VmstoreNfsDriver copy_image_to_volume, volume: %s, image_id: %s',
                 volume.id, image_id)
        if volume.encryption_key_id is not None:
            self._copy_luks_image_to_volume(
                context, volume, image_service, image_id, disable_sparse)
            return
        super().copy_image_to_volume(
            context, volume, image_service, image_id, disable_sparse)
        # fetch_to_raw replaced the file _do_create_volume made with a raw
        # one. When vmstore_qcow2_volumes was True, drivers before 3.0.11
        # (3.0.9.1 excepted) left the qcow2 record of that file (VMTS-252).
        self._set_volume_format(volume, 'raw')

    @staticmethod
    def _set_volume_format(volume, file_format):
        """Record the format of the volume file in admin metadata.

        Callers pass a format they know, never one probed from the file:
        the guest can write any header into it.

        :param volume: volume reference
        :param file_format: 'raw' or 'qcow2'
        """
        volume.admin_metadata['format'] = file_format
        with volume.obj_as_admin():
            volume.save()

    def _inherit_volume_format(self, volume, source):
        """Give a new volume its source's recorded format if that is raw.

        As in 3.0.11: the array copies the source file as is, so a raw
        source gives a raw volume, and the record keeps a guest-written
        qcow2 header in the copy from being treated as qcow2. A recorded
        qcow2 is not inherited: when vmstore_qcow2_volumes was True, drivers
        before 3.0.11 (3.0.9.1 excepted) recorded qcow2 for a volume created
        from an image, whose file is raw. The source's record is read with an
        admin context (_recorded_format), so this also works for requests
        from non-admin users, where 3.0.11 saw no record.

        :param volume: the new volume
        :param source: the source volume
        """
        if self._recorded_format(source) == 'raw':
            self._set_volume_format(volume, 'raw')

    def copy_volume_to_image(self,
                             context: context.RequestContext,
                             volume: objects.Volume,
                             image_service,
                             image_meta: dict) -> None:
        """Copy the volume to the specified image."""
        LOG.info('VmstoreNfsDriver copy_volume_to_image, volume: %s, image_id: %s',
                 volume.id, image_meta.get('id'))
        self._check_encrypted_upload(volume)
        super().copy_volume_to_image(
            context, volume, image_service, image_meta)

    def copy_image_to_encrypted_volume(self,
                                       context: context.RequestContext,
                                       volume: objects.Volume,
                                       image_service,
                                       image_id: str,
                                       disable_sparse: bool = False) -> None:
        """Write an unencrypted image into an encrypted volume (VME-49).

        Replaces Cinder's generic copy, which attaches the volume through
        os-brick's LUKS encryptor. For an NFS volume that encryptor opens
        the volume file with dm-crypt, then replaces the file with a symlink
        to the dm-crypt device (ln --symbolic --force): the image goes to an
        inode no longer linked on the share and is lost when the device
        closes, while the volume shows available.

        No device is attached here. The image is fetched to a raw file in
        image_conversion_dir with Cinder's own checks (fetch_to_raw: format
        inspection, no backing file, virtual size within the volume size).
        qemu-img then writes it into the volume file as a raw LUKS image, in
        place of the qcow2 placeholder create_volume made, encrypted with
        the passphrase Nova derives from the volume's key and with the
        volume type's cipher, as Cinder's NFS create does. The file is grown
        to exactly the volume size, as Nova expects of a natively decrypted
        LUKS volume: the guest sees the volume size less the LUKS header
        (about 2 MiB). On attach, Nova's isLuks check passes and Nova opens
        the file as it is, as raw (see _volume_file_format).

        :param context: request context
        :param volume: the encrypted volume
        :param image_service: image service
        :param image_id: the image to write
        :param disable_sparse: write every block of the image
        :raises VolumeDriverException: the volume type is not LUKS, qemu-img
            on this host cannot write LUKS images, or the key manager cannot
            give the key
        :raises ImageUnacceptable: the image fails Cinder's checks, or does
            not fit in the volume with the LUKS header
        """
        LOG.info('VmstoreNfsDriver copy_image_to_encrypted_volume, volume: '
                 '%s, image_id: %s', volume.id, image_id)
        encryption = volume_utils.check_encryption_provider(volume, context)
        cipher_spec = image_utils.decode_cipher(encryption['cipher'],
                                                encryption['key_size'])
        self._check_qemu_img_luks(volume)
        passphrase = self._volume_passphrase(context, volume)
        path = self.local_path(volume)
        with image_utils.temporary_file(
                prefix='vmstore-image-%s-' % volume.id,
                suffix='.raw') as image_path:
            image_utils.fetch_to_raw(context, image_service, image_id,
                                     image_path,
                                     self.configuration.volume_dd_blocksize,
                                     size=volume.size,
                                     run_as_root=self._execute_as_root,
                                     disable_sparse=disable_sparse)
            # mkstemp makes the file readable by its owner only; it is
            # removed as soon as qemu-img returns, whatever the outcome.
            with image_utils.temporary_file(
                    prefix='vmstore-luks-%s-' % volume.id) as key_path:
                with open(key_path, 'w') as key_file:
                    key_file.write(passphrase)
                image_utils.convert_image(image_path, path, 'luks',
                                          src_format='raw',
                                          run_as_root=self._execute_as_root,
                                          cipher_spec=cipher_spec,
                                          passphrase_file=key_path,
                                          disable_sparse=disable_sparse)
        self._finish_luks_volume_file(volume, path, image_id)

    def _copy_luks_image_to_volume(self, context, volume, image_service,
                                   image_id: str,
                                   disable_sparse: bool) -> None:
        """Write the image of an encrypted volume into an encrypted volume.

        Cinder sends an encrypted volume to copy_image_to_volume, not to
        copy_image_to_encrypted_volume, only when the image is the upload of
        an encrypted volume (image property cinder_encryption_key_id): a raw
        LUKS image whose key Cinder has cloned for this volume. So the image
        is copied as it is. Cinder's NFS copy then resizes the file with
        qemu-img without a format, which opens it as LUKS without the key
        and fails; here it is grown as raw instead.

        :param context: request context
        :param volume: the encrypted volume
        :param image_service: image service
        :param image_id: the image to write
        :param disable_sparse: write every block of the image
        :raises ImageUnacceptable: the image fails Cinder's checks, or is
            larger than the volume
        """
        path = self.local_path(volume)
        image_utils.fetch_to_raw(context, image_service, image_id, path,
                                 self.configuration.volume_dd_blocksize,
                                 size=volume.size,
                                 run_as_root=self._execute_as_root,
                                 disable_sparse=disable_sparse)
        self._finish_luks_volume_file(volume, path, image_id)

    def _finish_luks_volume_file(self, volume, path: str,
                                 image_id: str) -> None:
        """Grow a raw LUKS volume file to the volume size and record raw.

        A LUKS1 header does not store the payload size: the payload runs to
        the end of the file, so growing the file grows the disk the guest
        sees. The file is never cut, which would cut the image: a file
        longer than the volume (an image that fits the volume size but not
        with the LUKS header) is refused.

        :param volume: the encrypted volume
        :param path: local path of the volume file
        :param image_id: the image written into the file
        :raises ImageUnacceptable: the file is longer than the volume size
        """
        length = self._raw_file_size(path)
        if length > volume.size * units.Gi:
            raise exception.ImageUnacceptable(
                image_id=image_id,
                reason=_('with its LUKS header the image needs %(len)s '
                         'bytes, more than the %(size)sG of encrypted volume '
                         '%(vol)s; use a larger volume')
                % {'len': length, 'size': volume.size, 'vol': volume.id})
        self._grow_volume_file(volume, path, 'raw', volume.size, None)
        self._set_rw_permissions(path)
        # The encryption key id is left as it is: the file is encrypted with
        # that key.
        self._set_volume_format(volume, 'raw')

    def _check_qemu_img_luks(self, volume) -> None:
        """Refuse before any download if qemu-img cannot write LUKS images.

        qemu-img has the luks format with these options from QEMU 2.6. The
        generic copy is no fallback: on NFS it loses the image.

        :param volume: the volume to write
        :raises VolumeDriverException: qemu-img lacks the luks format or one
            of the options
        """
        options = ('key-secret', 'cipher-alg', 'cipher-mode', 'ivgen-alg')
        try:
            out, _err = self._execute('qemu-img', 'create', '-f', 'luks',
                                      '-o', 'help')
        except (processutils.ProcessExecutionError, OSError):
            LOG.warning('qemu-img create -f luks -o help failed.',
                        exc_info=True)
            out = ''
        missing = [option for option in options
                   if '%s=' % option not in (out or '')]
        if missing:
            raise exception.VolumeDriverException(message=_(
                'Cannot write the image into encrypted volume %(vol)s: '
                'qemu-img on this cinder-volume host cannot create LUKS '
                'images with %(opts)s (QEMU 2.6 or later is needed).')
                % {'vol': volume.id, 'opts': ', '.join(missing)})

    @staticmethod
    def _volume_passphrase(context, volume) -> str:
        """Return the LUKS passphrase of an encrypted volume.

        Derived as Nova and Cinder's NFS create derive it: the hex string of
        the volume's symmetric key from the key manager (the same string as
        binascii.hexlify(key).decode()).

        :param context: request context
        :param volume: the encrypted volume
        :raises VolumeDriverException: the key manager cannot give the key
        """
        try:
            key = key_manager.API(CONF).get(context, volume.encryption_key_id)
            return key.get_encoded().hex()
        except Exception as error:
            LOG.error('Cannot read the encryption key of volume %(vol)s from '
                      'the key manager: %(err)s',
                      {'vol': volume.id, 'err': error})
            raise exception.VolumeDriverException(message=_(
                'Cannot read the encryption key of volume %(vol)s from the '
                'key manager (%(err)s).') % {'vol': volume.id, 'err': error})

    def _check_encrypted_upload(self, volume) -> None:
        """Refuse to upload an encrypted volume that has never been attached.

        Cinder's NFS upload reads the volume file: it attaches no device and
        no encryptor, so it never replaces the file with a symlink. A raw
        LUKS file (written by copy_image_to_encrypted_volume, or formatted
        by Nova on the first attach) is uploaded as it is, encrypted, which
        is what Cinder records the image as (cinder_encryption_key_id). An
        encrypted volume never attached still has the qcow2 placeholder
        Cinder creates, which holds no data and which qemu-img cannot
        convert without the key: refused here with the reason, instead of a
        qemu-img error.

        :param volume: the volume to upload
        :raises InvalidVolume: the encrypted volume's file is not raw
        """
        if volume.encryption_key_id is None:
            return
        path = os.path.join(self._local_volume_dir(volume),
                            self.get_active_image_from_info(volume))
        info = self._qemu_img_info(path, volume.name)
        if info.file_format != 'raw':
            raise exception.InvalidVolume(reason=_(
                'encrypted volume %(vol)s has never been attached: its file '
                'is still the %(fmt)s file Cinder creates for a new '
                'encrypted volume, which holds no data. Attach it to an '
                'instance once, then upload it.')
                % {'vol': volume.id, 'fmt': info.file_format})

    def create_volume_from_snapshot(self, volume, snapshot):
        """Create new volume from other's snapshot on appliance.

        Uses snapshot-level lock to allow concurrent clones from different snapshots.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        """
        lock_key = self._get_snapshot_lock_key(snapshot.id)
        result = self._create_volume_from_snapshot_locked(volume, snapshot, lock_key)
        self._inherit_volume_format(volume, snapshot.volume)
        self._extend_volume_for_cloned_volume(volume, snapshot['volume_size'])
        return result

    @coordination.synchronized('{lock_key}')
    def _create_volume_from_snapshot_locked(self, volume, snapshot, lock_key):
        """Create new volume from snapshot with coordination lock.

        Supports cross-backend snapshots by detecting if the snapshot resides
        on a different VMstore backend and using the appropriate API connection.
        For cross-backend scenarios, creates the clone on the source VMstore
        and then moves the data to the destination backend.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        :param lock_key: coordination lock key
        """
        LOG.info('Creating volume %(vol)s from snapshot %(snap)s with lock %(lock)s',
                 {'vol': volume['name'], 'snap': snapshot['name'], 'lock': lock_key})

        # Check if snapshot is from a different backend
        source_config, source_share = self._get_source_backend_info(snapshot)

        # Delegate to appropriate handler based on backend
        if source_config:
            # Cross-backend scenario
            self._create_volume_from_snapshot_cross_backend(
                volume, snapshot, source_config, source_share, lock_key)
        else:
            # Same-backend scenario
            self._create_volume_from_snapshot_same_backend(volume, snapshot, lock_key)

        # Async refresh - don't block waiting for hypervisor
        self.refresh_hypervisor(volume)
        volume.provider_location = self._get_share_path()
        return {'provider_location': volume.provider_location}

    def _clone_on_source_move_file(self, volume, snapshot, source_config,
                                   source_share, source_proxy, lock_key):
        """Create volume by cloning on source backend and moving file.

        This is the fallback method when replication paths are not available.
        Creates clone on source VMstore, then moves file to destination.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        :param source_config: configuration of the source backend
        :param source_share: source NFS share string
        :param source_proxy: VmstoreProxy for the source backend
        :param lock_key: coordination lock key
        """
        msg = (f'No replication paths found from source backend '
               f'{source_config.nas_host} to destination backend '
               f'{self.nas_host}. Falling back to clone on source backend '
               f'and manual file copy.')
        LOG.info(msg)

        # Ensure both source and destination NFS shares are mounted
        try:
            self._ensure_share_mounted(source_share)
        except Exception as e:
            LOG.error('Failed to mount source share %(share)s: %(err)s',
                    {'share': source_share, 'err': e})
            raise

        # Ensure destination share is mounted
        dest_share = self._get_share_path()
        try:
            self._ensure_share_mounted(dest_share)
        except Exception as e:
            LOG.error('Failed to mount destination share %(share)s: %(err)s',
                    {'share': dest_share, 'err': e})
            raise

        # Use source proxy to find snapshot
        snap_uuid = self._wait_for_snapshot(snapshot['name'],
                                            vmstore_proxy=source_proxy)

        if not snap_uuid:
            msg = (f'Snapshot {snapshot["name"]} not found on source '
                f'backend {source_config.nas_host}')
            LOG.error(msg)
            raise api.VmstoreException(code='NotFound', message=msg)

        # Create clone on SOURCE backend (where snapshot resides)
        # Use source backend's nas_path to construct clone path
        source_vmstore_subdir = source_config.nas_share_path.removeprefix(
            self.TINTRI_PATH_PREFIX)
        clone_name = f'{snapshot["name"]}-vol-{volume.name_id}'
        clone_path = os.path.join(source_vmstore_subdir, clone_name)

        payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                    'beans.cinder.CinderCloneSpec'),
            'tintriSnapshotUuid': snap_uuid,
            'destinationPaths': clone_path,
        }

        LOG.debug(
            'Creating clone from snapshot %(snap)s to %(path)s on source '
            'backend %(src)s with lock %(lock)s)',
            {'snap': snapshot['name'], 'path': clone_path,
            'src': source_config.nas_host, 'lock': lock_key})

        # Resolve the paths before the clone exists on the array (VMTS-225):
        # snapshot['volume_name'] is lazy-loaded from the database.
        source_mount_dir = self._get_mount_point_for_share(source_share)
        dest_mount_dir = self._get_mount_point_for_share(dest_share)
        source_temp_clone_dir = os.path.join(source_mount_dir, clone_name)
        source_temp_clone_path = os.path.join(source_temp_clone_dir,
                                              snapshot['volume_name'])
        dest_volume_path = os.path.join(dest_mount_dir, volume['name'])

        LOG.info(
            'Cloning on source and moving %(src)s to destination %(dst)s',
            {'src': source_temp_clone_path, 'dst': dest_volume_path})

        # Clone on the SOURCE proxy (same VMstore as the snapshot), then move
        # the file. The two shares are separate NFS mounts, so os.rename would
        # raise EXDEV; shutil.move falls back to copy and delete.
        self._clone_and_move(
            functools.partial(source_proxy.clones.create, payload),
            source_temp_clone_dir, source_temp_clone_path, dest_volume_path,
            move=shutil.move)

        LOG.info(
            'Successfully moved clone from %(src)s to %(dst)s with lock %(lock)s',
            {'src': source_config.nas_host, 'dst': self.nas_host, 'lock': lock_key})

    def _replicate_and_clone_volume(self, volume, snapshot, source_config,
                                    source_proxy, replication_paths, lock_key):
        """Create volume using VMstore replication path for remote clone.

        Uses VMstore replication infrastructure to clone from source to destination.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        :param source_config: configuration of the source backend
        :param source_proxy: VmstoreProxy for the source backend
        :param replication_paths: list of replication paths from source to destination
        :param lock_key: coordination lock key
        """
        LOG.info('Replication paths found from source backend '
                 '%(src)s to destination backend %(dst)s',
                 {'src': source_config.nas_host, 'dst': self.nas_host})
        # Use first repl path to do remote clone from source to destination
        replication_path = replication_paths[0]
        # DatastoreReplicationPath exposes a flat 'id' string, not the nested
        # {'uuid': {'uuid': ...}} shape used by snapshot/VM/task objects.
        replication_path_id = replication_path['id']
        snap_uuid = self._wait_for_snapshot(snapshot['name'],
                                            vmstore_proxy=source_proxy)
        if not snap_uuid:
            msg = f'Snapshot {snapshot["name"]} not found on source backend {source_config.nas_host}'
            LOG.error(msg)
            raise api.VmstoreException(code='NotFound', message=msg)

        # Name of destination directory on destination backend where cloned file will be created.
        # The VMstore remoteCopyInfo.directoryName is relative to the datastore root
        # (/tintri), so it keeps the share subdir prefix. For volume id = 123 and
        # nas_path = /tintri/cinder, destination_dir = cinder/clone-dst-123.
        clone_dir_name = f'clone-dst-{volume.id}'
        destination_dir = f'{self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)}/{clone_dir_name}'

        payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                    'beans.vm.VirtualMachineCloneSpec'),
            'snapshotId': snap_uuid,
            'remoteCopyInfo': {
                'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                        'beans.vm.VirtualMachineCloneSpec$RemoteCopyInfo'),
                'replicationPathId': replication_path_id,
                'directoryName': destination_dir
            }
        }

        # Resolve the paths before the array starts writing the clone
        # (VMTS-225): snapshot['volume_name'] is lazy-loaded from the database.
        # The local NFS mount already points at the share, so the clone is
        # visible directly under it as clone_dir_name.
        dest_mount_dir = self._get_mount_point_for_share(self._get_share_path())
        dest_clone_dir = os.path.join(dest_mount_dir, clone_dir_name)
        dest_cloned_file_path = os.path.join(dest_clone_dir,
                                             snapshot['volume_name'])
        dest_volume_path = os.path.join(dest_mount_dir, volume['name'])

        LOG.debug(
            'Creating remote clone from snapshot %(snap)s to %(path)s '
            'using replication path %(repl_path_id)s with lock %(lock)s)',
            {'snap': snapshot['name'], 'path': destination_dir,
            'repl_path_id': replication_path_id, 'lock': lock_key})

        # invoke the remote clone API
        task = source_proxy.virtual_machines.create(payload)
        task_id = task['uuid']['uuid']

        LOG.debug('Remote clone task created: %s', task_id)

        # Wait for the task to end in SUCCESS. A task that failed, was
        # cancelled, cannot be read or does not end in time raises (VME-48).
        # The directory is not removed here: unless the task is known to
        # have ended, the array may still be writing it.
        timeout = self.configuration.vmstore_task_timeout
        poll_interval = self.configuration.vmstore_task_poll_interval
        try:
            utils.wait_for_task_completion(
                source_proxy, task_id, timeout, poll_interval)
        except Exception as exc:
            LOG.error('Remote clone task %(task)s for volume %(vol)s did not '
                      'complete: %(err)s. Once the task has ended, remove '
                      '%(dir)s from the share if it is still there.',
                      {'task': task_id, 'vol': volume.id, 'err': exc,
                       'dir': dest_clone_dir})
            raise

        LOG.debug('Remote clone task %s completed successfully', task_id)

        # The task has ended: move the cloned file into place, and remove the
        # directory if anything fails from here on.
        def check_cloned_file():
            if not os.path.exists(dest_cloned_file_path):
                raise api.VmstoreException(
                    code='CloneFailed',
                    message=(f'Destination clone directory {dest_clone_dir} '
                             f'does not exist or does not contain the cloned '
                             f'file {os.path.basename(dest_cloned_file_path)}'))

        self._clone_and_move(check_cloned_file, dest_clone_dir,
                             dest_cloned_file_path, dest_volume_path)

        LOG.debug(
            'Clone renamed from %(src)s to %(dst)s with lock %(lock)s',
            {'src': dest_cloned_file_path, 'dst': dest_volume_path,
            'lock': lock_key})

    def _clone_and_move(self, create_clone, temp_clone_dir: str,
                        temp_clone_path: str, destination: str,
                        move=None) -> None:
        """Create a clone in a temporary directory and move its file into place.

        If anything fails, from the clone request to the move, the temporary
        directory is removed before the error is raised: while it exists the
        array counts it as a clone of the snapshot and refuses to delete the
        snapshot (ERR-API-3107, VMTS-225). Once the file is in place, failing
        to remove the then empty directory does not fail the create.

        :param create_clone: callable that makes the array create the clone
        :param temp_clone_dir: local path of the temporary clone directory
        :param temp_clone_path: local path of the cloned file in that directory
        :param destination: local path the file is moved to
        :param move: function that moves temp_clone_path to destination
                     (default os.rename)
        """
        try:
            create_clone()
            (move or os.rename)(temp_clone_path, destination)
        except Exception as exc:
            LOG.error('Creating %(dst)s from a clone in %(dir)s failed: '
                      '%(err)s', {'dst': destination, 'dir': temp_clone_dir,
                                  'err': exc})
            self._discard_temp_clone_dir(temp_clone_dir, exc)
            raise
        try:
            os.rmdir(temp_clone_dir)
        except OSError as exc:
            LOG.warning('Could not remove the temporary clone directory '
                        '%(dir)s after moving its file to %(dst)s: %(err)s',
                        {'dir': temp_clone_dir, 'dst': destination,
                         'err': exc})

    @staticmethod
    def _discard_temp_clone_dir(temp_clone_dir: str, error) -> None:
        """Remove the temporary clone directory of a failed create.

        :param temp_clone_dir: local path of the temporary clone directory
        :param error: the exception that made the create fail
        """
        if not os.path.lexists(temp_clone_dir):
            return
        try:
            shutil.rmtree(temp_clone_dir)
        except OSError as exc:
            LOG.error('Could not remove the temporary clone directory '
                      '%(dir)s after a failed create (%(err)s): %(rm_err)s. '
                      'Remove it from the share: until then the array counts '
                      'it as a clone of the snapshot and refuses to delete '
                      'the snapshot.',
                      {'dir': temp_clone_dir, 'err': error, 'rm_err': exc})
            return
        LOG.warning('Removed the temporary clone directory %(dir)s after a '
                    'failed create: %(err)s',
                    {'dir': temp_clone_dir, 'err': error})

    def _create_volume_from_snapshot_cross_backend(self, volume, snapshot,
                                                     source_config, source_share, lock_key):
        """Create volume from snapshot on a different backend.

        By default the clone is created on the source VMstore and the file is
        moved to the destination. When the backend option
        cross_backend_clone_use_repl_path is True and a VMstore replication
        path from the source to the destination exists, that path is used to
        remotely clone the data instead. If the option is disabled or no
        replication path is available, the clone-and-move-file fallback is
        used.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        :param source_config: configuration of the source backend
        :param source_share: source NFS share string
        :param lock_key: coordination lock key
        """
        LOG.info('Cross-backend volume creation: snapshot on %(src)s, '
                 'creating volume on %(dst)s',
                 {'src': source_config.nas_host, 'dst': self.nas_host})

        # Create a temporary VmstoreProxy for the source backend
        source_proxy = api.VmstoreProxy(
            self.driver_volume_type,
            source_config.volume_backend_name,
            source_config
        )

        # Use the replication-path remote clone only when it is enabled per
        # backend configuration and a replication path actually exists.
        # Otherwise fall back to cloning on the source and moving the file.
        replication_paths = None
        if self.configuration.cross_backend_clone_use_repl_path:
            replication_paths = utils.get_replication_paths(
                source_proxy, self.vmstore)
            if not replication_paths:
                LOG.warning('cross_backend_clone_use_repl_path is enabled but '
                            'no replication paths were found from source '
                            'backend %(src)s to destination backend %(dst)s; '
                            'falling back to clone-and-move-file.',
                            {'src': source_config.nas_host,
                             'dst': self.nas_host})

        if not replication_paths:
            self._clone_on_source_move_file(
                volume, snapshot, source_config, source_share,
                source_proxy, lock_key)
            return

        self._replicate_and_clone_volume(
            volume, snapshot, source_config, source_proxy,
            replication_paths, lock_key)

    def _create_volume_from_snapshot_same_backend(self, volume, snapshot, lock_key):
        """Create volume from snapshot on the same backend.

        The VMstore snapshot is the one recorded in provider_id at create
        (VME-48), as for delete. A snapshot without provider_id, created by
        a driver before 3.0.12, is found by name. A clone failure with a
        provider_id is raised naming that VMstore snapshot, never retried
        with the name: VMstore answers a missing snapshot with the same
        ERR-API-3206 as any other clone failure, and a snapshot found by
        name would not be the one recorded at create.

        :param volume: reference of volume to be created
        :param snapshot: reference of source snapshot
        :param lock_key: coordination lock key
        """
        LOG.debug('Snapshot %(snap)s is on current backend',
                  {'snap': snapshot['name']})

        provider_id = self._snapshot_provider_id(snapshot)
        if provider_id:
            snap_uuid = provider_id
            LOG.debug('Snapshot %(snap)s is VMstore snapshot %(uuid)s '
                      '(provider_id)',
                      {'snap': snapshot['name'], 'uuid': snap_uuid})
        else:
            snap_uuid = self._wait_for_snapshot(snapshot['name'])
            if not snap_uuid:
                msg = f'Snapshot {snapshot["name"]} not found after polling timeout'
                LOG.error(msg)
                raise api.VmstoreException(code='NotFound', message=msg)

        # Create clone on current backend
        vmstore_subdir = self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)
        clone_name = f'{snapshot["name"]}-vol-{volume.name_id}'
        clone_path = os.path.join(vmstore_subdir, clone_name)

        payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                       'beans.cinder.CinderCloneSpec'),
            'tintriSnapshotUuid': snap_uuid,
            'destinationPaths': clone_path,
        }

        # Resolve everything that needs the database or the share before the
        # clone exists on the array (VMTS-225): snapshot['volume_name'] is
        # lazy-loaded from the database.
        mount_dir = self._get_mount_point_for_share(self._get_share_path())
        temp_clone_dir = os.path.join(mount_dir, clone_name)
        temp_clone_path = os.path.join(temp_clone_dir, snapshot['volume_name'])
        clone_destination = os.path.join(mount_dir, volume['name'])

        LOG.debug(
            'Creating clone from snapshot %(snap)s to %(path)s '
            'with lock %(lock)s',
            {'snap': snapshot['name'], 'path': clone_path, 'lock': lock_key})

        # Use current backend's proxy to create the clone
        try:
            self._clone_and_move(
                functools.partial(self.vmstore.clones.create, payload),
                temp_clone_dir, temp_clone_path, clone_destination)
        except api.VmstoreException as exc:
            if not provider_id:
                raise
            raise self._provider_id_clone_error(snapshot, provider_id,
                                                exc) from exc

        LOG.debug(
            'Clone renamed from %(src)s to %(dst)s with lock %(lock)s',
            {'src': temp_clone_path, 'dst': clone_destination,
             'lock': lock_key})

    @staticmethod
    def _provider_id_clone_error(snapshot, provider_id, error):
        """Log and return a clone failure naming the recorded VMstore snapshot.

        A provider_id whose VMstore snapshot is gone, for example deleted
        out of band, fails here with VMstore's generic clone error.
        """
        msg = (f'Cannot clone VMstore snapshot {provider_id}, recorded in '
               f'provider_id of snapshot {snapshot["name"]}: {error}. If '
               f'that VMstore snapshot no longer exists, volumes cannot be '
               f'created from this snapshot; delete it.')
        LOG.error(msg)
        return api.VmstoreException(code=error.code, message=msg)

    def create_cloned_volume(self, volume, src_vref):
        """Creates a clone of the specified volume.

        VirtualDisk discovery is performed outside the coordination lock
        via _get_virtual_disk_with_retry() to avoid blocking other Cinder workers
        during potentially long VMstore cache population waits.

        :param volume: new volume reference
        :param src_vref: source volume reference
        """
        LOG.info('Creating cloned volume %(vol)s from source %(src)s', {'vol': volume['name'], 'src': src_vref['name']})

        # Get virtual disk with retry and hypervisor refresh
        vd = self._get_virtual_disk_with_retry(src_vref)
        if not vd:
            msg = f'Virtual disk for source volume {src_vref["name"]} not found, cannot create clone'
            LOG.error(msg)
            raise api.VmstoreException(code='NotFound', message=msg)

        lock_key = self._get_volume_lock_key(volume.id)
        result = self._create_cloned_volume_locked(volume, src_vref, vd, lock_key)
        self._inherit_volume_format(volume, src_vref)
        self._extend_volume_for_cloned_volume(volume, src_vref['size'])
        return result

    @coordination.synchronized('{lock_key}')
    def _create_cloned_volume_locked(self, volume, src_vref, vd, lock_key):
        """Creates a clone of the specified volume.

        Uses source volume-level lock to allow concurrent clones from different
        source volumes. Multiple clones can be created from different sources
        in parallel.

        Create a snapshot with DELETE_ON_ZERO_CLONE_REFERENCES.
        Create a cloned volume from that snapshot.
        When the cloned volume is deleted, snapshot will get deleted from
        Vmstore automatically due to deletionPolicy

        :param volume: new volume reference
        :param src_vref: source volume reference
        :param vd: virtual disk info for the source volume
        :param lock_key: coordination lock key
        """
        LOG.info('Creating cloned volume %(vol)s from source %(src)s with lock %(lock)s',
                 {'vol': volume.name_id, 'src': src_vref['name'], 'lock': lock_key})

        src_name = src_vref['name']
        vm_uuid = vd[0]['vmUuid']['uuid']
        clone_name = f'clone-{src_name}-{volume.name_id}'
        vmstore_subdir = self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)

        # Create snapshot for cloning
        payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                       'beans.cinder.CinderSnapshotSpec'),
            'file': os.path.join(vmstore_subdir, src_name),
            'vmName': vd[0]['vmName'],
            'description': clone_name,
            'vmTintriUuid': vm_uuid,
            'instanceId': vd[0]['instanceUuid'],
            'snapshotCreator': 'Vmstore cinder driver',
            'deletionPolicy': 'DELETE_ON_ZERO_CLONE_REFERENCES'
        }

        LOG.debug('Creating temporary snapshot for clone: %s', clone_name)
        resp = self.vmstore.snapshots.create(payload)
        snap_uuid = self._snapshot_uuid_from_response(resp)

        # If UUID not in response, poll for it with optimized backoff
        if not snap_uuid:
            LOG.debug('Snapshot UUID not in response, polling for %s', clone_name)
            snap_uuid = self._wait_for_snapshot(clone_name, vm_uuid=vm_uuid)

        if not snap_uuid:
            msg = f'Snapshot {clone_name} not found after creation'
            LOG.error(msg)
            raise api.VmstoreException(code='NotFound', causeDetails=msg)

        LOG.debug(
            'Snapshot %(name)s created with UUID %(uuid)s with lock %(lock)s',
            {'name': clone_name, 'uuid': snap_uuid, 'lock': lock_key})

        # Create clone from snapshot
        vmstore_subdir = self.nas_path.removeprefix(self.TINTRI_PATH_PREFIX)
        clone_path = os.path.join(vmstore_subdir, clone_name)

        clone_payload = {
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                       'beans.cinder.CinderCloneSpec'),
            'tintriSnapshotUuid': snap_uuid,
            'destinationPaths': clone_path,
        }

        # Resolve the paths before the clone exists on the array (VMTS-225).
        mount_dir = self._get_mount_point_for_share(self._get_share_path())
        temp_clone_dir = os.path.join(mount_dir, clone_name)
        temp_clone_path = os.path.join(temp_clone_dir, src_name)
        clone_destination = os.path.join(mount_dir, volume['name'])

        LOG.debug(
            'Creating clone from snapshot %(snap)s to %(path)s '
            'with lock %(lock)s',
            {'snap': clone_name, 'path': clone_path, 'lock': lock_key})
        self._clone_and_move(
            functools.partial(self.vmstore.clones.create, clone_payload),
            temp_clone_dir, temp_clone_path, clone_destination)
        LOG.debug(
            'Clone renamed from %(src)s to %(dst)s with lock %(lock)s',
            {'src': temp_clone_path, 'dst': clone_destination,
             'lock': lock_key})

        # Async refresh - don't block waiting for hypervisor
        self.refresh_hypervisor(volume)
        volume.provider_location = self._get_share_path()

        LOG.info(
            'Successfully created cloned volume %(vol)s from %(src)s '
            'with lock %(lock)s',
            {'vol': volume['name'], 'src': src_name, 'lock': lock_key})
        return {'provider_location': volume.provider_location}

    def _extend_volume_for_cloned_volume(self, volume, original_size: int) -> None:
        """Extend cloned volume if the requested size is larger than source."""
        new_size = volume['size']

        if new_size is None:
            raise exception.VolumeDriverException(
                message=_("New cloned volume size cannot be None"))

        if original_size is None:
            raise exception.VolumeDriverException(
                message=_("Original source volume size cannot be None"))

        LOG.debug(
            "Checking whether cloned volume %s needs resize. "
            "New size: %s, original size: %s.",
            volume['id'], new_size, original_size
        )

        if new_size > original_size:
            LOG.debug(
                "Resize the new volume %s to %s.",
                volume['id'], new_size
            )
            self.extend_volume(volume, new_size)

    def extend_volume(self, volume, new_size):
        """Extend a volume, including one attached to an instance.

        Detached volumes are handled by _extend_detached_volume, attached
        ones by _extend_attached_volume; the reasoning is in docs/adr/0004.

        :param volume: volume reference
        :param new_size: new size in GiB
        """
        lock_key = self._get_volume_lock_key(volume.id)
        if not self._is_volume_attached(volume):
            self._extend_detached_volume(volume, int(new_size), lock_key)
            return

        self._extend_attached_volume(volume, int(new_size), lock_key)

    @coordination.synchronized('{lock_key}')
    def _extend_detached_volume(self, volume, new_size: int, lock_key) -> None:
        """Extend a detached volume with coordination lock.

        Replaces the parent NfsDriver.extend_volume, which passes
        admin_metadata['format'] to qemu-img resize. That is qcow2 for a
        volume created from an image on a backend with vmstore_qcow2_volumes
        on (drivers before 3.0.11, 3.0.9.1 excepted), whose file is raw, so
        the resize failed (VMTS-252). No VM holds the file, so qcow2 is
        resized here.

        :param volume: volume reference
        :param new_size: new size in GiB
        :param lock_key: coordination lock key
        """
        LOG.info('Extending volume %(vol)s from %(old)sG to %(new)sG with '
                 'lock %(lock)s', {'vol': volume.id, 'old': volume.size,
                                   'new': new_size, 'lock': lock_key})
        if not self._is_share_eligible(volume.provider_location,
                                       new_size - volume.size):
            raise exception.ExtendVolumeError(
                reason=_('Insufficient space to extend volume %(vol)s to '
                         '%(new)sG') % {'vol': volume.id, 'new': new_size})

        # Use the active image file, as the parent does, in case a volume
        # still has a snapshot info file.
        path = os.path.join(self._local_volume_dir(volume),
                            self.get_active_image_from_info(volume))
        info = self._qemu_img_info(path, volume.name)
        file_format = self._volume_file_format(volume, info.file_format)
        if file_format not in ('raw', 'qcow2'):
            raise exception.ExtendVolumeError(
                reason=_('Cannot extend volume %(vol)s with format '
                         '%(fmt)s') % {'vol': volume.id, 'fmt': file_format})

        self._grow_volume_file(volume, path, file_format, new_size, info)

    @coordination.synchronized('{lock_key}')
    def _extend_attached_volume(self, volume, new_size: int, lock_key) -> None:
        """Extend an attached volume with coordination lock.

        Everything is validated before the file is touched, so a failed
        extend leaves the volume at its original size. The one exception is
        an instance leaving the shut-off state during an offline qcow2
        resize (see _extend_attached_qcow2).

        raw: grow the file here; Cinder then sends Nova the volume-extended
        event and Nova's virDomainBlockResize makes the guest see it.
        qcow2: the virtual size lives in the image header. The share is
        mounted nolock, so a qemu process on a compute host holding the
        file is invisible from this host, and rewriting the header under it
        corrupts the image. Leave it to Nova/qemu unless Nova confirms that
        every attached instance is shut off.

        :param volume: volume reference
        :param new_size: new size in GiB
        :param lock_key: coordination lock key
        """
        LOG.info('Extending attached volume %(vol)s from %(old)sG to '
                 '%(new)sG with lock %(lock)s',
                 {'vol': volume.id, 'old': volume.size, 'new': new_size,
                  'lock': lock_key})
        if new_size <= volume.size:
            raise exception.ExtendVolumeError(
                reason=_('New size %(new)sG must be larger than the current '
                         'size %(old)sG of volume %(vol)s')
                % {'new': new_size, 'old': volume.size, 'vol': volume.id})

        if not self._is_share_eligible(volume.provider_location,
                                       new_size - volume.size):
            raise exception.ExtendVolumeError(
                reason=_('Insufficient space to extend volume %(vol)s to '
                         '%(new)sG') % {'vol': volume.id, 'new': new_size})

        path = os.path.join(self._local_volume_dir(volume), volume.name)
        info = self._qemu_img_info(path, volume.name)
        file_format = self._volume_file_format(volume, info.file_format)

        if file_format == 'raw':
            self._grow_volume_file(volume, path, 'raw', new_size, info)
        elif file_format == 'qcow2':
            self._extend_attached_qcow2(volume, path, new_size, info)
        else:
            raise exception.ExtendVolumeError(
                reason=_('Cannot extend attached volume %(vol)s with '
                         'format %(fmt)s') % {'vol': volume.id,
                                              'fmt': file_format})

    def _volume_file_format(self, volume, probed_format: str) -> str:
        """Return the format to handle a volume file as.

        qemu-img info probes data the guest can write: a guest can put a
        qcow2 header at the start of a raw volume, but cannot make a qcow2
        file look raw, because the qcow2 header is outside what the guest
        sees. So raw wins if the probe, the format recorded for the volume
        (admin_metadata['format']) or the format Nova opened the file with
        (the connection_info of an attached attachment) says raw.

        A recorded qcow2 is not trusted: when vmstore_qcow2_volumes was
        True, drivers before 3.0.11 (3.0.9.1 excepted) recorded qcow2 for a
        volume created from an image, whose file copy_image_to_volume had
        replaced with a raw one, and those volumes still carry that record
        (VMTS-252). It is never rewritten.

        An encrypted volume (encryption_key_id set) is raw whatever the
        probe or the record says. Cinder creates one as a small qcow2 file
        with LUKS inside (_create_encrypted_volume_file). On attach, Nova's
        cryptsetup isLuks check fails on that file and Nova luksFormats it
        into a raw LUKS file of the file's current size (lab, PCD 2026.12).
        So it is reported as raw, after _reconcile_size_before_attach has
        grown the file to the volume size; reporting the probed qcow2 failed
        that attach, and the next attach gave the guest a disk of the small
        file's size. The record cannot decide: when vmstore_qcow2_volumes
        was True, drivers before 3.0.12 left self.format at qcow2 after a
        qcow2 create, so later encrypted volumes were recorded qcow2. The
        guest only writes ciphertext inside the LUKS payload, so it cannot
        put a qcow2 header at the start of the file; the only qcow2 an
        encrypted volume file can be is Cinder's placeholder, which Nova
        replaces on first attach. A raw LUKS file probes raw: Cinder's
        qemu_img_info reports luks as raw.

        :param volume: volume reference
        :param probed_format: format reported by qemu-img info
        :returns: the format to handle the file as
        """
        if probed_format == 'raw':
            return 'raw'
        if volume.encryption_key_id is not None:
            LOG.info('Volume %(vol)s is encrypted and its file probes as '
                     '%(fmt)s, the file Cinder creates before the first '
                     'attach; handling it as raw.',
                     {'vol': volume.id, 'fmt': probed_format})
            return 'raw'
        sources = {'recorded': self._recorded_format(volume)}
        for attachment in volume.volume_attachment or []:
            if attachment.attach_status != fields.VolumeAttachStatus.ATTACHED:
                continue
            # The volume manager stores the 'data' keys initialize_connection
            # returned at the top level of the attachment's connection_info.
            info = attachment.connection_info or {}
            opened = (info.get('format')
                      or (info.get('data') or {}).get('format'))
            if opened == 'raw':
                sources['attached'] = 'raw'
        for source, recorded in sources.items():
            if recorded == 'raw':
                LOG.warning('Volume %(vol)s file probes as %(fmt)s, which '
                            'the guest may have written, but its %(src)s '
                            'format is raw; handling it as raw.',
                            {'vol': volume.id, 'fmt': probed_format,
                             'src': source})
                return 'raw'
        return probed_format

    @staticmethod
    def _recorded_format(volume):
        """Return admin_metadata['format'] of a volume, or None.

        Read with an admin context, as the parent NfsDriver.extend_volume
        does, because admin metadata is not loaded for other users.

        :param volume: volume reference
        """
        admin_metadata = objects.Volume.get_by_id(
            context.get_admin_context(), volume.id).admin_metadata
        return (admin_metadata or {}).get('format')

    def _extend_attached_qcow2(self, volume, path: str, new_size: int,
                               info) -> None:
        """Extend an attached qcow2 volume without racing a running qemu.

        :param volume: volume reference
        :param path: local path of the volume file
        :param new_size: new size in GiB
        :param info: qemu-img info of the file
        """
        instance_uuids = self._attached_instance_uuids(volume)
        states = self._nova_instance_states(instance_uuids)
        if not self._all_shut_off(states):
            if states and any(status != 'SHUTOFF'
                              for status, _task, _power in states.values()):
                LOG.info('Volume %(vol)s is a qcow2 file attached to running '
                         'instance(s) %(inst)s; leaving the resize to Nova '
                         '(virDomainBlockResize).',
                         {'vol': volume.id, 'inst': instance_uuids})
            else:
                LOG.warning('Volume %(vol)s is a qcow2 file attached to '
                            '%(inst)s, which Nova did not confirm is shut '
                            'off; leaving the resize to Nova. If the instance '
                            'is shut off, Nova skips the resize and the guest '
                            'sees the new size only after the volume is '
                            'attached again (detach and attach, unshelve or '
                            'cold migration); starting or rebooting the '
                            'instance does not apply it.',
                            {'vol': volume.id, 'inst': instance_uuids})
            return

        self._grow_volume_file(volume, path, 'qcow2', new_size, info)

        # A power-on that started after the first check may have opened the
        # file during the resize.
        states = self._nova_instance_states(instance_uuids)
        if states is None:
            LOG.warning('Could not confirm with Nova that the instances '
                        'attached to volume %(vol)s (%(inst)s) stayed shut '
                        'off while its qcow2 file was resized offline. If one '
                        'was started at that time, check the image with '
                        '"qemu-img check" before trusting it.',
                        {'vol': volume.id, 'inst': instance_uuids})
        elif not self._all_shut_off(states):
            raise exception.ExtendVolumeError(
                reason=_('An instance attached to volume %(vol)s (%(inst)s) '
                         'left the shut-off state while its qcow2 file was '
                         'being resized offline to %(new)sG. Check the image '
                         'with "qemu-img check" before trusting it, then '
                         'reset the volume state.')
                % {'vol': volume.id, 'inst': instance_uuids,
                   'new': new_size})

    def _grow_volume_file(self, volume, path: str, file_format: str,
                          new_size: int, info) -> None:
        """Grow a raw or qcow2 volume file and verify its virtual size.

        raw is grown with truncate, which only changes the file length and is
        safe while a VM writes to the file. qcow2 must only be grown while no
        qemu process holds the file.

        The file is never shrunk. One already larger than new_size (left by
        an extend whose size check failed, or grown outside Cinder) is
        refused, and one already at new_size is left as is, so a retried
        extend succeeds.

        :param volume: volume reference
        :param path: local path of the volume file
        :param file_format: 'raw' or 'qcow2'
        :param new_size: new size in GiB
        :param info: qemu-img info of the file, read under the volume lock
        """
        target = new_size * units.Gi
        current = self._volume_file_size(path, file_format, info)
        if current > target:
            raise exception.ExtendVolumeError(
                reason=_('Volume %(vol)s file is already %(actual)s bytes, '
                         'larger than %(new)sG; refusing to shrink it')
                % {'vol': volume.id, 'actual': current, 'new': new_size})
        if current == target:
            LOG.info('Volume %(vol)s file is already %(new)sG; nothing to '
                     'grow.', {'vol': volume.id, 'new': new_size})
            return

        LOG.info('Growing %(fmt)s file of volume %(vol)s to %(new)sG',
                 {'fmt': file_format, 'vol': volume.id, 'new': new_size})
        if file_format == 'raw':
            self._execute('truncate', '-s', '%dG' % new_size, path,
                          run_as_root=self._execute_as_root)
            virtual_size = self._raw_file_size(path)
        else:
            image_utils.resize_image(path, new_size,
                                     run_as_root=self._execute_as_root,
                                     file_format=file_format)
            virtual_size = self._qemu_img_info(path, volume.name).virtual_size
        if virtual_size != target:
            raise exception.ExtendVolumeError(
                reason=_('Resizing volume %(vol)s file failed: virtual size '
                         'is %(actual)s bytes, expected %(new)sG')
                % {'vol': volume.id, 'actual': virtual_size, 'new': new_size})

    def _volume_file_size(self, path: str, file_format: str, info) -> int:
        """Return the virtual size of a volume file in bytes.

        A raw file's virtual size is its length. It is read from the file
        rather than the probe, which may have read a header the guest wrote.

        :param path: local path of the volume file
        :param file_format: format the file is handled as
        :param info: qemu-img info of the file
        """
        if file_format == 'raw':
            return self._raw_file_size(path)
        return info.virtual_size

    @staticmethod
    def _raw_file_size(path: str) -> int:
        return os.path.getsize(path)

    @staticmethod
    def _attached_instance_uuids(volume):
        """Return the instances a volume is attached to.

        :param volume: volume reference
        :returns: list of instance UUIDs of the attachments in the attached
                  state ([] if there are none), or None if any of them has
                  no instance (for example a host attachment), because then
                  nobody can confirm the file is not open
        """
        uuids = []
        for attachment in volume.volume_attachment or []:
            if attachment.attach_status != fields.VolumeAttachStatus.ATTACHED:
                continue
            if not attachment.instance_uuid:
                return None
            uuids.append(attachment.instance_uuid)
        return uuids

    def _nova_instance_states(self, instance_uuids):
        """Ask Nova for the state of the instances a volume is attached to.

        Instances Nova does not know (orphan attachments left behind by a
        deleted server) are skipped. The Nova calls run under the volume
        lock, at most vmstore_nova_api_timeout seconds each; there is one
        instance while the driver reports multiattach False.

        :param instance_uuids: list of instance UUIDs, or None
        :returns: dict of instance UUID to (status, task_state, power_state),
                  or None if Nova cannot answer: check disabled, no
                  instances known, a Nova error, or none of them exists
        """
        if not self.configuration.vmstore_online_extend_nova_check:
            return None
        if not instance_uuids:
            return None

        nova_api = nova.API()
        ctxt = context.get_admin_context()
        timeout = self.configuration.vmstore_nova_api_timeout
        states = {}
        for instance_uuid in instance_uuids:
            try:
                server = nova_api.get_server(ctxt, instance_uuid,
                                             privileged_user=True,
                                             timeout=timeout)
            except exception.ServerNotFound:
                LOG.warning('Instance %(inst)s has an attachment in the '
                            'attached state but does not exist in Nova; '
                            'ignoring it.', {'inst': instance_uuid})
                continue
            except Exception as error:
                LOG.warning('Could not get the power state of instance '
                            '%(inst)s from Nova: %(err)s',
                            {'inst': instance_uuid, 'err': error})
                return None
            # OS-EXT-STS:* is returned to every user; if an attribute is
            # missing the state is unknown, which is not shut off.
            state = (getattr(server, 'status', None),
                     getattr(server, 'OS-EXT-STS:task_state', '<unknown>'),
                     getattr(server, 'OS-EXT-STS:power_state', '<unknown>'))
            LOG.debug('Instance %(inst)s status %(status)s task_state '
                      '%(task)s power_state %(power)s',
                      {'inst': instance_uuid, 'status': state[0],
                       'task': state[1], 'power': state[2]})
            states[instance_uuid] = state
        return states or None

    @staticmethod
    def _all_shut_off(states) -> bool:
        """True only if every instance is SHUTOFF, idle and powered down.

        status SHUTOFF comes from vm_state in the Nova database;
        power_state is updated from the hypervisor, so both must agree.
        CRASHED is not accepted: qemu may still hold the file.

        :param states: result of _nova_instance_states
        """
        return bool(states) and all(
            status == 'SHUTOFF' and task_state is None
            and power_state == _NOVA_POWER_STATE_SHUTDOWN
            for status, task_state, power_state in states.values())

    @coordination.synchronized('{lock_key}')
    def _reconcile_size_before_attach(self, volume, path: str,
                                      file_format: str, lock_key) -> None:
        """Grow a volume file that is smaller than the volume size.

        This happens when Nova skipped or failed the guest-side resize of an
        online extend (for example a qcow2 volume on a shut-off instance).
        It also happens on the first attach of every encrypted volume, whose
        file Cinder creates small and which is handled as raw whatever its
        record says: growing it here (by file length) means Nova luksFormats
        a file of the volume size (see _volume_file_format).
        It is only safe while no other consumer has the file open, so it is
        skipped if the volume has any attachment in the attached state.

        It runs on a new attach only (attach, unshelve, cold migration).
        Starting or rebooting an instance does not call
        initialize_connection, and a live migration keeps the source
        attachment attached, so neither repairs the size.

        :param volume: volume reference
        :param path: local path of the volume file
        :param file_format: format to handle the file as ('raw' or 'qcow2')
        :param lock_key: coordination lock key
        """
        # Re-read under the lock: a concurrent attach may have fixed it.
        info = self._qemu_img_info(path, volume.name)
        actual = self._volume_file_size(path, file_format, info)
        if actual >= volume.size * units.Gi:
            return
        if any(attachment.attach_status == fields.VolumeAttachStatus.ATTACHED
               for attachment in volume.volume_attachment or []):
            LOG.warning('Volume %(vol)s file is %(actual)s bytes, smaller '
                        'than its size %(size)sG, but it is already '
                        'attached elsewhere; not resizing.',
                        {'vol': volume.id, 'actual': actual,
                         'size': volume.size})
            return
        LOG.warning('Volume %(vol)s file is %(actual)s bytes, smaller than '
                    'its size %(size)sG (an online extend Nova did not '
                    'apply, or an encrypted volume before its first '
                    'attach); growing it before attach.',
                    {'vol': volume.id, 'actual': actual,
                     'size': volume.size})
        self._grow_volume_file(volume, path, file_format, volume.size, info)
