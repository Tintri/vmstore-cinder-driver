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

"""Unit tests for VMstore utility functions."""

from unittest import mock

from cinder.tests.unit import test
from cinder.tests.unit.volume.drivers.vmstore import set_vmstore_overrides
from cinder.volume.drivers.vmstore import api
from cinder.volume.drivers.vmstore import utils

UTILS_MODULE = 'cinder.volume.drivers.vmstore.utils'


class GetKeystoneHostnameTestCase(test.TestCase):
    """Test cases for get_keystone_hostname function."""

    def setUp(self):
        set_vmstore_overrides()
        super(GetKeystoneHostnameTestCase, self).setUp()
        # Reset cached hostname before each test
        utils._cached_hostname = None
        utils._keystone_opts_registered = False

    @mock.patch(UTILS_MODULE + '._ensure_keystone_opts')
    @mock.patch(UTILS_MODULE + '.session')
    @mock.patch(UTILS_MODULE + '.v3')
    @mock.patch(UTILS_MODULE + '.CONF')
    def test_get_keystone_hostname_from_catalog(
            self, mock_conf, mock_v3, mock_session, mock_ensure_opts):
        """Test getting hostname from catalog when available."""
        mock_keystone_auth = mock.Mock()
        mock_keystone_auth.auth_url = 'http://keystone:5000/v3'
        mock_keystone_auth.username = 'cinder'
        mock_keystone_auth.password = 'secret'
        mock_keystone_auth.user_domain_name = 'Default'
        mock_keystone_auth.project_name = 'service'
        mock_keystone_auth.project_domain_name = 'Default'
        mock_conf.keystone_authtoken = mock_keystone_auth

        mock_sess = mock.Mock()
        mock_session.Session.return_value = mock_sess
        endpoint = 'http://keystone.example.com:5000'
        mock_sess.get_endpoint.return_value = endpoint

        hostname = utils.get_keystone_hostname()

        self.assertEqual('keystone.example.com', hostname)
        mock_ensure_opts.assert_called_once()

    @mock.patch(UTILS_MODULE + '._ensure_keystone_opts')
    @mock.patch(UTILS_MODULE + '.session')
    @mock.patch(UTILS_MODULE + '.v3')
    @mock.patch(UTILS_MODULE + '.CONF')
    def test_get_keystone_hostname_fallback_to_config(
            self, mock_conf, mock_v3, mock_session, mock_ensure_opts):
        """Test fallback to config parsing when catalog fails."""
        mock_keystone_auth = mock.Mock()
        mock_keystone_auth.auth_url = 'http://keystone.local:5000/v3'
        mock_keystone_auth.username = 'cinder'
        mock_keystone_auth.password = 'secret'
        mock_keystone_auth.user_domain_name = 'Default'
        mock_keystone_auth.project_name = 'service'
        mock_keystone_auth.project_domain_name = 'Default'
        mock_conf.keystone_authtoken = mock_keystone_auth

        mock_sess = mock.Mock()
        mock_session.Session.return_value = mock_sess
        mock_sess.get_endpoint.side_effect = Exception('Connection failed')

        hostname = utils.get_keystone_hostname()

        self.assertEqual('keystone.local', hostname)

    @mock.patch(UTILS_MODULE + '._ensure_keystone_opts')
    @mock.patch(UTILS_MODULE + '.session')
    @mock.patch(UTILS_MODULE + '.v3')
    @mock.patch(UTILS_MODULE + '.CONF')
    def test_get_keystone_hostname_returns_none(
            self, mock_conf, mock_v3, mock_session, mock_ensure_opts):
        """Test returning None when neither method works."""
        mock_keystone_auth = mock.Mock()
        mock_keystone_auth.auth_url = None
        mock_conf.keystone_authtoken = mock_keystone_auth

        mock_sess = mock.Mock()
        mock_session.Session.return_value = mock_sess
        mock_sess.get_endpoint.side_effect = Exception('Connection failed')

        hostname = utils.get_keystone_hostname()

        self.assertIsNone(hostname)

    @mock.patch(UTILS_MODULE + '._ensure_keystone_opts')
    @mock.patch(UTILS_MODULE + '.CONF')
    def test_get_keystone_hostname_uses_cache(
            self, mock_conf, mock_ensure_opts):
        """Test that cached hostname is returned on subsequent calls."""
        utils._cached_hostname = 'cached.example.com'

        hostname = utils.get_keystone_hostname()

        self.assertEqual('cached.example.com', hostname)
        # CONF should not be accessed when cache is used
        mock_conf.keystone_authtoken.auth_url.assert_not_called()


