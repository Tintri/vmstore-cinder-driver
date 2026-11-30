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

"""Unit tests for VMstore NFS driver."""

import os
import shutil
import tempfile
from unittest import mock

from castellan.common import exception as castellan_exception
from castellan import key_manager
from oslo_concurrency import processutils
from oslo_utils import fixture as utils_fixture
from oslo_utils import units
import requests
import urllib3

from cinder import context
from cinder import exception
from cinder.tests.unit import test
from cinder.tests.unit.volume.drivers.vmstore import set_vmstore_overrides
from cinder.tests.unit.volume.drivers.vmstore import FILESYSTEM_NOT_RUNNING_ERROR
from cinder.tests.unit.volume.drivers.vmstore import SHARED_WITH_LIVE_FILE_ERROR
from cinder.volume.drivers.vmstore import api
from cinder.volume.drivers.vmstore import nfs as vmstore_nfs
from cinder.volume.drivers.vmstore import options as vmstore_options


VMSTORE_CONFIG = {
    'nas_host': '192.168.1.1',
    'nas_share_path': '/tintri/test_share',
    'vmstore_rest_address': '192.168.1.1',
    'vmstore_rest_port': 443,
    'vmstore_rest_protocol': 'https',
    'vmstore_user': 'admin',
    'vmstore_password': 'secret',
    'vmstore_refresh_openstack_region': 'RegionOne',
    'vmstore_mount_point_base': '/mnt/vmstore',
    'vmstore_sparsed_volumes': True,
    'vmstore_qcow2_volumes': False,
}

# Capacity tuple returned by _get_capacity_info mock:
# (total_size_bytes, available_bytes, provisioned_bytes)
_FAKE_CAPACITY = (100.0 * units.Gi, 50.0 * units.Gi, 10.0 * units.Gi)


class VmstoreNfsDriverTestCase(test.TestCase):
    """Test cases for VmstoreNfsDriver class."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreNfsDriverTestCase, self).setUp()
        self.context = context.get_admin_context()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None
        self.configuration.volume_dd_blocksize = '1M'
        self.configuration.nas_secure_file_operations = 'auto'
        self.configuration.nas_secure_file_permissions = 'auto'
        self.configuration.nas_mount_options = None
        self.configuration.nfs_mount_attempts = 1

        def safe_get_side_effect(key):
            config_map = {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'nas_mount_options': None,
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
                'volume_backend_name': 'vmstore',
            }
            return config_map.get(key)

        self.configuration.safe_get = mock.Mock(
            side_effect=safe_get_side_effect)

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def _get_driver(self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Create and return a driver instance."""
        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver._mounted_shares = ['192.168.1.1:/tintri/test_share']
        driver.shares = {'192.168.1.1:/tintri/test_share': None}
        driver.mount_point_base = '/mnt/vmstore'
        driver.nas_path = '/tintri/test_share'
        return driver

    def test_driver_version(self):
        """Test driver version is defined and non-empty."""
        self.assertIsNotNone(vmstore_nfs.VmstoreNfsDriver.VERSION)
        self.assertGreater(len(vmstore_nfs.VmstoreNfsDriver.VERSION), 0)

    def test_ci_wiki_name(self):
        """Test CI wiki name is defined."""
        self.assertEqual(
            'Vmstore_CI', vmstore_nfs.VmstoreNfsDriver.CI_WIKI_NAME)

    def test_get_driver_options(self):
        """Test get_driver_options returns options list."""
        options = vmstore_nfs.VmstoreNfsDriver.get_driver_options()
        self.assertIsInstance(options, list)
        self.assertTrue(len(options) > 0)

    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_get_mount_point_for_share',
                       return_value='/tmp/vmstore-test-nonexistent')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_get_provisioned_capacity',
                       return_value=10.0)
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_get_capacity_info',
                       return_value=_FAKE_CAPACITY)
    @mock.patch('cinder.objects.VolumeList.get_all_by_host')
    def test_backend_name(self, mock_get_volumes, mock_capacity,
                          mock_provisioned, mock_mnt):
        """Test backend name generation and stats structure."""
        mock_get_volumes.return_value = []
        driver = self._get_driver()
        driver._update_volume_stats()
        self.assertIsNotNone(driver._stats)
        self.assertIn('pools', driver._stats)
        self.assertEqual('vmstore', driver._stats['volume_backend_name'])

    def test_local_volume_dir_md5(self):
        """Test _local_volume_dir returns a path under the mount point base."""
        driver = self._get_driver()
        volume = mock.Mock()
        volume.provider_location = '192.168.1.1:/tintri/test_share'

        # get_mount_point is provided by os_brick.RemoteFsClient (mocked here).
        # Return a realistic path so we can verify _local_volume_dir delegates
        # correctly: the basename should be a 32-character MD5 hex digest.
        fake_hash = 'a' * 32
        driver._remotefsclient.get_mount_point.return_value = (
            '/mnt/vmstore/' + fake_hash)

        vol_dir = driver._local_volume_dir(volume)
        self.assertTrue(vol_dir.startswith('/mnt/vmstore/'))
        hash_part = os.path.basename(vol_dir)
        self.assertEqual(32, len(hash_part))

    def test_load_shares_uses_nas_mount_options_not_global_nfs_options(self):
        """Per-share options must not duplicate global RemoteFsClient options."""
        driver = self._get_driver()

        driver._load_shares()

        self.assertEqual(
            {'192.168.1.1:/tintri/test_share': None},
            driver.shares)

    def test_ensure_share_mounted_does_not_pass_duplicate_mount_flags(self):
        """The mount call should rely on global options when no NAS override exists."""
        driver = self._get_driver()
        driver._remotefsclient.mount = mock.Mock()

        driver._load_shares()
        driver._ensure_share_mounted('192.168.1.1:/tintri/test_share')

        driver._remotefsclient.mount.assert_called_once_with(
            '192.168.1.1:/tintri/test_share', [])


class VmstoreNfsDriverQcow2DeprecationTestCase(test.TestCase):
    """vmstore_qcow2_volumes is deprecated (VME-33) and ignored (VME-37).

    From 3.0.12 (rc2) every new empty volume is a raw file recorded raw,
    whatever the option says, and a backend with the option True says once
    that it is ignored. Existing qcow2 volumes (hybrid backends) keep their
    per-volume handling, covered by the extend, attach, migrate and revert
    test cases below.
    """

    PATH = '/mnt/vmstore/share/volume-1'

    def setUp(self):
        set_vmstore_overrides()
        super().setUp()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.vmstore_rest_retry_count = 1
        self.configuration.safe_get = mock.Mock(return_value=None)

    def _driver(self):
        with mock.patch('os_brick.remotefs.remotefs.RemoteFsClient'), \
                mock.patch.object(vmstore_nfs.VmstoreNfsDriver,
                                  '_check_snapshot_support'):
            return vmstore_nfs.VmstoreNfsDriver(
                configuration=self.configuration)

    def test_option_is_deprecated_for_removal(self):
        opt = [o for o in vmstore_options.VMSTORE_NFS_OPTS
               if o.name == 'vmstore_qcow2_volumes'][0]
        self.assertTrue(opt.deprecated_for_removal)
        self.assertIn('raw', opt.deprecated_reason)
        self.assertFalse(opt.default)

    @staticmethod
    def _setup(driver):
        with mock.patch.object(driver, '_validate_required_options'), \
                mock.patch.object(driver, '_do_setup', return_value=True), \
                mock.patch.object(driver, '_ensure_shares_mounted'):
            driver.do_setup(mock.sentinel.ctxt)

    @staticmethod
    def _new_volume(encryption_key_id=None):
        volume = mock.MagicMock(size=1, admin_metadata={},
                                encryption_key_id=encryption_key_id)
        volume.name = 'volume-1'
        return volume

    def _create(self, driver, volume, create=None):
        """Run a create with the file helpers mocked; return their calls.

        :param create: the driver method to call, _do_create_volume if None
        :returns: a mock whose mock_calls list the file helper calls in
                  order (qcow2, sparse, regular, perms)
        """
        files = mock.Mock()
        with mock.patch.object(driver, 'local_path', return_value=self.PATH), \
                mock.patch.object(driver, '_create_qcow2_file',
                                  new=files.qcow2), \
                mock.patch.object(driver, '_create_sparsed_file',
                                  new=files.sparse), \
                mock.patch.object(driver, '_create_regular_file',
                                  new=files.regular), \
                mock.patch.object(driver, '_set_rw_permissions',
                                  new=files.perms):
            (create or driver._do_create_volume)(volume)
        return files

    @staticmethod
    def _qcow2_option_warnings(mock_log):
        return [c[0][0] for c in mock_log.warning.call_args_list
                if 'vmstore_qcow2_volumes' in c[0][0]]

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_setup_warns_when_qcow2_volumes_enabled(self, mock_log):
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()
        self._setup(driver)

        warnings = [c[0][0] for c in mock_log.warning.call_args_list]
        self.assertEqual(1, len(warnings))
        self.assertIn('vmstore_qcow2_volumes', warnings[0])
        self.assertIn('deprecated', warnings[0])
        self.assertIn('ignored', warnings[0])

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_setup_does_not_warn_when_qcow2_volumes_disabled(self, mock_log):
        self.configuration.vmstore_qcow2_volumes = False
        driver = self._driver()
        self._setup(driver)

        mock_log.warning.assert_not_called()

    def test_option_true_creates_raw_file_recorded_raw(self):
        """VME-37 acceptance: the option no longer makes a qcow2 file."""
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()
        volume = self._new_volume()

        files = self._create(driver, volume)

        # Cinder's raw branch: sparse file (vmstore_sparsed_volumes), then
        # permissions, then the record saved as admin.
        self.assertEqual([mock.call.sparse(self.PATH, 1),
                          mock.call.perms(self.PATH)], files.mock_calls)
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)
        volume.obj_as_admin.assert_called_once_with()
        volume.save.assert_called_once_with()
        self.assertEqual('raw', driver.format)

    def test_option_true_without_sparse_creates_regular_raw_file(self):
        self.configuration.vmstore_qcow2_volumes = True
        self.configuration.vmstore_sparsed_volumes = False
        driver = self._driver()
        volume = self._new_volume()

        files = self._create(driver, volume)

        self.assertEqual([mock.call.regular(self.PATH, 1),
                          mock.call.perms(self.PATH)], files.mock_calls)
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)
        volume.save.assert_called_once_with()

    def test_option_false_creates_the_same_raw_file(self):
        self.configuration.vmstore_qcow2_volumes = False
        driver = self._driver()
        volume = self._new_volume()

        files = self._create(driver, volume)

        self.assertEqual([mock.call.sparse(self.PATH, 1),
                          mock.call.perms(self.PATH)], files.mock_calls)
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)

    def test_create_volume_with_option_true_records_raw(self):
        """create_volume is the only caller of _do_create_volume."""
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()
        volume = self._new_volume()
        share = '192.168.1.1:/tintri/test_share'

        with mock.patch.object(driver, '_ensure_shares_mounted'), \
                mock.patch.object(driver, '_get_share_path',
                                  return_value=share), \
                mock.patch.object(driver, 'refresh_hypervisor') as refresh:
            files = self._create(driver, volume, driver.create_volume)

        self.assertEqual([mock.call.sparse(self.PATH, 1),
                          mock.call.perms(self.PATH)], files.mock_calls)
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)
        refresh.assert_called_once_with(volume)

    def test_format_state_never_becomes_qcow2(self):
        """self.format is shared by every volume of the backend.

        Cinder's create sets it to 'qcow2' for good after the first qcow2
        file, so later records (encrypted volumes too) said qcow2.
        """
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()

        for _ in range(3):
            volume = self._new_volume()
            files = self._create(driver, volume)
            files.qcow2.assert_not_called()
            self.assertEqual('raw', volume.admin_metadata['format'])
            self.assertEqual('raw', driver.format)

    @mock.patch.object(vmstore_nfs.nfs.NfsDriver, '_do_create_volume')
    def test_encrypted_volume_keeps_cinder_create(self, parent_create):
        """Cinder's encrypted branch never read the option; it is unchanged."""
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()
        volume = self._new_volume(encryption_key_id='key-1')

        files = self._create(driver, volume)

        parent_create.assert_called_once_with(volume)
        self.assertEqual([], files.mock_calls)
        self.assertEqual('raw', driver.format)

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_ignored_warning_logged_once_per_backend(self, mock_log):
        self.configuration.vmstore_qcow2_volumes = True
        backends = [self._driver(), self._driver()]

        for driver in backends:
            self._setup(driver)
            for _ in range(3):
                self._create(driver, self._new_volume())

        warnings = self._qcow2_option_warnings(mock_log)
        self.assertEqual(2, len(warnings))
        for warning in warnings:
            self.assertIn('ignored', warning)
            self.assertIn('raw', warning)

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_create_path_warns_once_without_setup(self, mock_log):
        self.configuration.vmstore_qcow2_volumes = True
        driver = self._driver()

        for _ in range(3):
            self._create(driver, self._new_volume())

        self.assertEqual(1, len(self._qcow2_option_warnings(mock_log)))

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_create_does_not_warn_with_option_false(self, mock_log):
        self.configuration.vmstore_qcow2_volumes = False
        driver = self._driver()

        self._create(driver, self._new_volume())

        self.assertEqual([], self._qcow2_option_warnings(mock_log))


