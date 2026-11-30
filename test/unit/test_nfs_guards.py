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

"""Unit tests for the data-safety guards of the VMstore NFS driver (VME-49).

- delete_volume refuses while Cinder still has snapshots of the volume;
- before_volume_copy refuses a generic copy of a non-raw source, or one
  that changes encryption;
- migrate_volume checks the format capability only on VMstore destinations;
- a snapshot delete refused as busy names leftover clone directories;
- initialize_connection refuses a backup of a non-raw volume file.
"""

import os
import shutil
import tempfile
from unittest import mock

from cinder import context
from cinder import exception
from cinder.objects import fields
from cinder.tests.unit import utils as test_utils
from cinder.tests.unit.volume.drivers.vmstore import test_nfs
from cinder.volume.drivers.vmstore import api

SHARE = '192.168.1.1:/tintri/test_share'
OTHER = '192.168.1.2:/tintri/other_share'
# Length of the raw file of a 10 GiB volume.
TEN_GIB = 10 * 1024 ** 3


class VmstoreNfsDriverDeleteWithSnapshotsTestCase(test_nfs._ExtendTestBase):
    """delete_volume refuses while Cinder has snapshots of the volume.

    A cascade delete calls delete_snapshot for each snapshot, ignores a
    SnapshotIsBusy (Cinder sets that snapshot back to available) and then
    calls delete_volume. Deleting the volume left the snapshot available
    with no volume: it could be neither used nor deleted. The snapshots
    here are real records in the test database.
    """

    def setUp(self):
        super().setUp()
        self.ctxt = context.get_admin_context()
        self.mock_delete = self._patch_driver('_delete')
        self.driver.vmstore.snapshots.list.return_value = []

    def _volume_record(self, **kwargs):
        return test_utils.create_volume(
            self.ctxt, provider_location=SHARE, **kwargs)

    def test_remaining_snapshot_refuses_without_deleting_anything(self):
        volume = self._volume_record()
        snapshot = test_utils.create_snapshot(
            self.ctxt, volume.id, status=fields.SnapshotStatus.AVAILABLE)

        exc = self.assertRaises(exception.VolumeIsBusy,
                                self.driver.delete_volume, volume)

        self.assertIn(volume.id, str(exc))
        self.assertIn(snapshot.id, str(exc))
        self.mock_delete.assert_not_called()
        self.driver.vmstore.snapshots.list.assert_not_called()
        self.driver.vmstore.snapshots.delete.assert_not_called()

    def test_volume_of_a_non_admin_user_is_checked(self):
        """The snapshots are read as admin, whatever context the volume has."""
        user_ctxt = context.RequestContext('user-2', 'project-2')
        volume = test_utils.create_volume(user_ctxt,
                                          provider_location=SHARE)
        test_utils.create_snapshot(user_ctxt, volume.id)

        self.assertRaises(exception.VolumeIsBusy,
                          self.driver.delete_volume, volume)
        self.mock_delete.assert_not_called()

    def test_without_snapshots_deletes(self):
        volume = self._volume_record()

        self.driver.delete_volume(volume)

        self.driver.vmstore.snapshots.list.assert_called_once_with(
            {'contain': volume.name_id})
        self.mock_delete.assert_called_once_with(
            os.path.join('/mnt/share', volume.name))

    def test_deleted_snapshot_does_not_block(self):
        """Snapshots the cascade deleted are gone from the listing."""
        volume = self._volume_record()
        snapshot = test_utils.create_snapshot(self.ctxt, volume.id)
        snapshot.destroy()

        self.driver.delete_volume(volume)

        self.mock_delete.assert_called_once()

    def test_volume_in_error_without_snapshots_deletes(self):
        volume = self._volume_record(status='error')

        self.driver.delete_volume(volume)

        self.mock_delete.assert_called_once()

    def test_volume_in_error_without_provider_location_returns(self):
        volume = test_utils.create_volume(self.ctxt, status='error')

        self.driver.delete_volume(volume)

        self.mock_delete.assert_not_called()

    def test_temporary_volumes_of_cinder_are_deleted(self):
        """Migration, backup and generic revert temporary volumes.

        Cinder creates them with use_quota False and never snapshots them,
        so their deletes are unchanged.
        """
        source = self._volume_record()
        for kwargs in ({'migration_status': 'target:%s' % source.id},
                       {'display_name': 'backup-vol-%s' % source.id},
                       {'display_name': 'revert-vol'}):
            self.mock_delete.reset_mock()
            temp = self._volume_record(use_quota=False, **kwargs)

            self.driver.delete_volume(temp)

            self.mock_delete.assert_called_once_with(
                os.path.join('/mnt/share', temp.name))