class _BackendGroup(object):
    """A CONF section; nas_host None means the option is not registered."""

    def __init__(self, nas_host=None):
        self._nas_host = nas_host

    @property
    def nas_host(self):
        if self._nas_host is None:
            raise utils.cfg.NoSuchOptError('nas_host')
        return self._nas_host


class FindBackendConfigByNasHostTestCase(test.TestCase):
    """Test cases for find_backend_config_by_nas_host (VME-48)."""

    def setUp(self):
        set_vmstore_overrides()
        super(FindBackendConfigByNasHostTestCase, self).setUp()
        self.conf = mock.MagicMock()
        self.sections = {}
        self.conf.__getitem__.side_effect = self._section
        patcher = mock.patch.object(utils, 'CONF', self.conf)
        patcher.start()
        self.addCleanup(patcher.stop)
        configuration = mock.patch.object(utils.config, 'Configuration')
        self.mock_configuration = configuration.start()
        self.addCleanup(configuration.stop)

    def _section(self, name):
        if name not in self.sections:
            raise utils.cfg.NoSuchOptError(name)
        return self.sections[name]

    def _backends(self, **sections):
        self.sections = sections
        self.conf.enabled_backends = list(sections)

    def test_returns_the_matching_section(self):
        self._backends(a=_BackendGroup('192.168.1.1'),
                       b=_BackendGroup('192.168.1.2'))

        result = utils.find_backend_config_by_nas_host('192.168.1.2')

        self.assertEqual(self.mock_configuration.return_value, result)
        self.mock_configuration.assert_called_once_with(
            utils.options.VMSTORE_NFS_OPTS, config_group='b')

    def test_returns_the_first_of_two_matches(self):
        self._backends(a=_BackendGroup('192.168.1.2'),
                       b=_BackendGroup('192.168.1.2'))

        utils.find_backend_config_by_nas_host('192.168.1.2')

        self.mock_configuration.assert_called_once_with(
            utils.options.VMSTORE_NFS_OPTS, config_group='a')

    def test_matches_the_string_exactly(self):
        """No address normalisation: '[2001:db8::10]' is not '2001:db8::10'."""
        self._backends(a=_BackendGroup('[2001:db8::10]'))

        self.assertIsNone(utils.find_backend_config_by_nas_host('2001:db8::10'))
        self.assertIsNotNone(
            utils.find_backend_config_by_nas_host('[2001:db8::10]'))

    def test_no_match_returns_none(self):
        self._backends(a=_BackendGroup('192.168.1.1'))

        self.assertIsNone(
            utils.find_backend_config_by_nas_host('192.168.1.2'))
        self.mock_configuration.assert_not_called()

    def test_section_without_nas_host_is_skipped(self):
        """A non-NFS backend has no nas_host option."""
        self._backends(rbd=_BackendGroup(), b=_BackendGroup('192.168.1.2'))

        utils.find_backend_config_by_nas_host('192.168.1.2')

        self.mock_configuration.assert_called_once_with(
            utils.options.VMSTORE_NFS_OPTS, config_group='b')

    def test_section_with_no_registered_options_is_skipped(self):
        self._backends(b=_BackendGroup('192.168.1.2'))
        self.conf.enabled_backends = ['unregistered', 'b']

        utils.find_backend_config_by_nas_host('192.168.1.2')

        self.mock_configuration.assert_called_once_with(
            utils.options.VMSTORE_NFS_OPTS, config_group='b')

    def test_missing_or_empty_enabled_backends_returns_none(self):
        """Without enabled_backends there is no other section to find."""
        for enabled_backends in (None, []):
            self.conf.enabled_backends = enabled_backends

            self.assertIsNone(
                utils.find_backend_config_by_nas_host('192.168.1.2'))
        self.mock_configuration.assert_not_called()


class EnsureKeystoneOptsTestCase(test.TestCase):
    """Test cases for _ensure_keystone_opts function."""

    def setUp(self):
        set_vmstore_overrides()
        super(EnsureKeystoneOptsTestCase, self).setUp()
        utils._keystone_opts_registered = False

    @mock.patch(UTILS_MODULE + '.CONF')
    def test_ensure_keystone_opts_registers_options(self, mock_conf):
        """Test that keystone options are registered."""
        utils._ensure_keystone_opts()

        self.assertTrue(utils._keystone_opts_registered)
        # Should have called register_opt for each option
        self.assertTrue(mock_conf.register_opt.called)

    @mock.patch(UTILS_MODULE + '.CONF')
    def test_ensure_keystone_opts_skips_if_registered(self, mock_conf):
        """Test that options are not re-registered."""
        utils._keystone_opts_registered = True

        utils._ensure_keystone_opts()

        mock_conf.register_opt.assert_not_called()