class VmstoreNfsDriverDeleteVolumeTestCase(test.TestCase):
    """Test cases for delete_volume functionality."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreNfsDriverDeleteVolumeTestCase, self).setUp()
        self.context = context.get_admin_context()

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_ensure_shares_mounted')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def test_delete_volume_no_provider_location(
            self, mock_do_setup, mock_check_snapshot,
            mock_ensure_shares, mock_remotefs):
        """Test delete_volume with no provider_location returns gracefully."""
        configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(configuration, key, value)
        configuration.reserved_percentage = 0
        configuration.max_over_subscription_ratio = 1.0
        configuration.nfs_sparsed_volumes = True
        configuration.nfs_mount_point_base = '/mnt/vmstore'

        def safe_get_side_effect(key):
            config_map = {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
            }
            return config_map.get(key)

        configuration.safe_get = mock.Mock(side_effect=safe_get_side_effect)

        driver = vmstore_nfs.VmstoreNfsDriver(configuration=configuration)
        driver.vmstore = mock.Mock()

        volume = mock.Mock()
        volume.provider_location = None
        volume.name = 'test_volume'
        volume.id = 'test-id'

        driver.delete_volume(volume)


class VmstoreNfsDriverSnapshotTestCase(test.TestCase):
    """Test cases for snapshot functionality."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreNfsDriverSnapshotTestCase, self).setUp()
        self.context = context.get_admin_context()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None

        def safe_get_side_effect(key):
            config_map = {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
            }
            return config_map.get(key)

        self.configuration.safe_get = mock.Mock(
            side_effect=safe_get_side_effect)

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def test_delete_snapshot_not_found(
            self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Test delete_snapshot when snapshot not found returns gracefully."""
        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver.vmstore.snapshots.list.return_value = []

        snapshot = mock.Mock()
        snapshot.__getitem__ = lambda s, key: {
            'name': 'non_existent_snapshot',
            'volume_id': 'test-volume-id'
        }[key]

        driver.delete_snapshot(snapshot)

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def test_delete_snapshot_vm_present_raises_snapshot_is_busy(
            self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Clones still use the snapshot: refuse, do not report deleted.

        Reporting success left the VMstore snapshot on the array for good
        (lab, driver 3.0.9: still there after the clone and the parent
        volume were deleted). SnapshotIsBusy makes Cinder keep the snapshot
        available and tell the user to delete the dependent volumes first.
        """
        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver.vmstore.snapshots.list.return_value = [
            {'description': 'test_snapshot', 'uuid': {'uuid': 'snap-uuid'}}
        ]
        error = api.VmstoreException('VM is still present')
        driver.vmstore.snapshots.delete.side_effect = error

        snapshot = mock.Mock()
        snapshot.provider_id = None
        snapshot.__getitem__ = lambda s, key: {
            'name': 'test_snapshot',
            'volume_id': 'test-volume-id'
        }[key]

        self.assertRaises(exception.SnapshotIsBusy,
                          driver.delete_snapshot, snapshot)

    # VME-34: snapshot delete NotFound handling and provider_id

    def _driver(self):
        with mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup'), \
                mock.patch.object(vmstore_nfs.VmstoreNfsDriver,
                                  '_check_snapshot_support'), \
                mock.patch('os_brick.remotefs.remotefs.RemoteFsClient'):
            driver = vmstore_nfs.VmstoreNfsDriver(
                configuration=self.configuration)
        driver.vmstore = mock.Mock()
        return driver

    @staticmethod
    def _snapshot(name='snapshot-1', provider_id=None):
        snapshot = mock.Mock()
        snapshot.id = 'snap-id-1'
        snapshot.provider_id = provider_id
        snapshot.__getitem__ = lambda s, key: {'name': name}[key]
        return snapshot

    @staticmethod
    def _listed(name='snapshot-1', uuid='array-uuid-1'):
        return [{'description': name, 'uuid': {'uuid': uuid}}]

    def test_delete_snapshot_found_by_name(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = self._listed()

        driver.delete_snapshot(self._snapshot())

        driver.vmstore.snapshots.list.assert_called_once_with(
            {'contain': 'snapshot-1'})
        driver.vmstore.snapshots.delete.assert_called_once_with(
            'array-uuid-1', missing_ok=False)

    def test_delete_snapshot_uses_provider_id(self):
        driver = self._driver()

        driver.delete_snapshot(self._snapshot(provider_id='array-uuid-9'))

        driver.vmstore.snapshots.list.assert_not_called()
        driver.vmstore.snapshots.delete.assert_called_once_with(
            'array-uuid-9', missing_ok=False)

    def test_delete_snapshot_not_found_on_delete_and_gone_succeeds(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.side_effect = [self._listed(), []]
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            code='RESOURCE_NOT_FOUND', message='Snapshot not found')

        driver.delete_snapshot(self._snapshot())

        self.assertEqual(2, driver.vmstore.snapshots.list.call_count)

    def test_delete_snapshot_provider_id_not_found_and_gone_succeeds(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = []
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            code='RESOURCE_NOT_FOUND', message='Snapshot not found')

        driver.delete_snapshot(self._snapshot(provider_id='array-uuid-9'))

        driver.vmstore.snapshots.list.assert_called_once_with(
            {'contain': 'snapshot-1'})

    def test_delete_snapshot_not_found_but_still_listed_raises(self):
        """Never report success while the array snapshot still exists."""
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = self._listed()
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            code='RESOURCE_NOT_FOUND', message='VM does not exist')

        exc = self.assertRaises(api.VmstoreException,
                                driver.delete_snapshot, self._snapshot())

        self.assertIn('snapshot-1', str(exc))
        self.assertIn('array-uuid-1', str(exc))
        self.assertIn('VM does not exist', str(exc))

    def test_delete_snapshot_other_error_raises_with_context(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = self._listed()
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            code='ERR-API-9999', message='Internal error')

        exc = self.assertRaises(api.VmstoreException,
                                driver.delete_snapshot, self._snapshot())

        self.assertEqual('ERR-API-9999', exc.code)
        self.assertIn('snapshot-1', str(exc))
        self.assertIn('array-uuid-1', str(exc))
        self.assertIn('Internal error', str(exc))

    def test_delete_snapshot_shared_snapshot_raises_snapshot_is_busy(self):
        """ERR-API-3107: clones or a clone directory still use it."""
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = self._listed()
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            code='ERR-API-3107',
            message='Cannot delete the shared snapshot because it has '
                    'younger or older siblings')

        exc = self.assertRaises(exception.SnapshotIsBusy,
                                driver.delete_snapshot, self._snapshot())

        self.assertIn('snapshot-1', str(exc))
        driver.vmstore.snapshots.delete.assert_called_once()

    # VME-48: filesystem error 27035 (a live file still shares the
    # snapshot) clears once that file is deleted. VMstore sends it as
    # ERR-API-3107 with "its live VM is still present" in causeDetails.

    def test_delete_snapshot_shared_with_live_file_is_busy_then_deleted(self):
        driver = self._driver()
        driver.vmstore.snapshots.delete.side_effect = [
            api.VmstoreException(SHARED_WITH_LIVE_FILE_ERROR), None]
        snapshot = self._snapshot(provider_id='array-uuid-1')

        self.assertRaises(exception.SnapshotIsBusy,
                          driver.delete_snapshot, snapshot)
        # Once the live file is gone, the next delete removes it.
        driver.delete_snapshot(snapshot)

        self.assertEqual(
            [mock.call('array-uuid-1', missing_ok=False)] * 2,
            driver.vmstore.snapshots.delete.call_args_list)
        driver.vmstore.snapshots.list.assert_not_called()

    def test_delete_snapshot_live_file_reason_without_code_is_busy(self):
        """The 27035 reason alone is enough, whatever the code."""
        driver = self._driver()
        body = {key: value for key, value in
                SHARED_WITH_LIVE_FILE_ERROR.items() if key != 'code'}
        error = api.VmstoreException(body)
        self.assertNotEqual('ERR-API-3107', error.code)
        driver.vmstore.snapshots.delete.side_effect = error

        self.assertRaises(exception.SnapshotIsBusy, driver.delete_snapshot,
                          self._snapshot(provider_id='array-uuid-1'))

        driver.vmstore.snapshots.delete.assert_called_once()

    def test_delete_volume_snapshots_goes_on_when_shared_with_live_file(self):
        """delete_volume's snapshot cleanup logs 27035 and goes on."""
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = [
            {'vmName': 'volume-id-1', 'uuid': {'uuid': 'array-uuid-1'}},
            {'vmName': 'volume-id-1', 'uuid': {'uuid': 'array-uuid-2'}},
        ]
        driver.vmstore.snapshots.delete.side_effect = [
            api.VmstoreException(SHARED_WITH_LIVE_FILE_ERROR), None]
        volume = mock.Mock()
        volume.name_id = 'volume-id-1'

        with mock.patch.object(vmstore_nfs, 'LOG') as log:
            driver._delete_volume_snapshots(volume)

        driver.vmstore.snapshots.delete.assert_has_calls(
            [mock.call('array-uuid-1'), mock.call('array-uuid-2')])
        self.assertEqual(
            ['Could not delete VMstore snapshot array-uuid-1 of volume '
             'volume-id-1 (Cannot delete the shared snapshot because its live '
             'VM is still present); deleting the volume anyway, the snapshot '
             'stays on VMstore.'],
            self._warnings(log))

    # VME-48: the busy message and the related log lines quote VMstore's
    # reason, whatever it is, not only "delete the volumes first".

    @staticmethod
    def _warnings(log):
        """The text of each LOG.warning call."""
        return [call.args[0] % call.args[1] if len(call.args) > 1
                else call.args[0] for call in log.warning.call_args_list]

    def _busy_message(self, answer):
        driver = self._driver()
        driver.vmstore.snapshots.delete.side_effect = (
            api.VmstoreException(answer))
        with mock.patch.object(vmstore_nfs, 'LOG') as log:
            exc = self.assertRaises(
                exception.SnapshotIsBusy, driver.delete_snapshot,
                self._snapshot(provider_id='array-uuid-1'))
        # The same text goes to the log and to the exception.
        self.assertEqual([str(exc)], self._warnings(log))
        driver.vmstore.snapshots.delete.assert_called_once()
        return str(exc)

    def test_delete_snapshot_busy_message_quotes_shared_snapshot_reason(self):
        self.assertEqual(
            'VMstore refused to delete snapshot array-uuid-1 for Cinder '
            'snapshot snapshot-1 (Cannot delete the shared snapshot because '
            'its live VM is still present). If volumes were created from '
            'this snapshot, delete them first; otherwise retry the delete '
            'later.',
            self._busy_message(SHARED_WITH_LIVE_FILE_ERROR))

    def test_delete_snapshot_busy_message_quotes_transient_reason(self):
        msg = self._busy_message(FILESYSTEM_NOT_RUNNING_ERROR)
        self.assertIn('snapshot array-uuid-1 for Cinder snapshot snapshot-1 '
                      '(Filesystem is not running. Please retry).', msg)
        self.assertIn('otherwise retry the delete later', msg)

    def test_delete_volume_snapshots_log_quotes_transient_reason(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = [
            {'vmName': 'volume-id-1', 'uuid': {'uuid': 'array-uuid-1'}}]
        driver.vmstore.snapshots.delete.side_effect = api.VmstoreException(
            FILESYSTEM_NOT_RUNNING_ERROR)
        volume = mock.Mock()
        volume.name_id = 'volume-id-1'

        with mock.patch.object(vmstore_nfs, 'LOG') as log:
            driver._delete_volume_snapshots(volume)

        self.assertEqual(
            ['Could not delete VMstore snapshot array-uuid-1 of volume '
             'volume-id-1 (Filesystem is not running. Please retry); '
             'deleting the volume anyway, the snapshot stays on VMstore.'],
            self._warnings(log))

    def test_delete_volume_deletes_file_when_sweep_cannot_connect(self):
        """VME-49: a connection error in the snapshot sweep is logged.

        The REST client let the requests exception out, past the sweep's
        VmstoreException handlers, so the volume went to error_deleting
        and its file stayed. 3.0.9 logged it and deleted the file.
        """
        driver = self._driver()
        conf = self.configuration
        conf.vmstore_rest_retry_count = 1
        conf.vmstore_refresh_retry_count = 1
        conf.vmstore_rest_backoff_factor = 0
        conf.vmstore_rest_connect_timeout = 30
        conf.vmstore_rest_read_timeout = 300
        conf.driver_ssl_cert_verify = False
        conf.driver_ssl_cert_path = None
        with mock.patch('requests.Session'):
            driver.vmstore = api.VmstoreProxy('nfs', 'b', conf)
        driver.vmstore.update_host = mock.Mock()
        # Forget the login and appliance requests of the constructor.
        driver.vmstore.session.request.reset_mock()
        refused = requests.exceptions.ConnectionError(
            urllib3.exceptions.MaxRetryError(
                None, '/api/v310/snapshot',
                urllib3.exceptions.NewConnectionError(
                    None, 'Failed to establish a new connection: '
                          '[Errno 111] Connection refused')))
        driver.vmstore.session.request.side_effect = refused
        volume_id = '0a9c3a0e-5d1b-4c6e-9f2a-7b1d2c3e4f50'
        volume = mock.Mock(provider_location='192.168.1.1:/tintri/test_share',
                           id=volume_id, name_id=volume_id)
        volume.name = 'volume-%s' % volume_id

        # Cinder has no snapshots of the volume, for code that asks.
        with mock.patch('cinder.objects.SnapshotList.get_all_for_volume',
                        return_value=[]), \
                mock.patch.object(driver, '_local_path_volume_info',
                                  return_value='/mnt/vmstore/h/v.info'), \
                mock.patch.object(driver, '_read_info_file', return_value={}), \
                mock.patch.object(driver, '_local_path_volume',
                                  return_value='/mnt/vmstore/h/v'), \
                mock.patch.object(driver, '_delete') as delete, \
                mock.patch.object(vmstore_nfs, 'LOG') as log:
            driver.delete_volume(volume)

        delete.assert_called_once_with('/mnt/vmstore/h/v')
        # The listing never reached VMstore, so it was sent once more.
        self.assertEqual(2, driver.vmstore.session.request.call_count)
        warnings = self._warnings(log)
        self.assertEqual(1, len(warnings))
        self.assertIn('Failed to list snapshots for volume %s' % volume_id,
                      warnings[0])
        self.assertIn('CONNECTION_ERROR', warnings[0])

    def test_delete_snapshot_lookup_not_found_raises_with_context(self):
        """A NotFound on the lookup cannot tell us the snapshot is gone."""
        driver = self._driver()
        driver.vmstore.snapshots.list.side_effect = api.VmstoreException(
            code='RESOURCE_NOT_FOUND', message='VM does not exist')

        exc = self.assertRaises(api.VmstoreException,
                                driver.delete_snapshot, self._snapshot())

        self.assertIn('snapshot-1', str(exc))
        self.assertIn('VM does not exist', str(exc))
        driver.vmstore.snapshots.delete.assert_not_called()

    def test_delete_snapshot_ignores_partial_name_matches(self):
        driver = self._driver()
        driver.vmstore.snapshots.list.return_value = [
            {'description': 'clone-snapshot-1-x', 'uuid': {'uuid': 'other'}},
            {'description': None, 'uuid': {'uuid': 'none'}},
        ]

        driver.delete_snapshot(self._snapshot())

        driver.vmstore.snapshots.delete.assert_not_called()

    # VME-38: delete_group_snapshot never drops records VMstore keeps.
    # Cinder's generic group snapshot delete destroyed every member record
    # even when a member was busy (lab test G8: 2 snapshots left on VMstore
    # with no Cinder record).

    @staticmethod
    def _member(snap_id, provider_id):
        snapshot = mock.Mock()
        snapshot.id = snap_id
        snapshot.provider_id = provider_id
        snapshot.__getitem__ = lambda s, key: {'name': 'snapshot-%s'
                                               % snap_id}[key]
        return snapshot

    def _group_snapshot(self):
        group_snapshot = mock.Mock()
        group_snapshot.id = 'gsnap-1'
        group_snapshot.status = 'deleting'
        members = [self._member('m1', 'array-1'),
                   self._member('m2', 'array-2')]
        return group_snapshot, members

    @staticmethod
    def _volumes_from(by_snapshot):
        """VolumeList.get_all stand-in: volume ids per snapshot id."""
        def get_all(ctxt, filters=None, **kwargs):
            return [mock.Mock(id=vol_id)
                    for vol_id in by_snapshot.get(filters['snapshot_id'], [])]
        return get_all

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_refused_while_volumes_use_a_member(
            self, mock_get_all):
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({'m2': ['vol-from-m2']})
        user_context = context.RequestContext('user', 'project',
                                              is_admin=False)

        model_update, snapshot_updates = driver.delete_group_snapshot(
            user_context, group_snapshot, members)

        self.assertEqual({'status': 'error'}, model_update)
        self.assertEqual([{'id': 'm1', 'status': 'available'},
                          {'id': 'm2', 'status': 'available'}],
                         snapshot_updates)
        driver.vmstore.snapshots.delete.assert_not_called()
        # Volumes of any project count: the lookup uses an admin context.
        self.assertEqual(2, mock_get_all.call_count)
        for call in mock_get_all.call_args_list:
            self.assertTrue(call.args[0].is_admin)

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_deletes_every_member_when_none_used(
            self, mock_get_all):
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({})

        model_update, snapshot_updates = driver.delete_group_snapshot(
            self.context, group_snapshot, members)

        self.assertEqual({'status': 'deleting'}, model_update)
        self.assertEqual([{'id': 'm1', 'status': 'deleted'},
                          {'id': 'm2', 'status': 'deleted'}],
                         snapshot_updates)
        driver.vmstore.snapshots.delete.assert_has_calls(
            [mock.call('array-1', missing_ok=False),
             mock.call('array-2', missing_ok=False)])

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_busy_on_vmstore_keeps_records(
            self, mock_get_all):
        """A clone Cinder has no record of: VMstore still refuses."""
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({})
        driver.vmstore.snapshots.delete.side_effect = [
            None, api.VmstoreException(code='ERR-API-3107', message='busy')]

        model_update, snapshot_updates = driver.delete_group_snapshot(
            self.context, group_snapshot, members)

        # error makes Cinder raise before it destroys any record.
        self.assertEqual({'status': 'error'}, model_update)
        self.assertEqual([{'id': 'm1', 'status': 'deleted'},
                          {'id': 'm2', 'status': 'available'}],
                         snapshot_updates)

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_shared_with_live_file_keeps_member(
            self, mock_get_all):
        """VME-48: 27035 on a member keeps it available, like any 3107."""
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({})
        driver.vmstore.snapshots.delete.side_effect = [
            None, api.VmstoreException(SHARED_WITH_LIVE_FILE_ERROR)]

        model_update, snapshot_updates = driver.delete_group_snapshot(
            self.context, group_snapshot, members)

        self.assertEqual({'status': 'error'}, model_update)
        self.assertEqual([{'id': 'm1', 'status': 'deleted'},
                          {'id': 'm2', 'status': 'available'}],
                         snapshot_updates)

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_busy_member_log_quotes_reason(
            self, mock_get_all):
        """VME-48: the member line says why VMstore kept the snapshot."""
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({})
        driver.vmstore.snapshots.delete.side_effect = [
            None, api.VmstoreException(SHARED_WITH_LIVE_FILE_ERROR)]

        with mock.patch.object(vmstore_nfs, 'LOG') as log:
            driver.delete_group_snapshot(self.context, group_snapshot, members)

        group_lines = [line for line in self._warnings(log)
                       if line.startswith('Group snapshot gsnap-1')]
        self.assertEqual(1, len(group_lines))
        self.assertIn('snapshot m2 stays available', group_lines[0])
        self.assertIn('(Cannot delete the shared snapshot because its live '
                      'VM is still present)', group_lines[0])

    @mock.patch('cinder.objects.VolumeList.get_all')
    def test_delete_group_snapshot_other_failure_marks_member_error(
            self, mock_get_all):
        driver = self._driver()
        group_snapshot, members = self._group_snapshot()
        mock_get_all.side_effect = self._volumes_from({})
        driver.vmstore.snapshots.delete.side_effect = [
            api.VmstoreException(code='ERR-API-0001', message='boom'), None]

        model_update, snapshot_updates = driver.delete_group_snapshot(
            self.context, group_snapshot, members)

        self.assertEqual({'status': 'error'}, model_update)
        self.assertEqual([{'id': 'm1', 'status': 'error'},
                          {'id': 'm2', 'status': 'deleted'}],
                         snapshot_updates)


class VmstoreNfsDriverCreateSnapshotTestCase(test.TestCase):
    """Test cases for create_snapshot VD lookup."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreNfsDriverCreateSnapshotTestCase, self).setUp()
        self.context = context.get_admin_context()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None
        # PERF_OPTS — must be integers/floats so range() and time.sleep() work
        self.configuration.vmstore_virtual_disk_retries = 1
        self.configuration.vmstore_snapshot_poll_initial_delay = 0.0
        self.configuration.vmstore_get_vd_timeout = 1
        self.configuration.vmstore_snapshot_poll_timeout = 1
        self.configuration.vmstore_snapshot_max_delay = 1.0
        self.configuration.vmstore_use_volume_locks = True

        def safe_get_side_effect(key):
            config_map = {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
            }
            return config_map.get(key)

        self.configuration.safe_get = mock.Mock(
            side_effect=safe_get_side_effect)

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def test_create_snapshot_uses_volume_id(
            self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Test create_snapshot uses volume.id for VD lookup (since 3.0.9).

        Prior to 3.0.9, volume.name_id was used. VMS-4184 changed this to
        volume.id. This test verifies the current behaviour.
        """
        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver.nas_path = '/tintri/test_share'

        mock_volume = mock.Mock()
        mock_volume.id = 'volume-uuid-456'
        mock_volume.name_id = 'volume-name-id-456'
        mock_volume.__getitem__ = lambda s, key: {
            'name': 'volume-volume-name-id-456',
        }[key]

        driver.vmstore.virtual_disk.get.return_value = [{
            'vmName': 'test-vm',
            'vmUuid': {'uuid': 'vm-uuid-123'},
            'instanceUuid': 'instance-uuid-123'
        }]

        snapshot = mock.Mock()
        snapshot.volume = mock_volume
        snapshot.__getitem__ = lambda s, key: {
            'volume_name': 'volume-volume-name-id-456',
            'volume_id': 'volume-db-id-123',
            'name': 'snapshot-name'
        }[key]

        driver.create_snapshot(snapshot)

        # Since 3.0.9: volume.id is used, not name_id
        driver.vmstore.virtual_disk.get.assert_called_with('volume-uuid-456')

    def _create_snapshot_with_response(self, response):
        with mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup'), \
                mock.patch.object(vmstore_nfs.VmstoreNfsDriver,
                                  '_check_snapshot_support'), \
                mock.patch('os_brick.remotefs.remotefs.RemoteFsClient'):
            driver = vmstore_nfs.VmstoreNfsDriver(
                configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver.nas_path = '/tintri/test_share'
        driver.vmstore.virtual_disk.get.return_value = [{
            'vmName': 'test-vm',
            'vmUuid': {'uuid': 'vm-uuid-123'},
            'instanceUuid': 'instance-uuid-123'
        }]
        driver.vmstore.snapshots.create.return_value = response
        volume = mock.Mock()
        volume.id = 'volume-uuid-456'
        volume.__getitem__ = lambda s, key: {'name': 'volume-456'}[key]
        snapshot = mock.Mock()
        snapshot.id = 'snap-id-1'
        snapshot.volume = volume
        snapshot.__getitem__ = lambda s, key: {'name': 'snapshot-1'}[key]
        return driver.create_snapshot(snapshot)

    def test_create_snapshot_records_array_uuid_as_provider_id(self):
        """VME-34: Cinder can map the record to the array snapshot."""
        self.assertEqual(
            {'provider_id': 'array-uuid-1'},
            self._create_snapshot_with_response(['array-uuid-1']))
        self.assertEqual(
            {'provider_id': 'array-uuid-2'},
            self._create_snapshot_with_response(
                [{'uuid': {'uuid': 'array-uuid-2'}}]))

    def test_create_snapshot_without_uuid_returns_no_update(self):
        """Delete falls back to the name lookup for these snapshots."""
        self.assertIsNone(self._create_snapshot_with_response(None))
        self.assertIsNone(self._create_snapshot_with_response([]))


class VmstoreNfsDriverVirtualDiskLookupTestCase(test.TestCase):
    """Hypervisor refresh after a failed virtual-disk lookup (VME-34).

    VMTS-279: a volume whose association is broken on VMstore was refreshed
    twice per create_snapshot or clone attempt, 440 times an hour on one
    deployment. A volume is now refreshed at most once per
    vmstore_refresh_cooldown seconds; lookups still retry.
    """

    def setUp(self):
        set_vmstore_overrides()
        super().setUp()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.vmstore_virtual_disk_retries = 3
        self.configuration.vmstore_snapshot_poll_initial_delay = 0.5
        self.configuration.vmstore_get_vd_timeout = 8
        self.configuration.vmstore_refresh_cooldown = 600
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.safe_get = mock.Mock(return_value=None)
        self.clock = self.useFixture(utils_fixture.TimeFixture())
        self.mock_sleep = self._patch(vmstore_nfs.time, 'sleep')

    def _patch(self, target, attribute):
        patcher = mock.patch.object(target, attribute)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _driver(self):
        with mock.patch('os_brick.remotefs.remotefs.RemoteFsClient'), \
                mock.patch.object(vmstore_nfs.VmstoreNfsDriver,
                                  '_check_snapshot_support'), \
                mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup'):
            driver = vmstore_nfs.VmstoreNfsDriver(
                configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver.vmstore.virtual_disk.get.return_value = None
        self.mock_refresh = self._patch(driver, 'refresh_hypervisor')
        return driver

    @staticmethod
    def _volume(volume_id='vol-1'):
        volume = mock.MagicMock()
        volume.id = volume_id
        volume.__getitem__.side_effect = {
            'name': 'volume-%s' % volume_id, 'id': volume_id}.__getitem__
        return volume

    def test_found_on_first_lookup_does_not_refresh(self):
        driver = self._driver()
        driver.vmstore.virtual_disk.get.return_value = [{'vmName': 'v'}]

        self.assertEqual([{'vmName': 'v'}],
                         driver._get_virtual_disk_with_retry(self._volume()))
        self.mock_refresh.assert_not_called()

    def test_failed_lookup_refreshes_once_and_still_retries(self):
        driver = self._driver()
        volume = self._volume()

        self.assertIsNone(driver._get_virtual_disk_with_retry(volume))

        self.assertEqual(3, driver.vmstore.virtual_disk.get.call_count)
        self.mock_refresh.assert_called_once_with(volume)

    def test_next_operation_inside_window_does_not_refresh(self):
        driver = self._driver()
        volume = self._volume()

        driver._get_virtual_disk_with_retry(volume)
        self.clock.advance_time_seconds(599)
        driver._get_virtual_disk_with_retry(volume)

        self.assertEqual(6, driver.vmstore.virtual_disk.get.call_count)
        self.assertEqual(1, self.mock_refresh.call_count)

    def test_refreshes_again_after_window(self):
        driver = self._driver()
        volume = self._volume()

        driver._get_virtual_disk_with_retry(volume)
        self.clock.advance_time_seconds(601)
        driver._get_virtual_disk_with_retry(volume)

        self.assertEqual(2, self.mock_refresh.call_count)

    def test_found_disk_clears_window(self):
        driver = self._driver()
        volume = self._volume()
        driver._get_virtual_disk_with_retry(volume)
        driver.vmstore.virtual_disk.get.return_value = [{'vmName': 'v'}]
        driver._get_virtual_disk_with_retry(volume)

        driver.vmstore.virtual_disk.get.return_value = None
        driver._get_virtual_disk_with_retry(volume)

        self.assertEqual(2, self.mock_refresh.call_count)

    def test_window_is_per_volume(self):
        driver = self._driver()
        first, second = self._volume('vol-1'), self._volume('vol-2')

        driver._get_virtual_disk_with_retry(first)
        driver._get_virtual_disk_with_retry(second)

        self.assertEqual([mock.call(first), mock.call(second)],
                         self.mock_refresh.call_args_list)

    def test_zero_cooldown_refreshes_before_every_retry(self):
        self.configuration.vmstore_refresh_cooldown = 0
        driver = self._driver()
        volume = self._volume()

        driver._get_virtual_disk_with_retry(volume)
        driver._get_virtual_disk_with_retry(volume)

        self.assertEqual(4, self.mock_refresh.call_count)

    def test_backoff_unchanged_when_refresh_is_skipped(self):
        driver = self._driver()

        driver._get_virtual_disk_with_retry(self._volume())

        self.assertEqual([mock.call(0.5), mock.call(1.0)],
                         self.mock_sleep.call_args_list)

    @mock.patch.object(vmstore_nfs, 'LOG')
    def test_failed_lookup_warns_with_volume_and_cause(self, mock_log):
        driver = self._driver()

        driver._get_virtual_disk_with_retry(self._volume('vol-9'))

        self.assertEqual(1, mock_log.warning.call_count)
        message = (mock_log.warning.call_args[0][0]
                   % mock_log.warning.call_args[0][1])
        self.assertIn('vol-9', message)
        self.assertIn('LOG-VCACHE-0067', message)
        self.assertIn('vmstore_refresh_cooldown', message)


class VmstoreNfsDriverShareTestCase(test.TestCase):
    """Test cases for share loading functionality."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreNfsDriverShareTestCase, self).setUp()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_mount_options = None
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'

        def safe_get_side_effect(key):
            config_map = {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
            }
            return config_map.get(key)

        self.configuration.safe_get = mock.Mock(
            side_effect=safe_get_side_effect)

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def _get_driver(self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Create and return a driver instance."""
        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()
        driver._mounted_shares = ['192.168.1.1:/tintri/test_share']
        driver.shares = {'192.168.1.1:/tintri/test_share': None}
        driver.mount_point_base = '/mnt/vmstore'
        driver.nas_path = '/tintri/test_share'
        return driver

    @mock.patch('os_brick.remotefs.remotefs.RemoteFsClient')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, '_check_snapshot_support')
    @mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup')
    def test_load_shares_invalid_format_raises(
            self, mock_do_setup, mock_check_snapshot, mock_remotefs):
        """Test _load_shares raises on invalid share format."""
        self.configuration.nas_host = 'invalid'
        self.configuration.nas_share_path = 'no_leading_slash'

        driver = vmstore_nfs.VmstoreNfsDriver(configuration=self.configuration)
        driver.vmstore = mock.Mock()

        self.assertRaises(
            exception.InvalidConfigurationValue,
            driver._load_shares)

    def _build_share(self, root):
        """Populate a fake share root with volume files and noise."""
        sizes = {'volume-aaa': 4096, 'volume-bbb': 8192, 'volume-ccc': 0}
        for name, size in sizes.items():
            with open(os.path.join(root, name), 'wb') as handle:
                handle.write(b'\0' * size)
        # Noise that must not be counted.
        for name in ('volume-aaa.info', 'volumes-other', 'unrelated'):
            with open(os.path.join(root, name), 'w') as handle:
                handle.write('x')
        os.mkdir(os.path.join(root, 'clone-src-dst'))
        return sum(sizes.values()), len(sizes)

    def test_scan_share_counts_and_sums(self):
        """_scan_share returns volume count and summed logical sizes."""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        expected_bytes, expected_count = self._build_share(root)

        driver = self._get_driver()
        count, provisioned = driver._scan_share(root)

        self.assertEqual(expected_count, count)
        self.assertEqual(expected_bytes, provisioned)

    def test_scan_share_missing_mount_point(self):
        """_scan_share degrades to zeros when the share is not mounted."""
        driver = self._get_driver()
        self.assertEqual((0, 0), driver._scan_share('/no/such/mount/point'))

    def test_scan_share_memoises_result(self):
        """_scan_share stores the scan for _cached_scan to reuse."""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        expected_bytes, expected_count = self._build_share(root)

        driver = self._get_driver()
        driver._scan_share(root)

        self.assertEqual((root, expected_count, expected_bytes),
                         driver._share_scan)

    def test_cached_scan_reuses_memo_without_rescanning(self):
        """_cached_scan serves the memo instead of walking the share again."""
        driver = self._get_driver()
        driver._share_scan = ('/mnt/share', 7, 4096)

        with mock.patch.object(driver, '_scan_share') as mock_scan:
            self.assertEqual((7, 4096), driver._cached_scan('/mnt/share'))
        mock_scan.assert_not_called()

    def test_cached_scan_ignores_memo_for_a_different_mount(self):
        """A memo for another mount point must not be reused."""
        driver = self._get_driver()
        driver._share_scan = ('/mnt/other', 7, 4096)

        with mock.patch.object(driver, '_scan_share',
                               return_value=(1, 512)) as mock_scan:
            self.assertEqual((1, 512), driver._cached_scan('/mnt/share'))
        mock_scan.assert_called_once_with('/mnt/share')

    def test_get_capacity_info_never_uses_the_memo(self):
        """Capacity checks on the create path must always rescan.

        NfsDriver._find_share and _is_share_eligible call _get_capacity_info
        while creating a volume; a stale total_allocated there would weaken
        the oversubscription check.
        """
        driver = self._get_driver()
        driver._share_scan = ('/mnt/share', 99, 99 * units.Gi)
        driver._execute = mock.Mock(
            return_value=('4096 26214400 13107200', ''))

        with mock.patch.object(driver, '_get_mount_point_for_share',
                               return_value='/mnt/share'), \
                mock.patch.object(driver, '_scan_share',
                                  return_value=(2, 8192)) as mock_scan:
            _total, _avail, provisioned = driver._get_capacity_info(
                '192.168.1.1:/tintri/test_share')

        mock_scan.assert_called_once_with('/mnt/share')
        self.assertEqual(8192, provisioned)

    @mock.patch('cinder.objects.VolumeList.get_all_by_host')
    def test_update_volume_stats_scans_share_once(self, mock_get_volumes):
        """One stats refresh walks the share root exactly once.

        _get_capacity_info performs the scan; _get_provisioned_capacity and
        the total_volumes count reuse the memo.
        """
        mock_get_volumes.return_value = []
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        expected_bytes, expected_count = self._build_share(root)

        driver = self._get_driver()
        driver._mounted_shares = ['192.168.1.1:/tintri/test_share']
        driver._execute = mock.Mock(
            return_value=('4096 26214400 13107200', ''))

        real_scandir = os.scandir
        calls = []

        def counting_scandir(path):
            calls.append(path)
            return real_scandir(path)

        with mock.patch.object(driver, '_ensure_shares_mounted'), \
                mock.patch.object(driver, '_get_mount_point_for_share',
                                  return_value=root), \
                mock.patch.object(vmstore_nfs.os, 'scandir',
                                  side_effect=counting_scandir):
            driver._update_volume_stats()

        self.assertEqual(1, len(calls))
        pool = driver._stats['pools'][0]
        self.assertEqual(expected_count, pool['total_volumes'])
        self.assertEqual(round(expected_bytes / float(units.Gi), 2),
                         pool['provisioned_capacity_gb'])

    @mock.patch('cinder.objects.VolumeList.get_all_by_host')
    def test_update_volume_stats_drops_stale_memo(self, mock_get_volumes):
        """Each refresh rescans rather than trusting the previous memo."""
        mock_get_volumes.return_value = []
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        self._build_share(root)

        driver = self._get_driver()
        driver._mounted_shares = ['192.168.1.1:/tintri/test_share']
        driver._execute = mock.Mock(
            return_value=('4096 26214400 13107200', ''))
        # A memo left over from an earlier refresh.
        driver._share_scan = (root, 99, 99 * units.Gi)

        with mock.patch.object(driver, '_ensure_shares_mounted'), \
                mock.patch.object(driver, '_get_mount_point_for_share',
                                  return_value=root):
            driver._update_volume_stats()

        self.assertEqual(3, driver._stats['pools'][0]['total_volumes'])


class _FakeVolume(dict):
    """Volume stand-in that supports both item and attribute access."""

    __getattr__ = dict.__getitem__


def _attachment(status='attached', instance_uuid='inst-1',
                connection_info=None):
    return mock.Mock(attach_status=status, instance_uuid=instance_uuid,
                     connection_info=connection_info)


def _img_info(file_format, size_gib):
    return mock.Mock(file_format=file_format, virtual_size=size_gib * units.Gi)


def _server(status, task_state=None, power_state=None,
            hide_task_state=False, hide_power_state=False):
    """Nova server; power_state defaults to match status (4 = SHUTDOWN)."""
    server = mock.Mock(spec=['status'])
    server.status = status
    if power_state is None:
        power_state = 4 if status == 'SHUTOFF' else 1
    if not hide_task_state:
        setattr(server, 'OS-EXT-STS:task_state', task_state)
    if not hide_power_state:
        setattr(server, 'OS-EXT-STS:power_state', power_state)
    return server


class _ExtendTestBase(test.TestCase):
    """Driver factory shared by the online-extend test cases."""

    def setUp(self):
        set_vmstore_overrides()
        super(_ExtendTestBase, self).setUp()
        self.configuration = mock.Mock()
        for key, value in VMSTORE_CONFIG.items():
            setattr(self.configuration, key, value)
        self.configuration.reserved_percentage = 0
        self.configuration.max_over_subscription_ratio = 1.0
        self.configuration.nfs_sparsed_volumes = True
        self.configuration.nfs_qcow2_volumes = False
        self.configuration.nfs_mount_point_base = '/mnt/vmstore'
        self.configuration.nfs_mount_options = None
        self.configuration.vmstore_use_volume_locks = True
        self.configuration.vmstore_online_extend_nova_check = True
        self.configuration.vmstore_nova_api_timeout = 30

        def safe_get_side_effect(key):
            return {
                'nfs_mount_options': 'lookupcache=pos,nolock,noacl,proto=tcp',
                'volume_dd_blocksize': '1M',
                'nas_secure_file_operations': 'auto',
                'nas_secure_file_permissions': 'auto',
                'vmstore_openstack_hostname': None,
            }.get(key)

        self.configuration.safe_get = mock.Mock(
            side_effect=safe_get_side_effect)

        patchers = [
            mock.patch('os_brick.remotefs.remotefs.RemoteFsClient'),
            mock.patch.object(vmstore_nfs.VmstoreNfsDriver,
                              '_check_snapshot_support'),
            mock.patch.object(vmstore_nfs.VmstoreNfsDriver, 'do_setup'),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.driver = vmstore_nfs.VmstoreNfsDriver(
            configuration=self.configuration)
        self.driver.vmstore = mock.Mock()
        self.driver.vmstore.lock = 'fake-lock'
        self.driver._execute = mock.Mock()
        self.driver._execute_as_root = True
        self.mock_qemu_img_info = self._patch_driver('_qemu_img_info')
        self._patch_driver('_local_volume_dir', return_value='/mnt/share')
        self.mock_share_eligible = self._patch_driver(
            '_is_share_eligible', return_value=True)
        self.mock_resize_image = self._patch(vmstore_nfs.image_utils,
                                             'resize_image')
        self.mock_raw_file_size = self._patch_driver('_raw_file_size')
        self.mock_recorded_format = self._patch_driver('_recorded_format',
                                                       return_value=None)
        self._patch_driver('get_active_image_from_info',
                           return_value='volume-1')
        self.mock_nova_api = self._patch(vmstore_nfs.nova, 'API')
        self.mock_get_server = self.mock_nova_api.return_value.get_server
        self.path = '/mnt/share/volume-1'

    def _patch(self, target, attribute, **kwargs):
        patcher = mock.patch.object(target, attribute, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _patch_driver(self, attribute, **kwargs):
        return self._patch(self.driver, attribute, **kwargs)

    @staticmethod
    def _volume(size=10, attachments=None, attach_status='attached'):
        if attachments is None:
            attachments = [_attachment()]
        return _FakeVolume(
            id='vol-1', name='volume-1', size=size,
            provider_location='192.168.1.1:/tintri/test_share',
            attach_status=attach_status, volume_attachment=attachments,
            encryption_key_id=None)


class VmstoreNfsDriverExtendVolumeTestCase(_ExtendTestBase):
    """Test cases for extend_volume, including attached volumes (VMTS-243)."""

    def _detached(self):
        return self._volume(attach_status='detached', attachments=[])

    @mock.patch.object(vmstore_nfs.nfs.NfsDriver, 'extend_volume')
    def test_detached_raw_from_image_recorded_qcow2_grown_as_raw(
            self, mock_parent_extend):
        """VMTS-252: a raw file recorded as qcow2 is grown as raw."""
        self.mock_recorded_format.return_value = 'qcow2'
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]

        self.driver.extend_volume(self._detached(), 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()
        mock_parent_extend.assert_not_called()
        self.mock_nova_api.assert_not_called()

    def test_detached_qcow2_resized_offline(self):
        """No VM holds a detached file, so qcow2 is resized directly."""
        self.mock_recorded_format.return_value = 'qcow2'
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]

        self.driver.extend_volume(self._detached(), 20)

        self.mock_resize_image.assert_called_once_with(
            self.path, 20, run_as_root=True, file_format='qcow2')
        self.mock_nova_api.assert_not_called()

    def test_detached_probe_qcow2_recorded_raw_is_raw(self):
        """A qcow2 header in a volume recorded as raw is ignored."""
        self.mock_recorded_format.return_value = 'raw'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]

        self.driver.extend_volume(self._detached(), 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()

    def test_detached_uses_active_image(self):
        """The active image from a snapshot info file is the one grown."""
        self.driver.get_active_image_from_info.return_value = 'volume-1.snap'
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]

        self.driver.extend_volume(self._detached(), 20)

        self.mock_resize_image.assert_called_once_with(
            '/mnt/share/volume-1.snap', 20, run_as_root=True,
            file_format='qcow2')

    def test_detached_insufficient_space_raises(self):
        """Validation fails before the file is touched."""
        self.mock_share_eligible.return_value = False

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._detached(), 20)
        self.driver._execute.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_detached_file_already_larger_is_never_shrunk(self):
        """The no-shrink check also covers detached volumes."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.return_value = 30 * units.Gi

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._detached(), 20)
        self.driver._execute.assert_not_called()

    def test_detached_unsupported_format_raises(self):
        """Only raw and qcow2 files can be extended."""
        self.mock_qemu_img_info.return_value = _img_info('vmdk', 10)

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._detached(), 20)
        self.driver._execute.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_attached_probe_qcow2_recorded_raw_is_raw(self):
        """The recorded format also counts for attached volumes."""
        self.mock_recorded_format.return_value = 'raw'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]

        self.driver.extend_volume(self._volume(), 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)
        self.mock_get_server.assert_not_called()

    def test_attached_raw_grows_file_and_verifies(self):
        """Attached raw: truncate the file, then check its length."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]

        self.driver.extend_volume(self._volume(), 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()
        self.mock_get_server.assert_not_called()

    def test_attached_raw_size_check_failure_raises(self):
        """A file that did not reach the new size fails the extend."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.return_value = 10 * units.Gi

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)

    def test_attached_raw_file_already_larger_is_never_shrunk(self):
        """A file larger than the new size (DB size behind it) is refused."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.return_value = 30 * units.Gi

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)
        self.driver._execute.assert_not_called()

    def test_attached_raw_file_already_at_new_size_is_left_alone(self):
        """A retried extend whose file already has the new size succeeds."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.return_value = 20 * units.Gi

        self.driver.extend_volume(self._volume(), 20)

        self.driver._execute.assert_not_called()

    def test_attached_qcow2_file_already_larger_is_never_shrunk(self):
        """The no-shrink check also covers the offline qcow2 resize."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 30)
        self.mock_get_server.return_value = _server('SHUTOFF')

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)
        self.mock_resize_image.assert_not_called()

    def test_attached_probe_qcow2_but_attached_as_raw_is_raw(self):
        """A qcow2 header the guest wrote into a raw volume is ignored."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]
        # Stored as the volume manager does: 'data' keys at the top level.
        volume = self._volume(attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs', 'format': 'raw'})])

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.driver.extend_volume(volume, 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()
        self.mock_get_server.assert_not_called()
        mock_log.warning.assert_called_once()

    def test_attached_probe_raw_wins_over_attached_as_qcow2(self):
        """A guest cannot make a qcow2 file probe as raw: raw wins."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 20 * units.Gi]
        volume = self._volume(attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs', 'format': 'qcow2'})])

        self.driver.extend_volume(volume, 20)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)

    def test_attached_new_size_must_be_larger(self):
        """No file change when the requested size is not larger."""
        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(size=20), 20)
        self.driver._execute.assert_not_called()
        self.mock_qemu_img_info.assert_not_called()

    def test_attached_insufficient_space_raises_before_touching_file(self):
        """Validation fails before the file is touched."""
        self.mock_share_eligible.return_value = False

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)
        self.mock_share_eligible.assert_called_once_with(
            '192.168.1.1:/tintri/test_share', 10)
        self.driver._execute.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_attached_unsupported_format_raises(self):
        """Only raw and qcow2 files can be extended while attached."""
        self.mock_qemu_img_info.return_value = _img_info('vmdk', 10)

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)
        self.driver._execute.assert_not_called()

    def test_attached_qcow2_running_instance_left_to_nova(self):
        """Attached qcow2 on a running instance: never touch the file."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.return_value = _server('ACTIVE')

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.driver.extend_volume(self._volume(), 20)

        self.mock_get_server.assert_called_once_with(
            mock.ANY, 'inst-1', privileged_user=True, timeout=30)
        self.mock_resize_image.assert_not_called()
        self.driver._execute.assert_not_called()
        mock_log.warning.assert_not_called()

    def test_attached_qcow2_shut_off_instance_resized_offline(self):
        """Nova confirms SHUTOFF: the driver resizes the qcow2 file."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]
        self.mock_get_server.return_value = _server('SHUTOFF')

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_called_once_with(
            self.path, 20, run_as_root=True, file_format='qcow2')
        # Checked before the resize and again after it.
        self.assertEqual(2, self.mock_get_server.call_count)
        mock_log.error.assert_not_called()

    def test_attached_qcow2_instance_started_during_resize_raises(self):
        """An instance leaving SHUTOFF during the resize fails the extend."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]
        self.mock_get_server.side_effect = [
            _server('SHUTOFF'), _server('SHUTOFF', 'powering-on')]

        self.assertRaises(exception.ExtendVolumeError,
                          self.driver.extend_volume, self._volume(), 20)
        self.mock_resize_image.assert_called_once()

    def test_attached_qcow2_nova_error_after_resize_only_warns(self):
        """If Nova cannot answer the re-check, the extend still succeeds."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]
        self.mock_get_server.side_effect = [
            _server('SHUTOFF'), exception.APITimeout(service='Nova')]

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_called_once()
        self.assertEqual(2, mock_log.warning.call_count)  # Nova error + ask

    def test_attached_qcow2_shut_off_but_powering_on_not_touched(self):
        """A task in progress (powering-on) means the file may be opened."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.return_value = _server('SHUTOFF', 'powering-on')

        self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_hidden_task_state_not_touched(self):
        """Without the task_state attribute the state is unknown."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.return_value = _server('SHUTOFF',
                                                    hide_task_state=True)

        self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_power_state_must_be_shutdown(self):
        """SHUTOFF in the Nova DB is not enough if the hypervisor disagrees."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        for power_state in (1, 6):  # RUNNING, CRASHED
            self.mock_get_server.return_value = _server(
                'SHUTOFF', power_state=power_state)

            self.driver.extend_volume(self._volume(), 20)

            self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_hidden_power_state_not_touched(self):
        """Without power_state the hypervisor state is unknown."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.return_value = _server('SHUTOFF',
                                                    hide_power_state=True)

        self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_orphan_attachment_skipped(self):
        """An attachment whose server Nova does not know is ignored."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]
        not_found = exception.ServerNotFound(uuid='a')
        self.mock_get_server.side_effect = [not_found, _server('SHUTOFF'),
                                            not_found, _server('SHUTOFF')]
        volume = self._volume(attachments=[_attachment(instance_uuid='a'),
                                           _attachment(instance_uuid='b')])

        self.driver.extend_volume(volume, 20)

        self.mock_resize_image.assert_called_once_with(
            self.path, 20, run_as_root=True, file_format='qcow2')

    def test_attached_qcow2_only_orphan_attachments_not_touched(self):
        """Nothing confirmed shut off if no attached instance exists."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.side_effect = exception.ServerNotFound(
            uuid='inst-1')

        self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_nova_error_not_touched(self):
        """A Nova failure falls back to leaving the resize to Nova."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.side_effect = exception.APITimeout(
            service='Nova')

        self.driver.extend_volume(self._volume(), 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_nova_check_disabled(self):
        """With the Nova check disabled, attached qcow2 is never resized."""
        self.configuration.vmstore_online_extend_nova_check = False
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.driver.extend_volume(self._volume(), 20)

        self.mock_nova_api.assert_not_called()
        self.mock_resize_image.assert_not_called()
        # The guest may keep the old size until the next attach.
        mock_log.warning.assert_called_once()

    def test_attached_qcow2_all_instances_must_be_shut_off(self):
        """Every attached instance must be SHUTOFF, not just the first."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_get_server.side_effect = [_server('SHUTOFF'),
                                            _server('ACTIVE')]
        volume = self._volume(attachments=[_attachment(instance_uuid='a'),
                                           _attachment(instance_uuid='b')])

        self.driver.extend_volume(volume, 20)

        self.mock_resize_image.assert_not_called()

    def test_attached_qcow2_host_attachment_not_touched(self):
        """An attachment without an instance cannot be confirmed idle."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        volume = self._volume(attachments=[_attachment(instance_uuid=None)])

        self.driver.extend_volume(volume, 20)

        self.mock_get_server.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_attached_instance_uuids_ignores_non_attached(self):
        """Attachments still being set up are not consumers yet."""
        volume = self._volume(attachments=[
            _attachment(instance_uuid='a'),
            _attachment(status='attaching', instance_uuid=None)])

        self.assertEqual(
            ['a'], vmstore_nfs.VmstoreNfsDriver._attached_instance_uuids(
                volume))

    def test_attached_instance_uuids_empty_without_attached_rows(self):
        """No attachment in the attached state gives [], not None."""
        volume = self._volume(attachments=[_attachment(status='detached')])

        self.assertEqual(
            [], vmstore_nfs.VmstoreNfsDriver._attached_instance_uuids(
                volume))


class VmstoreNfsDriverReconcileOnAttachTestCase(_ExtendTestBase):
    """initialize_connection grows a file Nova did not resize (VMTS-243)."""

    def setUp(self):
        super(VmstoreNfsDriverReconcileOnAttachTestCase, self).setUp()
        self._patch_driver('_get_share_path',
                           return_value='192.168.1.1:/tintri/test_share')

    def _connect(self, volume):
        return self.driver.initialize_connection(volume, {'host': 'compute'})

    def test_no_resize_when_size_matches(self):
        """The normal attach path stays read-only."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        info = self._connect(self._volume(attachments=[]))

        self.assertEqual('qcow2', info['data']['format'])
        self.mock_resize_image.assert_not_called()
        self.driver._execute.assert_not_called()

    def test_qcow2_smaller_than_volume_grown_before_first_attach(self):
        """A qcow2 file Nova did not resize is grown before attach."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]

        self._connect(self._volume(size=20, attachments=[
            _attachment(status='attaching')]))

        self.mock_resize_image.assert_called_once_with(
            self.path, 20, run_as_root=True, file_format='qcow2')

    def test_raw_smaller_than_volume_grown_before_first_attach(self):
        """A raw file smaller than the volume is truncated up."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        # attach check, locked re-check, grow, verify
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 10 * units.Gi,
                                               10 * units.Gi, 20 * units.Gi]

        self._connect(self._volume(size=20, attachments=[]))

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)

    def test_grow_warning_names_both_causes_and_keeps_lab_phrase(self):
        """The grow warning names both causes of a small file.

        An online extend Nova did not apply, or an encrypted volume before
        its first attach (Cinder creates it small). The lab suite
        test/lab/volume-extend/run.sh (E4) greps the cinder-volume log for
        "smaller than its size", so that phrase must stay.
        """
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)
        # attach check, locked re-check, grow, verify
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 10 * units.Gi,
                                               10 * units.Gi, 20 * units.Gi]

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self._connect(self._volume(size=20, attachments=[]))

        messages = [c[0][0] % c[0][1] for c in mock_log.warning.call_args_list
                    if 'growing it before attach' in c[0][0]]
        self.assertEqual(1, len(messages))
        self.assertIn('smaller than its size 20G', messages[0])
        self.assertIn('an online extend Nova did not apply', messages[0])
        self.assertIn('an encrypted volume before its first attach',
                      messages[0])

    def test_not_resized_while_attached_elsewhere(self):
        """Another live attachment may have the file open: do not touch it."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self._connect(self._volume(size=20))

        self.mock_resize_image.assert_not_called()
        mock_log.warning.assert_called_once()

    def test_concurrent_fix_detected_under_lock(self):
        """If the file was grown meanwhile, the locked re-check skips it."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]

        self._connect(self._volume(size=20, attachments=[]))

        self.mock_resize_image.assert_not_called()

    def test_recorded_raw_wins_over_qcow2_probe(self):
        """A guest-written qcow2 header is not reported to Nova."""
        self.mock_recorded_format.return_value = 'raw'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.return_value = 20 * units.Gi

        info = self._connect(self._volume(size=20, attachments=[]))

        self.assertEqual('raw', info['data']['format'])
        self.mock_resize_image.assert_not_called()
        self.driver._execute.assert_not_called()

    def test_recorded_raw_planted_header_not_resized_as_qcow2(self):
        """A small planted header does not trigger a qcow2 resize."""
        self.mock_recorded_format.return_value = 'raw'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        # attach check, locked re-check, grow, verify
        self.mock_raw_file_size.side_effect = [10 * units.Gi, 10 * units.Gi,
                                               10 * units.Gi, 20 * units.Gi]

        info = self._connect(self._volume(size=20, attachments=[]))

        self.assertEqual('raw', info['data']['format'])
        self.mock_resize_image.assert_not_called()
        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '20G', self.path, run_as_root=True)

    def test_attachment_list_none_is_no_attachment(self):
        """volume_attachment may be None (not loaded); grow the file."""
        self.mock_qemu_img_info.side_effect = [_img_info('qcow2', 10),
                                               _img_info('qcow2', 10),
                                               _img_info('qcow2', 20)]
        volume = self._volume(size=20)
        volume['volume_attachment'] = None

        self._connect(volume)

        self.mock_resize_image.assert_called_once_with(
            self.path, 20, run_as_root=True, file_format='qcow2')