class VmstoreNfsDriverBeforeVolumeCopyTestCase(test_nfs._ExtendTestBase):
    """before_volume_copy guards Cinder's generic migration copy.

    The copy writes volume.size bytes into a raw file the destination
    created: a qcow2 source is cut and recorded raw. When encryption
    changes, Cinder copies through os-brick's LUKS encryptor, which
    replaces the NFS file with a symlink. Volume types are real records in
    the test database, so Cinder's own encryption comparison runs.
    """

    LUKS = {'provider': 'luks', 'cipher': 'aes-xts-plain64',
            'key_size': 256, 'control_location': 'front-end'}

    def setUp(self):
        super().setUp()
        self.ctxt = context.get_admin_context()
        self.plain_type = self._type('plain')
        self.luks_type = self._type('luks', **self.LUKS)
        self.luks_512_type = self._type('luks-512',
                                        **dict(self.LUKS, key_size=512))
        self.mock_qemu_img_info.return_value = test_nfs._img_info('raw', 10)

    def _type(self, name, **encryption):
        vol_type = test_utils.create_volume_type(self.ctxt, self,
                                                 name='vme49-%s' % name)
        if encryption:
            test_utils.create_encryption(self.ctxt, vol_type.id, self,
                                         **encryption)
        return vol_type.id

    def _vol(self, vol_id, type_id, key=None):
        volume = self._volume(attachments=[])
        volume.update(id=vol_id, name='volume-%s' % vol_id,
                      volume_type_id=type_id, encryption_key_id=key)
        return volume

    def _copy(self, src, dest):
        return self.driver.before_volume_copy(self.ctxt, src, dest,
                                              remote='dest')

    def _assert_refused(self, src, dest, *words):
        exc = self.assertRaises(exception.VolumeMigrationFailed,
                                self._copy, src, dest)
        for word in (src['id'],) + words:
            self.assertIn(word, str(exc))
        self.driver._execute.assert_not_called()
        return exc

    def test_qcow2_source_is_refused(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('qcow2', 10)

        self._assert_refused(self._vol('src', self.plain_type),
                             self._vol('dst', self.plain_type), 'qcow2')

    def test_unreadable_source_is_refused(self):
        self.mock_qemu_img_info.side_effect = OSError('stale file handle')

        self._assert_refused(self._vol('src', self.plain_type),
                             self._vol('dst', self.plain_type))

    def test_raw_source_is_allowed(self):
        self.assertIsNone(self._copy(self._vol('src', self.plain_type),
                                     self._vol('dst', self.plain_type)))

    def test_guest_written_qcow2_header_on_raw_volume_is_allowed(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('qcow2', 1)
        self.mock_recorded_format.return_value = 'raw'

        self.assertIsNone(self._copy(self._vol('src', self.plain_type),
                                     self._vol('dst', self.plain_type)))

    def test_encrypted_to_unencrypted_is_refused(self):
        self._assert_refused(self._vol('src', self.luks_type, 'key-1'),
                             self._vol('dst', self.plain_type),
                             'encryption')

    def test_unencrypted_to_encrypted_is_refused(self):
        self._assert_refused(self._vol('src', self.plain_type),
                             self._vol('dst', self.luks_type, 'key-2'),
                             'encryption')

    def test_encrypted_to_other_encryption_is_refused(self):
        """Cinder re-encrypts through dm-crypt: a new key, a new cipher."""
        self._assert_refused(self._vol('src', self.luks_type, 'key-1'),
                             self._vol('dst', self.luks_512_type, 'key-2'),
                             'encryption')

    def test_encrypted_to_encrypted_same_type_is_allowed(self):
        """Same encryption: Cinder copies the LUKS bytes, no encryptor.

        _copy_volume_data attaches the encryptor only when
        volume_types_encryption_changed; otherwise it is a byte copy of a
        raw LUKS file under the same key, which keeps the data.
        """
        self.assertIsNone(self._copy(
            self._vol('src', self.luks_type, 'key-1'),
            self._vol('dst', self.luks_type, 'key-1')))

    def test_never_attached_encrypted_source_is_allowed(self):
        """Cinder's small qcow2 placeholder is handled as raw (VME-48)."""
        self.mock_qemu_img_info.return_value = test_nfs._img_info('qcow2', 1)
        self.mock_recorded_format.return_value = 'qcow2'

        self.assertIsNone(self._copy(
            self._vol('src', self.luks_type, 'key-1'),
            self._vol('dst', self.luks_type, 'key-1')))


class VmstoreNfsDriverMigrateDestinationTestCase(test_nfs._ExtendTestBase):
    """migrate_volume checks the format capability on VMstore only.

    Other drivers never report vmstore_qcow2_volumes, so a raw volume was
    refused on its way to Ceph or LVM. Cinder's generic copy, guarded by
    before_volume_copy, is right for them.
    """

    def _migrate(self, capabilities, pool=OTHER):
        host = {'host': 'host-b@backend-b#%s' % pool,
                'capabilities': capabilities}
        return self.driver.migrate_volume(
            mock.sentinel.ctxt, self._volume(attachments=[]), host)

    def test_raw_to_ceph_uses_generic_copy(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('raw', 10)

        self.assertEqual((False, None), self._migrate(
            {'vendor_name': 'Open Source', 'storage_protocol': 'ceph',
             'driver_version': '1.3.0'}, pool='cinder-volumes'))

    def test_raw_to_lvm_uses_generic_copy(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('raw', 10)

        self.assertEqual((False, None), self._migrate(
            {'vendor_name': 'Open Source', 'storage_protocol': 'iSCSI'},
            pool='lvm'))

    def test_qcow2_to_ceph_is_still_refused(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('qcow2', 10)

        self.assertRaises(exception.VolumeMigrationFailed, self._migrate,
                          {'vendor_name': 'Open Source',
                           'storage_protocol': 'ceph'})

    def test_vmstore_without_the_capability_is_refused(self):
        """A VMstore driver before 3.0.12 may create qcow2 volumes."""
        self.mock_qemu_img_info.return_value = test_nfs._img_info('raw', 10)

        self.assertRaises(exception.VolumeMigrationFailed, self._migrate,
                          {'vendor_name': self.driver.vendor_name})

    def test_vmstore_with_the_capability_false_uses_generic_copy(self):
        self.mock_qemu_img_info.return_value = test_nfs._img_info('raw', 10)

        self.assertEqual((False, None), self._migrate(
            {'vendor_name': self.driver.vendor_name,
             'vmstore_qcow2_volumes': False}))


class VmstoreNfsDriverLeftoverCloneDirTestCase(test_nfs._ExtendTestBase):
    """A busy snapshot delete names leftover temporary clone directories.

    Drivers before 3.0.12 left <share>/<snapshot name>-vol-<volume id>/
    when a create from the snapshot failed. VMstore counts it as a clone
    and refuses every delete of the snapshot (ERR-API-3107).
    """

    def setUp(self):
        super().setUp()
        self.mount_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.mount_dir)
        self._patch_driver('_get_mount_point_for_share',
                           return_value=self.mount_dir)
        self.driver.vmstore.snapshots.list.return_value = [
            {'description': 'snapshot-1', 'uuid': {'uuid': 'array-uuid-1'}}]
        self.driver.vmstore.snapshots.delete.side_effect = (
            api.VmstoreException(
                code='ERR-API-3107',
                message='Cannot delete the shared snapshot because its live '
                        'VM is still present'))

    @staticmethod
    def _snapshot():
        snapshot = mock.Mock(id='snap-id-1', provider_id=None)
        snapshot.__getitem__ = lambda s, key: {'name': 'snapshot-1'}[key]
        return snapshot

    def _mkdir(self, name):
        path = os.path.join(self.mount_dir, name)
        os.mkdir(path)
        return path

    def _touch(self, name):
        with open(os.path.join(self.mount_dir, name), 'w'):
            pass

    def _busy_message_without_hint(self):
        """The busy message the delete raises before any hint is added."""
        exc = self.assertRaises(exception.SnapshotIsBusy,
                                self.driver._delete_snapshot_locked,
                                self._snapshot(), 'lock')
        return str(exc)

    def test_busy_delete_names_the_leftover_directory(self):
        leftover = self._mkdir('snapshot-1-vol-volume-9')
        # Not this snapshot's, not a 3.0.9 create-from-snapshot directory,
        # or not a directory.
        self._mkdir('snapshot-10-vol-volume-8')
        self._mkdir('clone-volume-1-volume-2')
        self._touch('snapshot-1-vol-notadir')
        self._touch('volume-1')
        plain = self._busy_message_without_hint()

        with mock.patch.object(test_nfs.vmstore_nfs, 'LOG') as mock_log:
            exc = self.assertRaises(exception.SnapshotIsBusy,
                                    self.driver.delete_snapshot,
                                    self._snapshot())

        message = str(exc)
        self.assertIn(leftover, message)
        self.assertIn(plain.rstrip('.'), message)
        self.assertIn('remove it once no volume uses it', message)
        for other in ('snapshot-10-vol', 'clone-volume', 'notadir'):
            self.assertNotIn(other, message)
        self.assertIn(leftover, str(mock_log.warning.call_args_list))
        # Reported, never removed.
        self.assertTrue(os.path.isdir(leftover))

    def test_busy_delete_names_every_leftover_directory(self):
        first = self._mkdir('snapshot-1-vol-volume-8')
        second = self._mkdir('snapshot-1-vol-volume-9')

        exc = self.assertRaises(exception.SnapshotIsBusy,
                                self.driver.delete_snapshot,
                                self._snapshot())

        self.assertIn('%s, %s' % (first, second), str(exc))
        self.assertIn('remove them once no volume uses them', str(exc))

    def test_busy_delete_without_leftover_is_unchanged(self):
        self._mkdir('clone-volume-1-volume-2')
        busy = exception.SnapshotIsBusy(snapshot_name='snapshot-1')

        with mock.patch.object(self.driver, '_delete_snapshot_locked',
                               side_effect=busy):
            exc = self.assertRaises(exception.SnapshotIsBusy,
                                    self.driver.delete_snapshot,
                                    self._snapshot())

        self.assertIs(busy, exc)

    def test_busy_delete_message_unchanged_end_to_end(self):
        plain = self._busy_message_without_hint()

        exc = self.assertRaises(exception.SnapshotIsBusy,
                                self.driver.delete_snapshot,
                                self._snapshot())

        self.assertEqual(plain, str(exc))

    def test_unreadable_share_keeps_the_busy_error(self):
        self._patch_driver('_get_mount_point_for_share',
                           return_value=os.path.join(self.mount_dir, 'gone'))
        plain = self._busy_message_without_hint()

        exc = self.assertRaises(exception.SnapshotIsBusy,
                                self.driver.delete_snapshot,
                                self._snapshot())

        self.assertEqual(plain, str(exc))

    def test_other_errors_do_not_list_the_share(self):
        self.driver.vmstore.snapshots.delete.side_effect = (
            api.VmstoreException(code='ERR-API-9999', message='Internal'))
        self._mkdir('snapshot-1-vol-volume-9')

        with mock.patch.object(test_nfs.vmstore_nfs.os, 'scandir') as scan:
            self.assertRaises(api.VmstoreException,
                              self.driver.delete_snapshot, self._snapshot())

        scan.assert_not_called()

    def test_deleted_snapshot_does_not_list_the_share(self):
        self.driver.vmstore.snapshots.delete.side_effect = None

        with mock.patch.object(test_nfs.vmstore_nfs.os, 'scandir') as scan:
            self.driver.delete_snapshot(self._snapshot())

        scan.assert_not_called()


class VmstoreNfsDriverBackupFormatTestCase(test_nfs._ExtendTestBase):
    """A backup of a non-raw volume file is refused.

    Cinder's backup service attaches the volume, or a temporary clone of
    it, with initialize_connection while its status is backing-up, and
    copies the file's bytes. A qcow2 file restored that way gives a volume
    recorded raw over a qcow2 container.
    """

    def setUp(self):
        super().setUp()
        self._patch_driver('_get_share_path', return_value=SHARE)
        self.mock_raw_file_size.return_value = TEN_GIB

    def _connect(self, status, file_format, **kwargs):
        self.mock_qemu_img_info.return_value = test_nfs._img_info(
            file_format, 10)
        volume = self._volume(attachments=[])
        volume.update(status=status, **kwargs)
        return self.driver.initialize_connection(volume, {'host': 'backup'})

    def test_qcow2_backup_is_refused(self):
        exc = self.assertRaises(exception.InvalidVolume, self._connect,
                                fields.VolumeStatus.BACKING_UP, 'qcow2')

        self.assertIn('vol-1', str(exc))
        self.assertIn('qcow2', str(exc))
        self.mock_resize_image.assert_not_called()
        self.driver._execute.assert_not_called()

    def test_raw_backup_is_allowed(self):
        info = self._connect(fields.VolumeStatus.BACKING_UP, 'raw')

        self.assertEqual('raw', info['data']['format'])

    def test_raw_volume_with_guest_qcow2_header_backup_is_allowed(self):
        self.mock_recorded_format.return_value = 'raw'

        info = self._connect(fields.VolumeStatus.BACKING_UP, 'qcow2')

        self.assertEqual('raw', info['data']['format'])

    def test_encrypted_backup_is_allowed(self):
        """Encrypted volume files are handled as raw (VME-48)."""
        info = self._connect(fields.VolumeStatus.BACKING_UP, 'qcow2',
                             encryption_key_id='key-1')

        self.assertEqual('raw', info['data']['format'])

    def test_qcow2_attach_by_nova_is_unchanged(self):
        for status in (fields.VolumeStatus.RESERVED,
                       fields.VolumeStatus.ATTACHING,
                       fields.VolumeStatus.IN_USE,
                       fields.VolumeStatus.RESTORING_BACKUP):
            info = self._connect(status, 'qcow2')

            self.assertEqual('qcow2', info['data']['format'], status)