class WaitForTaskCompletionTestCase(test.TestCase):
    """A VMstore task counts only if it ended in SUCCESS (VME-48).

    The tasks are shaped as GET task/<id> returns them (v310 Task): 'state'
    QUEUED, RUNNING or CANCEL_PENDING while the task runs, SUCCESS, FAILED
    or CANCELLED once it has ended, with 'jobDone' true; 'error' and
    'progressDescription' describe a failure.
    """

    def setUp(self):
        set_vmstore_overrides()
        super(WaitForTaskCompletionTestCase, self).setUp()
        self.proxy = mock.Mock()
        self.clock = 0.0

        def sleep(seconds):
            self.clock += seconds
        patcher = mock.patch.object(utils, 'time')
        self.mock_time = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_time.monotonic.side_effect = lambda: self.clock
        self.mock_time.sleep.side_effect = sleep

    @staticmethod
    def _task(state, **fields):
        task = {'uuid': {'uuid': 'task-1'}, 'state': state,
                'jobDone': state in ('SUCCESS', 'FAILED', 'CANCELLED')}
        task.update(fields)
        return task

    def _wait(self, *answers):
        self.proxy.tasks.getTaskById.side_effect = list(answers)
        return utils.wait_for_task_completion(self.proxy, 'task-1',
                                              timeout=60, poll_interval=5)

    def _wait_raises(self, code, *answers):
        error = self.assertRaises(api.VmstoreException, self._wait, *answers)
        self.assertEqual(code, error.code)
        self.assertIn('task-1', str(error))
        return error

    def test_task_succeeds(self):
        done = self._task('SUCCESS', progressPercent=100.0)

        self._wait(self._task('QUEUED'), self._task('RUNNING'), done)

        self.proxy.tasks.getTaskById.assert_has_calls(
            [mock.call('task-1')] * 3)
        self.assertEqual([mock.call(5)] * 2,
                         self.mock_time.sleep.call_args_list)

    def test_task_ended_failed_raises_with_vmstore_reason(self):
        failed = self._task(
            'FAILED', progressError=True,
            progressDescription='Remote clone setup task has failed.',
            error={'title': 'Replication failed',
                   'message': 'Replication failed',
                   'causeDetails': 'destination unreachable'})

        error = self._wait_raises('TaskFailed', self._task('RUNNING'), failed)

        for text in ('FAILED', 'Replication failed', 'destination unreachable',
                     'Remote clone setup task has failed.'):
            self.assertIn(text, str(error))

    def test_task_ended_failed_without_error_field_raises(self):
        """The remote clone workflow may record its reason only as status."""
        self._wait_raises('TaskFailed', self._task('FAILED'))

    def test_task_cancelled_raises(self):
        self._wait_raises('TaskFailed', self._task('CANCEL_PENDING'),
                          self._task('CANCELLED'))

    def test_success_reporting_an_error_raises(self):
        self._wait_raises('TaskFailed', self._task(
            'SUCCESS', error={'message': 'partial copy'}))

    def test_ended_without_state_raises(self):
        self._wait_raises('TaskFailed', {'jobDone': True})

    def test_task_unreadable_at_start_raises(self):
        """The proxy has retried the GET already; give up, say why."""
        error = self._wait_raises('TaskUnreadable', api.VmstoreException(
            code='RESOURCE_NOT_FOUND', message='Task not found'))

        self.assertIn('Task not found', str(error))
        self.proxy.tasks.getTaskById.assert_called_once_with('task-1')

    def test_task_empty_answer_at_start_raises(self):
        """Returned False before, which the caller took as success."""
        self._wait_raises('TaskUnreadable', None)

    def test_task_unreadable_midway_raises(self):
        self._wait_raises('TaskUnreadable', self._task('RUNNING'),
                          api.VmstoreException(code='ERR_API',
                                               message='connection reset'))

    def test_task_answer_without_state_midway_raises(self):
        self._wait_raises('TaskUnreadable', self._task('RUNNING'), {})

    def test_timeout_raises(self):
        self.proxy.tasks.getTaskById.side_effect = (
            lambda task_id: self._task('RUNNING'))

        error = self.assertRaises(api.VmstoreException,
                                  utils.wait_for_task_completion,
                                  self.proxy, 'task-1', timeout=60,
                                  poll_interval=5)

        self.assertEqual('TaskTimeout', error.code)
        self.assertIn('RUNNING', str(error))
        self.assertEqual(60, self.clock)
        self.assertEqual(13, self.proxy.tasks.getTaskById.call_count)

    def test_no_task_id_raises(self):
        error = self.assertRaises(api.VmstoreException,
                                  utils.wait_for_task_completion,
                                  self.proxy, None)

        self.assertEqual('TaskUnreadable', error.code)
        self.proxy.tasks.getTaskById.assert_not_called()