class VmstoreNfsDriverCopyImageFormatTestCase(_ExtendTestBase):
    """copy_image_to_volume records the raw format it writes (VMTS-252)."""

    @mock.patch.object(vmstore_nfs.nfs.NfsDriver, 'copy_image_to_volume')
    def test_copy_image_records_raw(self, mock_parent_copy):
        volume = mock.MagicMock(id='vol-1', admin_metadata={'format': 'qcow2'},
                                encryption_key_id=None)

        self.driver.copy_image_to_volume(mock.sentinel.ctxt, volume,
                                         mock.sentinel.image_service,
                                         'image-1')

        mock_parent_copy.assert_called_once_with(
            mock.sentinel.ctxt, volume, mock.sentinel.image_service,
            'image-1', False)
        self.assertEqual('raw', volume.admin_metadata['format'])
        volume.obj_as_admin.assert_called_once_with()
        volume.save.assert_called_once_with()

    def test_recorded_format_read_as_admin(self):
        """_recorded_format reads admin metadata with an admin context."""
        with mock.patch.object(vmstore_nfs.objects.Volume, 'get_by_id') as get:
            get.return_value.admin_metadata = {'format': 'qcow2'}
            self.assertEqual(
                'qcow2',
                vmstore_nfs.VmstoreNfsDriver._recorded_format(
                    self._volume()))
            get.return_value.admin_metadata = {}
            self.assertIsNone(
                vmstore_nfs.VmstoreNfsDriver._recorded_format(
                    self._volume()))
        self.assertTrue(get.call_args[0][0].is_admin)
        self.assertEqual('vol-1', get.call_args[0][1])


# What "qemu-img create -f luks -o help" prints (QEMU 6.2 and 8.2).
_QEMU_IMG_LUKS_HELP = (
    'Supported luks options:\n'
    '  cipher-alg=<str>       - Name of encryption cipher algorithm\n'
    '  cipher-mode=<str>      - Name of encryption cipher mode\n'
    '  hash-alg=<str>         - Name of encryption hash algorithm\n'
    '  iter-time=<num>        - Time to spend in PBKDF in milliseconds\n'
    '  ivgen-alg=<str>        - Name of IV generator algorithm\n'
    '  ivgen-hash-alg=<str>   - Name of IV generator hash algorithm\n'
    '  key-secret=<str>       - ID of the secret that provides the keyslot '
    'passphrase\n'
    '  size=<size>            - Virtual disk size\n')


class VmstoreNfsDriverEncryptedImageTestCase(_ExtendTestBase):
    """An encrypted volume from an image is a raw LUKS file (VME-49).

    Cinder's generic copy attaches the volume through os-brick's LUKS
    encryptor, which replaces an NFS volume file with a symlink to the
    dm-crypt device (ln --symbolic --force), so the image is lost. The
    driver writes the volume file with qemu-img instead, encrypted with the
    volume's key, and grows it to the volume size.
    """

    KEY = b'\x00\x01\xfe\xff' * 8
    PASSPHRASE = '0001feff' * 8
    ENCRYPTION = {'provider': 'luks', 'cipher': 'aes-xts-plain64',
                  'key_size': 256, 'encryption_key_id': 'key-1',
                  'control_location': 'front-end'}
    # qemu-img convert -O luks of a 112 MiB image with that cipher: 2068480
    # bytes of LUKS header, then the image (QEMU 6.2 and 8.2).
    IMAGE = 112 * units.Mi
    LUKS_FILE = IMAGE + 2068480

    def setUp(self):
        super().setUp()
        self.tmp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp_dir)
        self.flags(image_conversion_dir=self.tmp_dir)
        self.configuration.volume_dd_blocksize = '1M'
        self._patch_driver('local_path', return_value=self.path)
        self.mock_check_provider = self._patch(
            vmstore_nfs.volume_utils, 'check_encryption_provider',
            return_value=dict(self.ENCRYPTION))
        self.mock_key_get = self._patch(key_manager, 'API').return_value.get
        self.mock_key_get.return_value.get_encoded.return_value = self.KEY
        self.mock_fetch = self._patch(vmstore_nfs.image_utils, 'fetch_to_raw')
        # qemu-img info of the raw image fetched; convert_image checks it.
        self._patch(vmstore_nfs.image_utils, 'qemu_img_info',
                    return_value=mock.Mock(file_format='raw',
                                           virtual_size=self.IMAGE,
                                           backing_file=None))
        # Commands run by Cinder's image_utils (qemu-img convert).
        self.commands = []
        self.convert_error = None
        self._patch(vmstore_nfs.image_utils.utils, 'execute',
                    side_effect=self._image_utils_execute)
        # Commands run by the driver (the qemu-img probe, truncate).
        self.luks_help = _QEMU_IMG_LUKS_HELP
        self.driver._execute.side_effect = self._driver_execute
        self.file_size = self.LUKS_FILE
        self.mock_raw_file_size.side_effect = lambda path: self.file_size
        self.mock_rw = self._patch_driver('_set_rw_permissions')
        # Cinder's generic copy: attach, then os-brick's LUKS encryptor.
        self.mock_attach = self._patch_driver(
            '_attach_volume',
            side_effect=lambda ctxt, vol, props: (
                {'device': {'path': '/dev/fake'}}, vol))
        self._patch_driver('_detach_volume')
        self.mock_attach_encryptor = self._patch(
            vmstore_nfs.volume_utils, 'brick_attach_volume_encryptor')
        self._patch(vmstore_nfs.volume_utils, 'brick_detach_volume_encryptor')
        self._patch(vmstore_nfs.volume_utils, 'brick_get_connector_properties')
        self.driver.db = mock.Mock()

    def _image_utils_execute(self, *cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] == ('qemu-img', 'convert'):
            secret = [arg for arg in cmd if arg.startswith('secret,')]
            if secret:
                self.key_path = secret[0].split('file=')[1]
                with open(self.key_path) as key_file:
                    self.key_written = key_file.read()
                self.key_mode = os.stat(self.key_path).st_mode & 0o777
            if self.convert_error:
                raise self.convert_error
            self.convert_kwargs = kwargs
        return '', ''

    def _driver_execute(self, *cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] == ('qemu-img', 'create'):
            if isinstance(self.luks_help, Exception):
                raise self.luks_help
            return self.luks_help, ''
        if cmd[0] == 'truncate':
            self.file_size = int(cmd[2][:-1]) * units.Gi
        return '', ''

    def _encrypted(self, size=10):
        volume = mock.MagicMock(id='vol-1', size=size, encryption_key_id='key-1',
                                admin_metadata={}, volume_attachment=[])
        volume.name = 'volume-1'
        return volume

    def _copy(self, volume, **kwargs):
        self.driver.copy_image_to_encrypted_volume(
            mock.sentinel.ctxt, volume, mock.sentinel.image_service,
            'image-1', **kwargs)

    def _assert_no_device(self):
        """Nothing attached, no os-brick encryptor, no symlink."""
        self.mock_attach.assert_not_called()
        self.mock_attach_encryptor.assert_not_called()
        self.assertNotIn('ln', [cmd[0] for cmd in self.commands])

    def _assert_volume_untouched(self, volume):
        """No qemu-img write, no resize, no format record."""
        self.assertEqual([], [cmd for cmd in self.commands
                              if cmd[:2] == ('qemu-img', 'convert')
                              or cmd[0] == 'truncate'])
        volume.save.assert_not_called()
        self.assertEqual('key-1', volume.encryption_key_id)

    def test_writes_raw_luks_file_without_attaching(self):
        volume = self._encrypted()

        self._copy(volume)

        self._assert_no_device()
        image_path = self.mock_fetch.call_args[0][3]
        self.assertEqual(self.tmp_dir, os.path.dirname(image_path))
        self.mock_fetch.assert_called_once_with(
            mock.sentinel.ctxt, mock.sentinel.image_service, 'image-1',
            image_path, '1M', size=10, run_as_root=True, disable_sparse=False)
        # The volume file is written as LUKS with the volume type's cipher.
        self.assertEqual(
            [('qemu-img', 'convert', '-O', 'luks', '-f', 'raw',
              '-o', 'cipher-alg=aes-256,cipher-mode=xts,ivgen-alg=plain64',
              '--object',
              'secret,id=luks_sec,format=raw,file=%s' % self.key_path,
              '-o', 'key-secret=luks_sec', image_path, self.path)],
            [cmd for cmd in self.commands if cmd[:2] == ('qemu-img',
                                                         'convert')])
        self.assertTrue(self.convert_kwargs['run_as_root'])
        self.mock_check_provider.assert_called_once_with(
            volume, mock.sentinel.ctxt)
        # The passphrase is the hex string of the volume's key, as Nova
        # derives it, in a file only its owner can read.
        self.mock_key_get.assert_called_once_with(mock.sentinel.ctxt, 'key-1')
        self.assertEqual(self.PASSPHRASE, self.key_written)
        self.assertEqual(0o600, self.key_mode)
        self.assertEqual(self.tmp_dir, os.path.dirname(self.key_path))
        # Grown by file length to exactly the volume size.
        self.driver._execute.assert_any_call(
            'truncate', '-s', '10G', self.path, run_as_root=True)
        self.assertEqual(10 * units.Gi, self.file_size)
        self.mock_rw.assert_called_once_with(self.path)
        # Recorded raw, as admin; the key stays.
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)
        volume.obj_as_admin.assert_called_once_with()
        volume.save.assert_called_once_with()
        self.assertEqual('key-1', volume.encryption_key_id)
        # The fetched image and the passphrase file are gone.
        self.assertEqual([], os.listdir(self.tmp_dir))

    def test_probe_before_key_and_download(self):
        """The order: provider, qemu-img probe, key, then the download."""
        volume = self._encrypted()
        calls = mock.Mock()
        calls.attach_mock(self.mock_check_provider, 'provider')
        calls.attach_mock(self.driver._execute, 'execute')
        calls.attach_mock(self.mock_key_get, 'key')
        calls.attach_mock(self.mock_fetch, 'fetch')

        self._copy(volume)

        order = [call for call in calls.mock_calls
                 if call[0] in ('provider', 'execute', 'key', 'fetch')]
        self.assertEqual(['provider', 'execute', 'key', 'fetch'],
                         [call[0] for call in order[:4]])
        self.assertEqual(mock.call.execute('qemu-img', 'create', '-f', 'luks',
                                           '-o', 'help'),
                         order[1])

    def test_disable_sparse_writes_every_block(self):
        self._copy(self._encrypted(), disable_sparse=True)

        self.assertTrue(self.mock_fetch.call_args[1]['disable_sparse'])
        convert = [cmd for cmd in self.commands
                   if cmd[:2] == ('qemu-img', 'convert')][0]
        self.assertEqual(('-S', '0'), convert[4:6])

    def test_file_already_volume_size_not_resized(self):
        """An image that fills the volume exactly with its header."""
        self.file_size = 10 * units.Gi
        volume = self._encrypted()

        self._copy(volume)

        self.assertNotIn('truncate', [cmd[0] for cmd in self.commands])
        self.assertEqual('raw', volume.admin_metadata['format'])

    def test_image_larger_than_volume_refused(self):
        """Cinder's fetch_to_raw refuses an image larger than the volume."""
        self.mock_fetch.side_effect = exception.ImageUnacceptable(
            image_id='image-1',
            reason="Image virtual size is 20GB and doesn't fit in a volume "
                   "of size 10GB.")
        volume = self._encrypted()

        self.assertRaises(exception.ImageUnacceptable, self._copy, volume)

        self.assertEqual(10, self.mock_fetch.call_args[1]['size'])
        self._assert_no_device()
        self._assert_volume_untouched(volume)
        self.assertEqual([], os.listdir(self.tmp_dir))

    def test_image_without_room_for_luks_header_refused(self):
        """A 10G image fits a 10G volume, but not with the LUKS header."""
        self.file_size = 10 * units.Gi + 2068480
        volume = self._encrypted()

        error = self.assertRaises(exception.ImageUnacceptable, self._copy,
                                  volume)

        self.assertIn('LUKS header', str(error))
        self.assertIn('10739486720 bytes', str(error))
        self.assertNotIn('truncate', [cmd[0] for cmd in self.commands])
        volume.save.assert_not_called()
        self.assertEqual([], os.listdir(self.tmp_dir))

    def test_key_manager_failure_is_a_clean_error(self):
        self.mock_key_get.side_effect = castellan_exception.KeyManagerError(
            reason='key manager unreachable')
        volume = self._encrypted()

        error = self.assertRaises(exception.VolumeDriverException,
                                  self._copy, volume)

        self.assertIn('Cannot read the encryption key of volume vol-1',
                      str(error))
        self.assertIn('key manager unreachable', str(error))
        self.mock_fetch.assert_not_called()
        self._assert_no_device()
        self._assert_volume_untouched(volume)
        self.assertEqual([], os.listdir(self.tmp_dir))

    def test_qemu_img_without_luks_refused(self):
        """No LUKS support in qemu-img: refused before key or download."""
        for luks_help in (
                processutils.ProcessExecutionError(
                    exit_code=1,
                    stderr="qemu-img: Unknown file format 'luks'"),
                'Supported luks options:\n  size=<size>   - Virtual disk '
                'size\n'):
            self.luks_help = luks_help
            self.commands = []
            volume = self._encrypted()

            error = self.assertRaises(exception.VolumeDriverException,
                                      self._copy, volume)

            self.assertIn('qemu-img on this cinder-volume host cannot '
                          'create LUKS images', str(error))
            self.assertIn('key-secret, cipher-alg, cipher-mode, ivgen-alg',
                          str(error))
            self.mock_key_get.assert_not_called()
            self.mock_fetch.assert_not_called()
            self._assert_no_device()
            self._assert_volume_untouched(volume)

    def test_convert_failure_removes_temporary_files(self):
        self.convert_error = processutils.ProcessExecutionError(
            exit_code=1, stderr='qemu-img: error while writing')
        volume = self._encrypted()

        self.assertRaises(processutils.ProcessExecutionError, self._copy,
                          volume)

        # The passphrase file existed for qemu-img, and is gone with the
        # fetched image.
        self.assertEqual(self.PASSPHRASE, self.key_written)
        self.assertEqual([], os.listdir(self.tmp_dir))
        self.assertNotIn('truncate', [cmd[0] for cmd in self.commands])
        volume.save.assert_not_called()

    def test_fetch_failure_removes_temporary_files(self):
        self.mock_fetch.side_effect = exception.ImageDownloadFailed(
            image_href='image-1', reason='connection reset')
        volume = self._encrypted()

        self.assertRaises(exception.ImageDownloadFailed, self._copy, volume)

        self.assertEqual([], os.listdir(self.tmp_dir))
        self._assert_volume_untouched(volume)

    # copy_image_to_volume of an encrypted volume's image

    @mock.patch.object(vmstore_nfs.nfs.NfsDriver, 'copy_image_to_volume')
    def test_encrypted_image_copied_as_is(self, mock_parent_copy):
        """The upload of an encrypted volume is copied, then grown as raw.

        Cinder's NFS copy resizes the file with qemu-img without a format,
        which opens the LUKS image without its key and fails.
        """
        self.file_size = 1 * units.Gi
        volume = self._encrypted()

        self.driver.copy_image_to_volume(mock.sentinel.ctxt, volume,
                                         mock.sentinel.image_service,
                                         'image-1')

        mock_parent_copy.assert_not_called()
        self.mock_fetch.assert_called_once_with(
            mock.sentinel.ctxt, mock.sentinel.image_service, 'image-1',
            self.path, '1M', size=10, run_as_root=True, disable_sparse=False)
        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '10G', self.path, run_as_root=True)
        self.mock_rw.assert_called_once_with(self.path)
        self.assertEqual({'format': 'raw'}, volume.admin_metadata)
        self.assertEqual('key-1', volume.encryption_key_id)
        self.mock_key_get.assert_not_called()
        self._assert_no_device()

    # copy_volume_to_image of an encrypted volume

    def _upload(self, volume):
        self.driver.copy_volume_to_image(
            mock.sentinel.ctxt, volume, mock.sentinel.image_service,
            {'id': 'image-2', 'disk_format': 'raw',
             'container_format': 'bare'})

    def test_upload_sends_raw_luks_file_as_is(self):
        """Cinder's NFS upload reads the file: no device, no encryptor."""
        self.mock_qemu_img_info.return_value = mock.Mock(
            file_format='raw', backing_file=None)
        volume = self._encrypted()

        with mock.patch.object(vmstore_nfs.volume_utils,
                               'upload_volume') as upload:
            self._upload(volume)

        upload.assert_called_once_with(
            mock.sentinel.ctxt, mock.sentinel.image_service,
            {'id': 'image-2', 'disk_format': 'raw',
             'container_format': 'bare'},
            self.path, volume, run_as_root=True)
        self.assertEqual([], self.commands)
        self._assert_no_device()

    def test_upload_of_never_attached_volume_refused(self):
        """The qcow2 placeholder cannot be read without the key."""
        self.mock_qemu_img_info.return_value = mock.Mock(
            file_format='qcow2', backing_file=None)
        self.convert_error = processutils.ProcessExecutionError(
            exit_code=1, stderr="qemu-img: Could not open 'volume-1': "
                                "Parameter 'encrypt.key-secret' is required "
                                "for cipher")
        volume = self._encrypted()

        with mock.patch.object(vmstore_nfs.volume_utils,
                               'upload_volume') as upload:
            error = self.assertRaises(exception.InvalidVolume, self._upload,
                                      volume)

        self.assertIn('encrypted volume vol-1 has never been attached',
                      str(error))
        upload.assert_not_called()
        self.assertEqual([], self.commands)

    def test_upload_of_unencrypted_volume_not_probed_again(self):
        self.mock_qemu_img_info.return_value = mock.Mock(
            file_format='raw', backing_file=None)
        volume = self._encrypted()
        volume.encryption_key_id = None

        with mock.patch.object(vmstore_nfs.volume_utils,
                               'upload_volume') as upload:
            self._upload(volume)

        upload.assert_called_once()
        self.mock_qemu_img_info.assert_called_once_with(self.path,
                                                        'volume-1')


class VmstoreNfsDriverOnlineExtendStatsTestCase(_ExtendTestBase):
    """Volume stats advertise online extend (VMTS-243)."""

    @mock.patch('cinder.objects.VolumeList.get_all_by_host', return_value=[])
    def test_update_volume_stats_reports_online_extend(self, mock_get_volumes):
        self.driver._mounted_shares = ['192.168.1.1:/tintri/test_share']
        self.driver._execute.return_value = ('4096 26214400 13107200', '')
        self._patch_driver('_ensure_shares_mounted')
        self._patch_driver('_get_mount_point_for_share',
                           return_value='/mnt/share')
        self._patch_driver('_scan_share', return_value=(0, 0))

        self.driver._update_volume_stats()

        self.assertTrue(
            self.driver._stats['pools'][0]['online_extend_support'])


class VmstoreNfsDriverMigrateVolumeTestCase(_ExtendTestBase):
    """Driver-assisted volume migration (VME-29).

    Cinder's generic migration byte-copies the file into a volume the
    destination creates: it cut qcow2 files at the volume size and left a
    qcow2 record on raw data (lab, 2026-11-19). Within one VMstore share
    nothing needs copying; elsewhere a qcow2 file must not be byte-copied.
    """

    SHARE = '192.168.1.1:/tintri/test_share'
    OTHER = '192.168.1.2:/tintri/other_share'

    def _host(self, pool, **capabilities):
        caps = {'vendor_name': self.driver.vendor_name}
        caps.update(capabilities)
        return {'host': 'host-b@vmstore-b#%s' % pool, 'capabilities': caps}

    def _migrate(self, host):
        return self.driver.migrate_volume(mock.sentinel.ctxt,
                                          self._volume(attachments=[]), host)

    def test_same_share_moves_without_copy(self):
        moved, update = self._migrate(self._host(self.SHARE))

        self.assertTrue(moved)
        self.assertIsNone(update)
        self.mock_qemu_img_info.assert_not_called()
        self.driver._execute.assert_not_called()

    def test_same_share_qcow2_volume_moves_without_copy(self):
        """The file stays where it is, so its format and record stay right."""
        self.mock_recorded_format.return_value = 'qcow2'

        moved, update = self._migrate(self._host(self.SHARE))

        self.assertTrue(moved)
        self.mock_qemu_img_info.assert_not_called()

    def test_other_share_qcow2_file_is_refused(self):
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        exc = self.assertRaises(
            exception.VolumeMigrationFailed, self._migrate,
            self._host(self.OTHER, vmstore_qcow2_volumes=False))

        self.assertIn('qcow2', str(exc))
        self.assertIn('vol-1', str(exc))

    def test_other_share_raw_file_to_raw_destination_uses_generic_copy(self):
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)

        moved, update = self._migrate(
            self._host(self.OTHER, vmstore_qcow2_volumes=False))

        self.assertFalse(moved)
        self.assertIsNone(update)

    def test_other_share_raw_file_to_qcow2_destination_is_refused(self):
        """The destination would create qcow2 and record it over raw data."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)

        self.assertRaises(
            exception.VolumeMigrationFailed, self._migrate,
            self._host(self.OTHER, vmstore_qcow2_volumes=True))

    def test_destination_without_format_capability_is_refused(self):
        """An older driver does not say which format it creates."""
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)

        self.assertRaises(exception.VolumeMigrationFailed, self._migrate,
                          self._host(self.OTHER))

    def test_guest_written_qcow2_header_on_raw_volume_counts_as_raw(self):
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)
        self.mock_recorded_format.return_value = 'raw'

        moved, _update = self._migrate(
            self._host(self.OTHER, vmstore_qcow2_volumes=False))

        self.assertFalse(moved)

    def test_same_pool_name_on_another_driver_is_not_a_noop(self):
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)

        moved, _update = self._migrate(self._host(
            self.SHARE, vendor_name='Other', vmstore_qcow2_volumes=False))

        self.assertFalse(moved)

    def test_unreadable_file_is_refused(self):
        self.mock_qemu_img_info.side_effect = (
            processutils.ProcessExecutionError('boom'))

        self.assertRaises(
            exception.VolumeMigrationFailed, self._migrate,
            self._host(self.OTHER, vmstore_qcow2_volumes=False))

    def _pool_stats(self):
        self.driver._mounted_shares = [self.SHARE]
        self.driver._execute.return_value = ('4096 26214400 13107200', '')
        self._patch_driver('_ensure_shares_mounted')
        self._patch_driver('_get_mount_point_for_share',
                           return_value='/mnt/share')
        self._patch_driver('_scan_share', return_value=(0, 0))
        with mock.patch('cinder.objects.VolumeList.get_all_by_host',
                        return_value=[]):
            self.driver._update_volume_stats()
        return self.driver._stats['pools'][0]

    def test_stats_report_the_format_new_volumes_get(self):
        self.assertIs(False, self._pool_stats()['vmstore_qcow2_volumes'])

    def test_stats_report_raw_with_the_option_true(self):
        """New volumes are raw whatever the option says (VME-37).

        Required: a 3.0.12 migrate_volume source refuses to send a raw
        volume to a destination that does not report False.
        """
        self.configuration.vmstore_qcow2_volumes = True

        self.assertIs(False, self._pool_stats()['vmstore_qcow2_volumes'])


class VmstoreNfsDriverRevertToSnapshotTestCase(_ExtendTestBase):
    """revert_to_snapshot (VME-29).

    Cinder's generic revert copies exactly the volume size: byte-exact for
    a raw file, but it cut a qcow2 file short (lab, PCD 2026.8). Some Cinder
    builds' NFS revert needs a snapshot info file and always failed (lab,
    PCD 2026.12).
    """

    def setUp(self):
        super().setUp()
        self.volume = self._volume(attachments=[])
        self.snapshot = mock.Mock(id='snap-1')

    def test_raw_file_goes_to_cinder_generic_copy(self):
        self.mock_qemu_img_info.return_value = _img_info('raw', 10)

        self.assertRaises(NotImplementedError, self.driver.revert_to_snapshot,
                          None, self.volume, self.snapshot)

        self.mock_qemu_img_info.assert_called_once_with(self.path, 'volume-1')
        self.driver._execute.assert_not_called()

    def test_qcow2_file_is_refused_before_it_is_touched(self):
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        exc = self.assertRaises(exception.VolumeDriverException,
                                self.driver.revert_to_snapshot,
                                None, self.volume, self.snapshot)

        self.assertIn('its file is qcow2', str(exc))
        self.assertIn('snap-1', str(exc))
        self.driver._execute.assert_not_called()

    def test_qcow2_file_recorded_raw_is_refused(self):
        """The header decides: a qcow2 file recorded raw would be cut too."""
        self.mock_recorded_format.return_value = 'raw'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 10)

        self.assertRaises(exception.VolumeDriverException,
                          self.driver.revert_to_snapshot,
                          None, self.volume, self.snapshot)

    def test_unreadable_file_is_refused(self):
        self.mock_qemu_img_info.side_effect = (
            exception.RemoteFSInvalidBackingFile(path=self.path,
                                                 backing_file='x'))

        exc = self.assertRaises(exception.VolumeDriverException,
                                self.driver.revert_to_snapshot,
                                None, self.volume, self.snapshot)

        self.assertIn('cannot be read', str(exc))

    def test_overrides_the_nfs_revert_of_the_parent_class(self):
        """Never the parent's revert, which needs a snapshot info file."""
        self.assertIn('revert_to_snapshot',
                      vmstore_nfs.VmstoreNfsDriver.__dict__)


class VmstoreNfsDriverEncryptedVolumeTestCase(_ExtendTestBase):
    """Encrypted volumes are raw whatever their record says (VME-48).

    Cinder creates an encrypted volume as a small qcow2 file with LUKS
    inside. On attach, Nova's cryptsetup isLuks check fails on that file
    and Nova luksFormats it into a raw LUKS file of the file's size (lab,
    PCD 2026.12). So the file is handled as raw: grown to the volume size
    before attach, so that Nova formats a full-size file, and grown with
    truncate on extend. Cinder records raw for it, but drivers before
    3.0.12 recorded qcow2 when vmstore_qcow2_volumes was True, so the
    record does not decide. A raw LUKS file probes raw.
    """

    OTHER = '192.168.1.2:/tintri/other_share'
    # Length of the file Cinder creates for a 1G encrypted volume (lab).
    NEW_FILE = 2359296
    # LUKS payload of that file once Nova has luksFormatted it (lab).
    SMALL_PAYLOAD = 262144

    def setUp(self):
        super().setUp()
        self._patch_driver('_get_share_path',
                           return_value='192.168.1.1:/tintri/test_share')
        # What Cinder records for an encrypted volume on a raw backend.
        self.mock_recorded_format.return_value = 'raw'

    def _encrypted(self, **kwargs):
        volume = self._volume(**kwargs)
        volume['encryption_key_id'] = 'key-1'
        return volume

    def _connect(self, volume):
        return self.driver.initialize_connection(volume, {'host': 'compute'})

    def _raw_luks_info(self):
        """What Cinder's qemu_img_info returns for a raw LUKS file."""
        return mock.Mock(file_format='raw', virtual_size=self.SMALL_PAYLOAD)

    # _volume_file_format

    def test_recorded_raw_probe_qcow2_is_raw(self):
        """The qcow2 file Cinder creates is handed to Nova as raw."""
        self.assertEqual('raw', self.driver._volume_file_format(
            self._encrypted(attachments=[]), 'qcow2'))

    def test_attached_as_raw_without_a_record_is_raw(self):
        self.mock_recorded_format.return_value = None
        volume = self._encrypted(attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs', 'format': 'raw'})])

        self.assertEqual('raw',
                         self.driver._volume_file_format(volume, 'qcow2'))

    def test_probe_raw_is_raw(self):
        """A raw LUKS file probes raw (Cinder maps luks to raw)."""
        self.assertEqual('raw', self.driver._volume_file_format(
            self._encrypted(attachments=[]), 'raw'))

    def test_probe_luks_recorded_raw_is_raw(self):
        """Should a probe ever say luks, the raw record still decides."""
        self.assertEqual('raw', self.driver._volume_file_format(
            self._encrypted(attachments=[]), 'luks'))

    def test_recorded_qcow2_probe_qcow2_is_raw(self):
        """Older drivers recorded qcow2 with vmstore_qcow2_volumes on."""
        self.mock_recorded_format.return_value = 'qcow2'

        self.assertEqual('raw', self.driver._volume_file_format(
            self._encrypted(attachments=[]), 'qcow2'))

    def test_any_record_and_probe_is_raw(self):
        """The key decides, whatever the record or the probe says."""
        for recorded in ('raw', 'qcow2', None):
            self.mock_recorded_format.return_value = recorded
            for probed in ('raw', 'qcow2', 'luks'):
                self.assertEqual('raw', self.driver._volume_file_format(
                    self._encrypted(attachments=[]), probed),
                    (recorded, probed))

    def test_unencrypted_recorded_raw_probe_qcow2_stays_raw(self):
        self.assertEqual('raw', self.driver._volume_file_format(
            self._volume(attachments=[]), 'qcow2'))

    def test_unencrypted_recorded_qcow2_probe_qcow2_stays_qcow2(self):
        for recorded in ('qcow2', None):
            self.mock_recorded_format.return_value = recorded
            self.assertEqual('qcow2', self.driver._volume_file_format(
                self._volume(attachments=[]), 'qcow2'), recorded)

    # initialize_connection

    def _assert_new_file_attaches_as_raw(self, recorded):
        """Nova then luksFormats a 1G file, not a 2.3 MB one.

        The qcow2 virtual size (1G) is not used: the file length is.
        """
        self.mock_recorded_format.return_value = recorded
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        # attach check, locked re-check, grow, verify
        self.mock_raw_file_size.side_effect = [
            self.NEW_FILE, self.NEW_FILE, self.NEW_FILE, 1 * units.Gi]

        info = self._connect(self._encrypted(size=1, attachments=[]))

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '1G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()
        self.assertEqual('raw', info['data']['format'])
        self.assertTrue(info['data']['encrypted'])

    def test_attach_grows_new_file_recorded_raw_and_reports_raw(self):
        self._assert_new_file_attaches_as_raw('raw')

    def test_attach_grows_new_file_recorded_qcow2_and_reports_raw(self):
        """The case of a backend that ran with vmstore_qcow2_volumes on."""
        self._assert_new_file_attaches_as_raw('qcow2')

    def test_attach_grows_new_file_without_a_record_and_reports_raw(self):
        self._assert_new_file_attaches_as_raw(None)

    def test_unencrypted_qcow2_attach_is_unchanged(self):
        """Reported qcow2, sized by its virtual size, not grown."""
        self.mock_recorded_format.return_value = 'qcow2'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.return_value = self.NEW_FILE

        info = self._connect(self._volume(size=1, attachments=[]))

        self.driver._execute.assert_not_called()
        self.mock_resize_image.assert_not_called()
        self.assertEqual('qcow2', info['data']['format'])
        self.assertFalse(info['data']['encrypted'])

    def test_attach_raw_luks_file_smaller_than_volume_is_grown(self):
        """A file Nova already formatted at its small size is grown too.

        The file length is compared, not the LUKS payload qemu-img reports.
        """
        self.mock_qemu_img_info.return_value = self._raw_luks_info()
        self.mock_raw_file_size.side_effect = [
            self.NEW_FILE, self.NEW_FILE, self.NEW_FILE, 1 * units.Gi]

        info = self._connect(self._encrypted(size=1, attachments=[]))

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '1G', self.path, run_as_root=True)
        self.assertEqual('raw', info['data']['format'])
        self.assertTrue(info['data']['encrypted'])

    def test_attach_full_size_file_is_not_touched(self):
        self.mock_qemu_img_info.return_value = self._raw_luks_info()
        self.mock_raw_file_size.return_value = 1 * units.Gi

        info = self._connect(self._encrypted(size=1, attachments=[]))

        self.driver._execute.assert_not_called()
        self.assertEqual('raw', info['data']['format'])

    def test_raw_luks_file_probes_raw_through_cinder(self):
        """Cinder's qemu_img_info reports a LUKS file as raw.

        The driver's _qemu_img_info is NfsDriver's, run here with qemu-img
        answering as it does for a raw LUKS file, whatever the format
        inspector says first.
        """
        def qemu_img(*cmd, **kwargs):
            fmt = cmd[cmd.index('-f') + 1]
            size = self.SMALL_PAYLOAD if fmt == 'luks' else self.NEW_FILE
            return ('{"filename": "%s", "format": "%s", "virtual-size": %d}'
                    % (self.path, fmt, size), '')

        self.mock_qemu_img_info.side_effect = (
            lambda path, name: vmstore_nfs.nfs.NfsDriver._qemu_img_info(
                self.driver, path, name))
        for inspected in ('raw', 'luks'):
            self.driver._execute.reset_mock()
            self.mock_raw_file_size.side_effect = [
                self.NEW_FILE, self.NEW_FILE, self.NEW_FILE, 1 * units.Gi]
            with mock.patch(
                    'cinder.privsep.format_inspector.get_format_if_safe',
                    return_value=inspected), \
                    mock.patch('cinder.utils.execute', side_effect=qemu_img):
                info = self._connect(self._encrypted(size=1, attachments=[]))

            self.assertEqual('raw', info['data']['format'], inspected)
            self.driver._execute.assert_called_once_with(
                'truncate', '-s', '1G', self.path, run_as_root=True)

    # extend_volume

    def test_detached_extend_of_new_volume_is_grown_as_raw(self):
        """No refusal: the never-attached file is a placeholder."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [self.NEW_FILE, 2 * units.Gi]
        volume = self._encrypted(size=1, attach_status='detached',
                                 attachments=[])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()

    def test_detached_extend_of_new_file_recorded_qcow2_is_grown_as_raw(
            self):
        """Not qemu-img resize, which needs the LUKS secret."""
        self.mock_recorded_format.return_value = 'qcow2'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [self.NEW_FILE, 2 * units.Gi]
        volume = self._encrypted(size=1, attach_status='detached',
                                 attachments=[])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)
        self.mock_resize_image.assert_not_called()

    def test_detached_extend_of_raw_luks_is_grown(self):
        self.mock_qemu_img_info.return_value = self._raw_luks_info()
        self.mock_raw_file_size.side_effect = [1 * units.Gi, 2 * units.Gi]
        volume = self._encrypted(size=1, attach_status='detached',
                                 attachments=[])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)

    def test_attached_extend_of_raw_luks_is_grown_without_nova(self):
        self.mock_qemu_img_info.return_value = self._raw_luks_info()
        self.mock_raw_file_size.side_effect = [1 * units.Gi, 2 * units.Gi]
        volume = self._encrypted(size=1, attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs', 'format': 'raw'})])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)
        self.mock_get_server.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_attached_extend_of_qcow2_probe_is_grown_as_raw(self):
        """No refusal for a file that probes qcow2 and is recorded raw."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [1 * units.Gi, 2 * units.Gi]
        volume = self._encrypted(size=1, attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs', 'format': 'raw'})])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)
        self.mock_get_server.assert_not_called()
        self.mock_resize_image.assert_not_called()

    def test_attached_extend_of_file_recorded_qcow2_is_grown_as_raw(self):
        """Even attached as qcow2 (3.0.11): raw path, no Nova check."""
        self.mock_recorded_format.return_value = 'qcow2'
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        self.mock_raw_file_size.side_effect = [self.NEW_FILE, 2 * units.Gi]
        volume = self._encrypted(size=1, attachments=[_attachment(
            connection_info={'driver_volume_type': 'nfs',
                             'format': 'qcow2'})])

        self.driver.extend_volume(volume, 2)

        self.driver._execute.assert_called_once_with(
            'truncate', '-s', '2G', self.path, run_as_root=True)
        self.mock_get_server.assert_not_called()
        self.mock_resize_image.assert_not_called()

    # migrate_volume, revert_to_snapshot, clones

    def test_migrate_to_another_share_uses_generic_copy(self):
        """Handled as raw, so Cinder's generic migration copies it."""
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)
        host = {'host': 'host-b@vmstore-b#%s' % self.OTHER,
                'capabilities': {'vendor_name': self.driver.vendor_name,
                                 'vmstore_qcow2_volumes': False}}

        for recorded in ('raw', 'qcow2', None):
            self.mock_recorded_format.return_value = recorded
            self.assertEqual((False, None), self.driver.migrate_volume(
                mock.sentinel.ctxt, self._encrypted(attachments=[]), host),
                recorded)

    def test_revert_of_new_volume_uses_cinder_generic_copy(self):
        """Not refused: the never-attached qcow2 file holds no guest data.

        Decided before the header is read, whatever the record says.
        """
        self.mock_qemu_img_info.return_value = _img_info('qcow2', 1)

        for recorded in ('raw', 'qcow2', None):
            self.mock_recorded_format.return_value = recorded
            self.assertRaises(NotImplementedError,
                              self.driver.revert_to_snapshot, None,
                              self._encrypted(attachments=[]),
                              mock.Mock(id='snap-1'))
        self.driver._execute.assert_not_called()
        self.mock_qemu_img_info.assert_not_called()

    def test_revert_of_raw_luks_uses_cinder_generic_copy(self):
        self.mock_qemu_img_info.return_value = self._raw_luks_info()

        self.assertRaises(NotImplementedError,
                          self.driver.revert_to_snapshot, None,
                          self._encrypted(attachments=[]),
                          mock.Mock(id='snap-1'))
        self.driver._execute.assert_not_called()

    def test_clone_inherits_raw_record_and_is_handled_as_raw(self):
        clone = mock.MagicMock(id='vol-new', admin_metadata={},
                               encryption_key_id='key-2',
                               volume_attachment=[])

        self.driver._inherit_volume_format(clone, self._encrypted())

        self.assertEqual('raw', clone.admin_metadata['format'])
        self.assertEqual('raw',
                         self.driver._volume_file_format(clone, 'qcow2'))


class VmstoreNfsDriverSourceBackendTestCase(_ExtendTestBase):
    """Which backend holds a snapshot's source volume (VME-48).

    The host part of the source volume's provider_location is compared
    with nas_host strings: this backend's, then each enabled backend's.
    """

    def setUp(self):
        super().setUp()
        self.real_find = vmstore_nfs.utils.find_backend_config_by_nas_host
        self.mock_find = self._patch(vmstore_nfs.utils,
                                     'find_backend_config_by_nas_host',
                                     return_value=None)

    @staticmethod
    def _snapshot(provider_location):
        snapshot = mock.MagicMock()
        snapshot.__getitem__.side_effect = {'name': 'snapshot-1'}.get
        snapshot.volume.provider_location = provider_location
        return snapshot

    def _source(self, provider_location):
        return self.driver._get_source_backend_info(
            self._snapshot(provider_location))

    def test_parse_provider_location(self):
        parse = self.driver._parse_provider_location
        for location, expected in (
                ('192.168.1.1:/tintri/share', ('192.168.1.1', '/tintri/share')),
                ('vmstore.example.com:/tintri/a:b',
                 ('vmstore.example.com', '/tintri/a:b')),
                ('[2001:db8::10]:/tintri/share', ('[2001:db8::10]', '/tintri/share')),
                ('[fe80::1%eth0]:/share', ('[fe80::1%eth0]', '/share')),
                ('2001:db8::10:/tintri/share', ('2001:db8::10', '/tintri/share')),
                ('host:/', ('host', '/'))):
            self.assertEqual(expected, parse(location), location)
        for location in (None, '', 'host', 'host:share', ':/share',
                         '[2001:db8::10:/share', '2001:db8::10]:/share'):
            self.assertEqual((None, None), parse(location), location)

    def test_same_nas_host_is_this_backend(self):
        self.assertEqual((None, None),
                         self._source('192.168.1.1:/tintri/test_share'))
        self.mock_find.assert_not_called()

    def test_other_nas_host_with_a_section_is_cross_backend(self):
        self.mock_find.return_value = mock.sentinel.config

        result = self._source('192.168.1.2:/tintri/other_share')

        self.assertEqual(
            (mock.sentinel.config, '192.168.1.2:/tintri/other_share'), result)
        self.mock_find.assert_called_once_with('192.168.1.2')

    def test_other_nas_host_without_a_section_warns_and_uses_this_one(self):
        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            result = self._source('192.168.1.2:/tintri/other_share')

        self.assertEqual((None, None), result)
        mock_log.warning.assert_called_once()
        mock_log.error.assert_not_called()

    def test_bracketed_ipv6_same_nas_host_is_this_backend(self):
        self.driver.nas_host = '[2001:db8::10]'

        self.assertEqual((None, None),
                         self._source('[2001:db8::10]:/tintri/test_share'))
        self.mock_find.assert_not_called()

    def test_ipv6_other_nas_host_is_looked_up_whole(self):
        self.mock_find.return_value = mock.sentinel.config
        for location, host in (('[2001:db8::20]:/tintri/other', '[2001:db8::20]'),
                               ('2001:db8::20:/tintri/other', '2001:db8::20')):
            self.mock_find.reset_mock()

            result = self._source(location)

            self.assertEqual((mock.sentinel.config, location), result)
            self.mock_find.assert_called_once_with(host)

    def test_missing_enabled_backends_is_no_other_section(self):
        """Single-backend configuration: no TypeError, this backend."""
        self.mock_find.side_effect = self.real_find
        self.override_config('enabled_backends', None)

        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            result = self._source('192.168.1.2:/tintri/other_share')

        self.assertEqual((None, None), result)
        mock_log.warning.assert_called_once()

    def test_unparseable_provider_location_warns_and_uses_this_one(self):
        for location in ('192.168.1.2', '[2001:db8::20:/tintri/other'):
            with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
                result = self._source(location)

            self.assertEqual((None, None), result, location)
            mock_log.warning.assert_called_once()
            mock_log.error.assert_not_called()
        self.mock_find.assert_not_called()


class VmstoreNfsDriverTempCloneCleanupTestCase(_ExtendTestBase):
    """A failed create never leaves its temporary clone directory (VMTS-225).

    The directory is a clone reference on the array: while it exists, the
    snapshot it was cloned from cannot be deleted (ERR-API-3107).
    """

    def setUp(self):
        super(VmstoreNfsDriverTempCloneCleanupTestCase, self).setUp()
        self.mnt = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.mnt, ignore_errors=True)
        self.driver.nas_path = '/tintri/test_share'
        self._patch_driver('_get_mount_point_for_share', return_value=self.mnt)
        self._patch_driver('_get_share_path',
                           return_value='192.168.1.1:/tintri/test_share')
        self._patch_driver('_wait_for_snapshot', return_value='snap-uuid')
        self.volume = _FakeVolume(id='vol-new', name='volume-vol-new',
                                  name_id='vol-new', size=10)
        self.snapshot = mock.MagicMock()
        self.snapshot.__getitem__.side_effect = {
            'name': 'snapshot-1', 'volume_name': 'volume-src'}.__getitem__
        self.temp_dir = os.path.join(self.mnt, 'snapshot-1-vol-vol-new')

    def _clone_creates_dir(self, *args, **kwargs):
        """What the array does: a directory holding the cloned file."""
        os.mkdir(self.temp_dir)
        with open(os.path.join(self.temp_dir, 'volume-src'), 'w') as f:
            f.write('data')

    def _from_snapshot(self):
        self.driver._create_volume_from_snapshot_same_backend(
            self.volume, self.snapshot, 'lock')

    def test_success_moves_file_and_removes_dir(self):
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        self._from_snapshot()

        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))
        self.assertFalse(os.path.exists(self.temp_dir))

    def test_db_error_reading_volume_name_happens_before_clone(self):
        """The reported failure: snapshot['volume_name'] needs the DB."""
        self.snapshot.__getitem__.side_effect = {
            'name': 'snapshot-1'}.__getitem__   # KeyError for volume_name

        self.assertRaises(KeyError, self._from_snapshot)
        self.driver.vmstore.clones.create.assert_not_called()
        self.assertEqual([], os.listdir(self.mnt))

    def test_clone_request_failure_after_dir_created_removes_dir(self):
        def clone_then_fail(*args, **kwargs):
            self._clone_creates_dir()
            raise api.VmstoreException(code='ERR-API-3206')
        self.driver.vmstore.clones.create.side_effect = clone_then_fail

        self.assertRaises(api.VmstoreException, self._from_snapshot)
        self.assertEqual([], os.listdir(self.mnt))

    def test_rename_failure_removes_dir(self):
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        with mock.patch.object(vmstore_nfs.os, 'rename',
                               side_effect=OSError('EIO')):
            self.assertRaises(OSError, self._from_snapshot)
        self.assertEqual([], os.listdir(self.mnt))

    def test_any_exception_after_clone_removes_dir(self):
        """Not only OSError: a DB or API error is cleaned up too."""
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        with mock.patch.object(vmstore_nfs.os, 'rename',
                               side_effect=RuntimeError('db gone')):
            self.assertRaises(RuntimeError, self._from_snapshot)
        self.assertEqual([], os.listdir(self.mnt))

    def test_failed_cleanup_is_logged_and_original_error_raised(self):
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        with mock.patch.object(vmstore_nfs.os, 'rename',
                               side_effect=OSError('EIO')), \
                mock.patch.object(vmstore_nfs.shutil, 'rmtree',
                                  side_effect=OSError('EBUSY')), \
                mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            error = self.assertRaises(OSError, self._from_snapshot)

        self.assertEqual('EIO', str(error))
        logged = [c[0][1] for c in mock_log.error.call_args_list
                  if len(c[0]) > 1 and isinstance(c[0][1], dict)]
        self.assertTrue(any(d.get('dir') == self.temp_dir
                            and 'rm_err' in d for d in logged))

    def test_rmdir_failure_after_move_does_not_fail_create(self):
        """The file is in place; an empty directory is not a clone."""
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        with mock.patch.object(vmstore_nfs.os, 'rmdir',
                               side_effect=OSError('EBUSY')), \
                mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self._from_snapshot()

        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))
        mock_log.warning.assert_called_once()

    def test_clone_of_volume_failure_removes_dir(self):
        src = _FakeVolume(id='vol-src', name='volume-src', size=10)
        temp_dir = os.path.join(self.mnt, 'clone-volume-src-vol-new')

        def clone_then_fail(*args, **kwargs):
            os.mkdir(temp_dir)
            open(os.path.join(temp_dir, 'volume-src'), 'w').close()
            raise api.VmstoreException(code='ERR-API-3206')
        self.driver.vmstore.snapshots.create.return_value = [
            {'uuid': {'uuid': 'snap-uuid'}}]
        self.driver.vmstore.clones.create.side_effect = clone_then_fail
        vd = [{'vmUuid': {'uuid': 'vm-1'}, 'vmName': 'vm',
               'instanceUuid': 'inst'}]

        self.assertRaises(api.VmstoreException,
                          self.driver._create_cloned_volume_locked,
                          self.volume, src, vd, 'lock')
        self.assertEqual([], os.listdir(self.mnt))

    def test_cross_backend_move_failure_removes_source_dir(self):
        src_mnt = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, src_mnt, ignore_errors=True)
        temp_dir = os.path.join(src_mnt, 'snapshot-1-vol-vol-new')
        self.driver._get_mount_point_for_share.side_effect = (
            lambda share: src_mnt if share == 'src-share' else self.mnt)
        self._patch_driver('_ensure_share_mounted')
        source_proxy = mock.Mock()
        source_proxy.clones.create.side_effect = (
            lambda payload: (os.mkdir(temp_dir), open(
                os.path.join(temp_dir, 'volume-src'), 'w').close()))
        source_config = mock.Mock(nas_host='10.0.0.2',
                                  nas_share_path='/tintri/src')

        with mock.patch.object(vmstore_nfs.shutil, 'move',
                               side_effect=OSError('EXDEV copy failed')):
            self.assertRaises(OSError, self.driver._clone_on_source_move_file,
                              self.volume, self.snapshot, source_config,
                              'src-share', source_proxy, 'lock')
        self.assertEqual([], os.listdir(src_mnt))

    def _replicate(self, wait_side_effect=None, create_file=True,
                   task_answers=None):
        """Remote clone; task_answers runs the real task wait on them."""
        clone_dir = os.path.join(self.mnt, 'clone-dst-vol-new')

        def task(payload):
            os.mkdir(clone_dir)
            if create_file:
                open(os.path.join(clone_dir, 'volume-src'), 'w').close()
            return {'uuid': {'uuid': 'task-1'}}
        source_proxy = mock.Mock()
        source_proxy.virtual_machines.create.side_effect = task
        source_proxy.tasks.getTaskById.side_effect = task_answers
        self.configuration.vmstore_task_timeout = 10
        self.configuration.vmstore_task_poll_interval = 1
        if task_answers is None:
            wait = mock.patch.object(vmstore_nfs.utils,
                                     'wait_for_task_completion',
                                     side_effect=wait_side_effect)
        else:
            wait = mock.patch.object(vmstore_nfs.utils, 'time',
                                     **{'monotonic.return_value': 0.0})
        with wait:
            self.driver._replicate_and_clone_volume(
                self.volume, self.snapshot, mock.Mock(nas_host='10.0.0.2'),
                source_proxy, [{'id': 'repl-1'}], 'lock')
        return clone_dir

    def test_replication_success_moves_file(self):
        clone_dir = self._replicate()
        self.assertFalse(os.path.exists(clone_dir))
        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))

    def test_replication_missing_file_after_task_removes_dir(self):
        self.assertRaises(api.VmstoreException, self._replicate,
                          create_file=False)
        self.assertEqual([], os.listdir(self.mnt))

    def test_replication_task_not_finished_keeps_dir_and_logs_it(self):
        """The array may still be writing: do not remove, ask for cleanup."""
        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            self.assertRaises(Exception, self._replicate,
                              wait_side_effect=Exception('timeout'))
        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'clone-dst-vol-new')))
        self.assertTrue(any(
            c[0][1].get('dir', '').endswith('clone-dst-vol-new')
            for c in mock_log.error.call_args_list
            if len(c[0]) > 1 and isinstance(c[0][1], dict)))

    def test_replication_task_success_moves_file(self):
        clone_dir = self._replicate(task_answers=[
            {'state': 'RUNNING', 'jobDone': False},
            {'state': 'SUCCESS', 'jobDone': True}])

        self.assertFalse(os.path.exists(clone_dir))
        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))

    def test_replication_task_failed_raises_and_keeps_dir(self):
        """A failed task is not a success, even with a file in place (VME-48).

        The file the array left is not moved into the volume, and the
        directory is left with the ERROR asking to remove it.
        """
        failed = {'state': 'FAILED', 'jobDone': True,
                  'progressDescription': 'Remote clone operation has failed.'}
        with mock.patch.object(vmstore_nfs, 'LOG') as mock_log:
            error = self.assertRaises(api.VmstoreException, self._replicate,
                                      task_answers=[failed])

        self.assertEqual('TaskFailed', error.code)
        self.assertFalse(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))
        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'clone-dst-vol-new', 'volume-src')))
        self.assertTrue(any(
            c[0][1].get('dir', '').endswith('clone-dst-vol-new')
            for c in mock_log.error.call_args_list
            if len(c[0]) > 1 and isinstance(c[0][1], dict)))

    def test_replication_task_unreadable_raises_and_keeps_dir(self):
        error = self.assertRaises(api.VmstoreException, self._replicate,
                                  task_answers=[None])

        self.assertEqual('TaskUnreadable', error.code)
        self.assertFalse(os.path.exists(
            os.path.join(self.mnt, 'volume-vol-new')))
        self.assertTrue(os.path.exists(
            os.path.join(self.mnt, 'clone-dst-vol-new')))


class VmstoreNfsDriverFromSnapshotProviderIdTestCase(_ExtendTestBase):
    """Same-backend create from snapshot clones provider_id (VME-48).

    3.0.12 records the VMstore snapshot UUID in provider_id at create;
    snapshots from older drivers have none and are found by name.
    """

    def setUp(self):
        super(VmstoreNfsDriverFromSnapshotProviderIdTestCase, self).setUp()
        self.mnt = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.mnt, ignore_errors=True)
        self.driver.nas_path = '/tintri/test_share'
        self._patch_driver('_get_mount_point_for_share', return_value=self.mnt)
        self._patch_driver('_get_share_path',
                           return_value='192.168.1.1:/tintri/test_share')
        self.mock_wait = self._patch_driver('_wait_for_snapshot',
                                            return_value='by-name-uuid')
        self.volume = _FakeVolume(id='vol-new', name='volume-vol-new',
                                  name_id='vol-new', size=10)
        self.temp_dir = os.path.join(self.mnt, 'snapshot-1-vol-vol-new')

    @staticmethod
    def _snapshot(provider_id):
        snapshot = mock.MagicMock()
        snapshot.provider_id = provider_id
        snapshot.__getitem__.side_effect = {
            'name': 'snapshot-1', 'volume_name': 'volume-src'}.__getitem__
        return snapshot

    def _clone_creates_dir(self, *args, **kwargs):
        os.mkdir(self.temp_dir)
        open(os.path.join(self.temp_dir, 'volume-src'), 'w').close()

    def _from_snapshot(self, provider_id):
        self.driver._create_volume_from_snapshot_same_backend(
            self.volume, self._snapshot(provider_id), 'lock')

    def _assert_cloned(self, snap_uuid):
        """The clone request is the one sent before 3.0.12."""
        self.driver.vmstore.clones.create.assert_called_once_with({
            'typeId': ('com.tintri.api.rest.v310.dto.domain.'
                       'beans.cinder.CinderCloneSpec'),
            'tintriSnapshotUuid': snap_uuid,
            'destinationPaths': 'test_share/snapshot-1-vol-vol-new',
        })
        self.assertEqual(['volume-vol-new'], os.listdir(self.mnt))

    def test_provider_id_cloned_without_polling(self):
        self.driver.vmstore.clones.create.side_effect = self._clone_creates_dir

        self._from_snapshot('array-uuid-9')

        self.mock_wait.assert_not_called()
        self.driver.vmstore.snapshots.list.assert_not_called()
        self._assert_cloned('array-uuid-9')

    def test_no_provider_id_polls_by_name_as_before(self):
        """Snapshots created by drivers before 3.0.12."""
        for provider_id in (None, ''):
            self.driver.vmstore.clones.create.reset_mock()
            self.driver.vmstore.clones.create.side_effect = (
                self._clone_creates_dir)
            self.mock_wait.reset_mock()
            for name in os.listdir(self.mnt):
                os.remove(os.path.join(self.mnt, name))

            self._from_snapshot(provider_id)

            self.mock_wait.assert_called_once_with('snapshot-1')
            self._assert_cloned('by-name-uuid')

    def test_no_provider_id_not_found_by_name_raises_not_found(self):
        self.mock_wait.return_value = None

        error = self.assertRaises(api.VmstoreException,
                                  self._from_snapshot, None)

        self.assertEqual('NotFound', error.code)
        self.driver.vmstore.clones.create.assert_not_called()

    def test_stale_provider_id_raises_naming_it_without_name_lookup(self):
        """The VMstore snapshot was deleted out of band.

        VMstore answers with its generic clone error. The driver does not
        look for another snapshot by name: it would not be the one recorded
        at create, and the poll would only delay the same failure.
        """
        def clone_fails(*args, **kwargs):
            os.mkdir(self.temp_dir)
            raise api.VmstoreException(
                code='ERR-API-3206', message='Clone from snapshot failed 2')
        self.driver.vmstore.clones.create.side_effect = clone_fails

        error = self.assertRaises(api.VmstoreException,
                                  self._from_snapshot, 'gone-uuid')

        self.assertEqual('ERR-API-3206', error.code)
        for text in ('gone-uuid', 'snapshot-1', 'provider_id',
                     'Clone from snapshot failed 2'):
            self.assertIn(text, str(error))
        self.mock_wait.assert_not_called()
        self.driver.vmstore.snapshots.list.assert_not_called()
        self.driver.vmstore.clones.create.assert_called_once()
        self.assertEqual([], os.listdir(self.mnt))

    def test_no_provider_id_clone_failure_raised_unchanged(self):
        error_in = api.VmstoreException(code='ERR-API-3206',
                                        message='Clone from snapshot failed 2')
        self.driver.vmstore.clones.create.side_effect = error_in

        error = self.assertRaises(api.VmstoreException,
                                  self._from_snapshot, None)

        self.assertIs(error_in, error)


class VmstoreNfsDriverInheritFormatTestCase(_ExtendTestBase):
    """Clones and volumes from snapshot inherit a raw record (3.0.11, VME-4)."""

    def _new_volume(self, size=20):
        volume = mock.MagicMock(id='vol-new', size=size, admin_metadata={})
        volume.__getitem__.side_effect = {'id': 'vol-new', 'size': size,
                                          'name': 'volume-vol-new'}.get
        return volume

    def _clone(self, recorded):
        self.mock_recorded_format.return_value = recorded
        volume = self._new_volume()
        source = _FakeVolume(id='vol-src', name='volume-src', size=10)
        calls = mock.Mock()
        with mock.patch.object(self.driver, '_get_virtual_disk_with_retry'), \
                mock.patch.object(self.driver, '_create_cloned_volume_locked'), \
                mock.patch.object(
                    self.driver, '_extend_volume_for_cloned_volume') as extend:
            calls.attach_mock(extend, 'extend')
            calls.attach_mock(volume.save, 'save')
            self.driver.create_cloned_volume(volume, source)
        return volume, source, calls

    def test_clone_inherits_raw_before_extend(self):
        volume, source, calls = self._clone('raw')

        self.assertEqual('raw', volume.admin_metadata['format'])
        self.assertEqual(['save', 'extend'], [c[0] for c in calls.mock_calls])
        self.mock_recorded_format.assert_called_once_with(source)

    def test_clone_does_not_inherit_qcow2(self):
        """A recorded qcow2 may be stale (image volumes before 3.0.11)."""
        volume, _, calls = self._clone('qcow2')

        self.assertNotIn('format', volume.admin_metadata)
        volume.save.assert_not_called()
        calls.extend.assert_called_once()

    def test_clone_without_source_record_unchanged(self):
        volume, _, _ = self._clone(None)

        self.assertNotIn('format', volume.admin_metadata)
        volume.save.assert_not_called()

    def test_volume_from_snapshot_inherits_raw_before_extend(self):
        self.mock_recorded_format.return_value = 'raw'
        volume = self._new_volume()
        snapshot = mock.MagicMock(id='snap-1')
        snapshot.__getitem__.side_effect = {'volume_size': 10}.get
        calls = mock.Mock()
        with mock.patch.object(self.driver,
                               '_create_volume_from_snapshot_locked'), \
                mock.patch.object(
                    self.driver, '_extend_volume_for_cloned_volume') as extend:
            calls.attach_mock(extend, 'extend')
            calls.attach_mock(volume.save, 'save')
            self.driver.create_volume_from_snapshot(volume, snapshot)

        self.assertEqual('raw', volume.admin_metadata['format'])
        self.assertEqual(['save', 'extend'], [c[0] for c in calls.mock_calls])
        self.mock_recorded_format.assert_called_once_with(snapshot.volume)

    def test_source_record_read_as_admin_for_non_admin_requests(self):
        """3.0.11 read source.admin_metadata, empty for non-admin users."""
        self.mock_recorded_format.side_effect = (
            vmstore_nfs.VmstoreNfsDriver._recorded_format)
        volume = self._new_volume()
        source = mock.MagicMock(id='vol-src', admin_metadata={})
        with mock.patch.object(vmstore_nfs.objects.Volume,
                               'get_by_id') as get:
            get.return_value.admin_metadata = {'format': 'raw'}
            self.driver._inherit_volume_format(volume, source)

        self.assertEqual('raw', volume.admin_metadata['format'])
        self.assertTrue(get.call_args[0][0].is_admin)
