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

"""Unit tests for VMstore API client."""

import json
from unittest import mock

import requests

from cinder.tests.unit import test
from cinder.tests.unit.volume.drivers.vmstore import set_vmstore_overrides
from cinder.tests.unit.volume.drivers.vmstore import SHARED_WITH_LIVE_FILE_ERROR
from cinder.volume.drivers.vmstore import api


def _make_response(status_code, body=None, method='GET'):
    """Build a minimal requests.Response for testing."""
    response = mock.Mock(spec=requests.Response)
    response.status_code = status_code
    response.ok = status_code < 400
    response.content = json.dumps(body).encode() if body is not None else b''
    response.cookies = {}
    response.request = mock.Mock()
    response.request.method = method
    return response


class VmstoreExceptionTestCase(test.TestCase):

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreExceptionTestCase, self).setUp()

    def test_exception_with_dict_data(self):
        data = {
            'typeId': 'TestError',
            'code': 'TEST_ERROR',
            'source': 'TestSource',
            'message': 'Test message',
            'causeDetails': 'Test cause details'
        }
        exc = api.VmstoreException(data)
        self.assertEqual('TEST_ERROR', exc.code)
        self.assertIn('Test cause details', str(exc))
        self.assertIn('TestSource', str(exc))
        self.assertIn('TestError', str(exc))

    def test_exception_keeps_cause_details(self):
        """VME-48: VMstore's reason stays available for messages."""
        answer = api.VmstoreException(
            {'code': 'ERR-API-3107', 'message': 'Delete snapshot failed.',
             'causeDetails': 'Filesystem is not running.  Please retry'})
        self.assertEqual('Filesystem is not running.  Please retry',
                         answer.cause_details)
        built = api.VmstoreException(code='ERR-API-3107', message='busy')
        self.assertEqual('busy', built.cause_details)

    def test_exception_with_string_data(self):
        exc = api.VmstoreException('Simple error message')
        self.assertEqual('ERR_API', exc.code)
        self.assertIn('Simple error message', str(exc))

    def test_exception_with_kwargs(self):
        exc = api.VmstoreException(
            code='CUSTOM_CODE',
            causeDetails='Custom details',
            source='CustomSource'
        )
        self.assertEqual('CUSTOM_CODE', exc.code)
        self.assertIn('Custom details', str(exc))
        self.assertIn('CustomSource', str(exc))

    def test_exception_defaults(self):
        exc = api.VmstoreException()
        self.assertEqual('ERR_API', exc.code)
        self.assertIn('No details', str(exc))
        self.assertIn('CinderDriver', str(exc))


class VmstoreCollectionsTestCase(test.TestCase):

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreCollectionsTestCase, self).setUp()
        self.mock_proxy = mock.Mock()
        self.collections = api.VmstoreCollections(self.mock_proxy)

    def test_path_generation(self):
        name = 'volume with spaces'
        path = self.collections.path(name)
        self.assertIn('volume+with+spaces', path)

    def test_key_generation(self):
        self.collections.namespace = 'test_ns'
        self.collections.prefix = 'test_prefix'
        key = self.collections.key('test_name')
        self.assertEqual('test_ns:test_prefix_test_name', key)

    def test_delete_not_found_returns_success(self):
        error = api.VmstoreException(code='RESOURCE_NOT_FOUND')
        self.mock_proxy.delete.side_effect = error
        result = self.collections.delete('test_resource')
        self.assertIsNone(result)

    def test_delete_other_error_raises(self):
        error = api.VmstoreException(code='OTHER_ERROR')
        self.mock_proxy.delete.side_effect = error
        self.assertRaises(
            api.VmstoreException,
            self.collections.delete,
            'test_resource'
        )

    def test_delete_not_found_raises_when_not_missing_ok(self):
        """VME-34: callers that must know the object is gone see NotFound."""
        error = api.VmstoreException(code='RESOURCE_NOT_FOUND')
        self.mock_proxy.delete.side_effect = error
        exc = self.assertRaises(
            api.VmstoreException,
            self.collections.delete, 'test_resource', missing_ok=False)
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_delete_does_not_retry_not_found(self):
        """VME-34: a 404 is final; retrying it only delays the caller."""
        self.collections.delete('test_resource')
        self.mock_proxy.delete.assert_called_once_with(
            self.collections.path('test_resource'), 'test_resource',
            no_retry_codes=('RESOURCE_NOT_FOUND',))

    def test_snapshot_delete_does_not_retry_shared_snapshot(self):
        """ERR-API-3107 (clones still use the snapshot) cannot succeed on retry."""
        snapshots = api.VmstoreSnapshots(self.mock_proxy)
        snapshots.delete('snap-uuid')
        self.mock_proxy.delete.assert_called_once_with(
            snapshots.path('snap-uuid'), 'snap-uuid',
            no_retry_codes=('RESOURCE_NOT_FOUND', 'ERR-API-3107'))


class VmstoreProxyTestCase(test.TestCase):

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyTestCase, self).setUp()
        self.mock_conf = mock.Mock()
        self.mock_conf.vmstore_rest_protocol = 'https'
        self.mock_conf.vmstore_rest_address = '192.168.1.1'
        self.mock_conf.vmstore_rest_port = 443
        self.mock_conf.vmstore_user = 'admin'
        self.mock_conf.vmstore_password = 'secret'
        self.mock_conf.vmstore_rest_retry_count = 3
        self.mock_conf.vmstore_refresh_retry_count = 1
        self.mock_conf.vmstore_rest_backoff_factor = 1
        self.mock_conf.vmstore_rest_connect_timeout = 30
        self.mock_conf.vmstore_rest_read_timeout = 300
        self.mock_conf.driver_ssl_cert_verify = False
        self.mock_conf.driver_ssl_cert_path = None

    @mock.patch('requests.Session')
    def test_proxy_initialization(self, mock_session):
        proxy = api.VmstoreProxy('nfs', 'backend1', self.mock_conf)
        self.assertEqual('192.168.1.1', proxy.host)
        self.assertEqual(443, proxy.port)
        self.assertEqual('https', proxy.scheme)
        self.assertEqual(3, proxy.retries)

    @mock.patch('requests.Session')
    def test_proxy_client_version(self, mock_session):
        proxy = api.VmstoreProxy('nfs', 'backend1', self.mock_conf,
                                 client_version='Tintri-Cinder-Driver-3.0.10')
        self.assertEqual('Tintri-Cinder-Driver-3.0.10',
                         proxy.headers['Tintri-Api-Client'])

    @mock.patch('requests.Session')
    def test_url_generation(self, mock_session):
        proxy = api.VmstoreProxy('nfs', 'backend1', self.mock_conf)
        url = proxy.url('/test/path')
        self.assertEqual('https://192.168.1.1:443/api/v310/test/path', url)

    @mock.patch('requests.Session')
    def test_explicit_http_verbs_exist(self, mock_session):
        """get/post/delete/put must be real methods, not __getattr__ synthesis."""
        proxy = api.VmstoreProxy('nfs', 'backend1', self.mock_conf)
        for verb in ('get', 'post', 'delete', 'put'):
            self.assertTrue(callable(getattr(proxy, verb)),
                            'Expected %s to be a callable method' % verb)
        self.assertFalse(hasattr(type(proxy), '__getattr__'),
                         'VmstoreProxy must not use __getattr__ dispatch')


class VmstoreProxyCheckErrorTestCase(test.TestCase):
    """Tests for _check_error special-case handling."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyCheckErrorTestCase, self).setUp()
        # Build a minimal proxy without hitting the network
        mock_conf = mock.Mock()
        mock_conf.vmstore_rest_protocol = 'https'
        mock_conf.vmstore_rest_address = '192.168.1.1'
        mock_conf.vmstore_rest_port = 443
        mock_conf.vmstore_user = 'admin'
        mock_conf.vmstore_password = 'secret'
        mock_conf.vmstore_rest_retry_count = 1
        mock_conf.vmstore_refresh_retry_count = 1
        mock_conf.vmstore_rest_backoff_factor = 1
        mock_conf.vmstore_rest_connect_timeout = 30
        mock_conf.vmstore_rest_read_timeout = 300
        mock_conf.driver_ssl_cert_verify = False
        mock_conf.driver_ssl_cert_path = None
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', mock_conf)

    def test_ok_response_does_not_raise(self):
        response = _make_response(200, {'key': 'val'})
        self.proxy._check_error(response, {'key': 'val'})  # must not raise

    def test_delete_404_raises_resource_not_found_for_any_wording(self):
        """VME-34: every DELETE 404 is typed NotFound, whatever its text.

        VmstoreCollections.delete turns it into success for callers that
        accept a missing object; snapshot delete checks the object is gone.
        """
        for content in ({'causeDetails': 'Failed to lookup resource abc'},
                        {'message': 'Snapshot abc not found'},
                        {'code': 'ERR-API-1404'},
                        None):
            response = _make_response(404, content, method='DELETE')
            exc = self.assertRaises(
                api.VmstoreException,
                self.proxy._check_error, response, content)
            self.assertEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_get_404_without_does_not_exist_is_not_typed_not_found(self):
        """A GET 404 can mean a wrong endpoint, so only the known text counts."""
        content = {'message': 'No such endpoint'}
        response = _make_response(404, content, method='GET')
        exc = self.assertRaises(
            api.VmstoreException,
            self.proxy._check_error, response, content)
        self.assertNotEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_error_without_cause_details_does_not_crash(self):
        """3.0.9 raised TypeError on a missing causeDetails (VME-34)."""
        content = {'message': 'Cannot delete snapshot', 'code': 'ERR_API'}
        response = _make_response(500, content, method='DELETE')
        exc = self.assertRaises(
            api.VmstoreException,
            self.proxy._check_error, response, content)
        self.assertIn('Cannot delete snapshot', str(exc))

    def test_404_does_not_exist_raises_resource_not_found(self):
        content = {'message': 'Resource does not exist'}
        response = _make_response(404, content)
        exc = self.assertRaises(
            api.VmstoreException,
            self.proxy._check_error, response, content)
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_500_resource_busy_raises(self):
        content = {'code': 'RESOURCE_BUSY', 'message': 'busy'}
        response = _make_response(500, content)
        self.assertRaises(
            api.VmstoreException,
            self.proxy._check_error, response, content)

    def test_generic_error_raises(self):
        content = {'message': 'Something went wrong', 'code': 'ERR_API'}
        response = _make_response(503, content)
        self.assertRaises(
            api.VmstoreException,
            self.proxy._check_error, response, content)


class VmstoreProxyCollectTestCase(test.TestCase):
    """Tests for _collect: response parsing and explicit pagination loop."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyCollectTestCase, self).setUp()
        mock_conf = mock.Mock()
        mock_conf.vmstore_rest_protocol = 'https'
        mock_conf.vmstore_rest_address = '192.168.1.1'
        mock_conf.vmstore_rest_port = 443
        mock_conf.vmstore_user = 'admin'
        mock_conf.vmstore_password = 'secret'
        mock_conf.vmstore_rest_retry_count = 1
        mock_conf.vmstore_refresh_retry_count = 1
        mock_conf.vmstore_rest_backoff_factor = 1
        mock_conf.vmstore_rest_connect_timeout = 30
        mock_conf.vmstore_rest_read_timeout = 300
        mock_conf.driver_ssl_cert_verify = False
        mock_conf.driver_ssl_cert_path = None
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', mock_conf)

    def test_non_paginated_get_returns_content(self):
        content = {'key': 'value'}
        response = _make_response(200, content)
        result = self.proxy._collect('get', response)
        self.assertEqual(content, result)

    def test_post_201_with_items_returns_items(self):
        items = [{'id': '1'}, {'id': '2'}]
        response = _make_response(201, {'items': items})
        result = self.proxy._collect('post', response)
        self.assertEqual(items, result)

    def test_paginated_get_accumulates_all_pages(self):
        page1 = {
            'items': [{'id': 'a'}],
            'links': [{'rel': 'next', 'href': 'https://host/api/v310/res?page=2'}]
        }
        page2 = {'items': [{'id': 'b'}], 'links': []}

        response1 = _make_response(200, page1)
        response2 = _make_response(200, page2)

        with mock.patch.object(self.proxy, '_send_raw', return_value=response2):
            result = self.proxy._collect('get', response1)

        self.assertEqual([{'id': 'a'}, {'id': 'b'}], result)

    def test_empty_response_returns_none(self):
        response = mock.Mock(spec=requests.Response)
        response.status_code = 200
        response.ok = True
        response.content = b''
        response.request = mock.Mock()
        response.request.method = 'DELETE'
        result = self.proxy._collect('delete', response)
        self.assertIsNone(result)

    def test_delete_404_raises_from_collect(self):
        """VME-34: a DELETE 404 reaches the caller as RESOURCE_NOT_FOUND."""
        content = {'causeDetails': 'Failed to lookup resource abc'}
        response = _make_response(404, content, method='DELETE')
        exc = self.assertRaises(
            api.VmstoreException,
            self.proxy._collect, 'delete', response)
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)


class VmstoreProxyExecuteTestCase(test.TestCase):
    """Tests for _execute retry loop and _execute_strict."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyExecuteTestCase, self).setUp()
        mock_conf = mock.Mock()
        mock_conf.vmstore_rest_protocol = 'https'
        mock_conf.vmstore_rest_address = '192.168.1.1'
        mock_conf.vmstore_rest_port = 443
        mock_conf.vmstore_user = 'admin'
        mock_conf.vmstore_password = 'secret'
        mock_conf.vmstore_rest_retry_count = 2
        mock_conf.vmstore_refresh_retry_count = 1
        mock_conf.vmstore_rest_backoff_factor = 0
        mock_conf.vmstore_rest_connect_timeout = 30
        mock_conf.vmstore_rest_read_timeout = 300
        mock_conf.driver_ssl_cert_verify = False
        mock_conf.driver_ssl_cert_path = None
        self.conf = mock_conf
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', mock_conf)
        # Disable backoff sleep in tests
        self.proxy.delay = mock.Mock(return_value=0)
        self.proxy.update_host = mock.Mock()

    def test_execute_returns_on_first_success(self):
        expected = [{'id': '1'}]
        with mock.patch.object(self.proxy, '_attempt', return_value=expected):
            result = self.proxy._execute('get', 'some/path')
        self.assertEqual(expected, result)

    def test_execute_retries_on_failure_then_succeeds(self):
        error = api.VmstoreException('transient')
        success = [{'id': '1'}]
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=[error, success]):
            result = self.proxy._execute('get', 'some/path')
        self.assertEqual(success, result)

    def test_execute_raises_after_exhausting_retries(self):
        error = api.VmstoreException('permanent')
        with mock.patch.object(self.proxy, '_attempt', side_effect=error):
            self.assertRaises(
                api.VmstoreException,
                self.proxy._execute, 'get', 'some/path')

    def test_execute_calls_update_host_between_retries(self):
        error = api.VmstoreException('transient')
        success = {'result': 'ok'}
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=[error, success]):
            self.proxy._execute('get', 'path')
        self.proxy.update_host.assert_called_once()

    def test_delete_passes_no_retry_codes(self):
        error = api.VmstoreException(code='RESOURCE_NOT_FOUND')
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=error) as attempt:
            self.assertRaises(
                api.VmstoreException,
                self.proxy.delete, 'snapshot/abc',
                no_retry_codes=('RESOURCE_NOT_FOUND',))
        attempt.assert_called_once()

    def test_execute_strict_returns_on_success(self):
        good_response = _make_response(200, {'status': 'ok'})
        with mock.patch.object(self.proxy, '_send_raw', return_value=good_response):
            result = self.proxy._execute_strict('post', 'cinder/host/refresh')
        self.assertEqual({'status': 'ok'}, result)

    # VME-48: _execute_strict retries the refresh with its own budget,
    # vmstore_refresh_retry_count (1 in setUp). Before, it raised on the
    # first failure.

    def _strict_proxy(self, count):
        self.conf.vmstore_refresh_retry_count = count
        with mock.patch('requests.Session'):
            proxy = api.VmstoreProxy('nfs', 'b', self.conf)
        proxy.delay = mock.Mock(return_value=0)
        proxy.update_host = mock.Mock()
        return proxy

    def _assert_retried_once_then_ok(self, first):
        ok = _make_response(200, {'status': 'ok'})
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[first, ok]) as send:
            result = self.proxy._execute_strict(
                'post', 'cinder/host/refresh', {'volumeId': 'v1'})
        self.assertEqual({'status': 'ok'}, result)
        self.assertEqual(
            [mock.call('post', 'cinder/host/refresh', {'volumeId': 'v1'})] * 2,
            send.call_args_list)
        self.proxy.delay.assert_called_once_with(1)
        self.proxy.update_host.assert_called_once_with()

    def _assert_not_retried(self, answer):
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[answer]) as send:
            exc = self.assertRaises(
                api.VmstoreException, self.proxy._execute_strict,
                'post', 'cinder/host/refresh')
        send.assert_called_once()
        self.proxy.delay.assert_not_called()
        self.proxy.update_host.assert_not_called()
        return exc

    def test_execute_strict_retries_connection_error(self):
        self._assert_retried_once_then_ok(
            requests.exceptions.ConnectionError('refused'))

    def test_execute_strict_retries_connect_timeout(self):
        self._assert_retried_once_then_ok(
            requests.exceptions.ConnectTimeout('connect timed out'))

    def test_execute_strict_retries_429_refresh_queue_full(self):
        self._assert_retried_once_then_ok(
            _make_response(429, {'message': 'Too many requests'}))

    def test_execute_strict_retries_503(self):
        self._assert_retried_once_then_ok(
            _make_response(503, {'code': 'ERR-API-9140',
                                 'message': 'System upgrading'}))

    def test_execute_strict_does_not_retry_400(self):
        exc = self._assert_not_retried(
            _make_response(400, {'code': 'ERR-API-0006',
                                 'message': 'Request improperly formatted'}))
        self.assertEqual('ERR-API-0006', exc.code)

    def test_execute_strict_does_not_retry_read_timeout(self):
        """VMstore has the request; another wait could be as long."""
        exc = self._assert_not_retried(
            requests.exceptions.ReadTimeout('read timed out'))
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_execute_strict_does_not_retry_tls_error(self):
        exc = self._assert_not_retried(
            requests.exceptions.SSLError('certificate verify failed'))
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)

    def test_execute_strict_count_2_gives_3_attempts(self):
        proxy = self._strict_proxy(2)
        answers = [_make_response(503, {'code': 'ERR-API-9140',
                                        'message': 'System upgrading %d' % n})
                   for n in range(3)]
        with mock.patch.object(proxy, '_send_raw',
                               side_effect=answers) as send:
            exc = self.assertRaises(
                api.VmstoreException, proxy._execute_strict,
                'post', 'cinder/host/refresh')
        self.assertEqual(3, send.call_count)
        self.assertEqual([mock.call(1), mock.call(2)],
                         proxy.delay.call_args_list)
        self.assertEqual(2, proxy.update_host.call_count)
        # The last answer is raised as VMstore sent it, as with one attempt.
        self.assertEqual('ERR-API-9140', exc.code)
        self.assertIn('System upgrading 2', str(exc))

    def test_execute_strict_negative_count_gives_one_attempt(self):
        """A negative count used to skip the loop: no request at all."""
        proxy = self._strict_proxy(-1)
        ok = _make_response(200, {'status': 'ok'})
        with mock.patch.object(proxy, '_send_raw', return_value=ok) as send:
            result = proxy._execute_strict('post', 'cinder/host/refresh')
        self.assertEqual({'status': 'ok'}, result)
        send.assert_called_once()

        failed = _make_response(503, {'message': 'unavailable'})
        with mock.patch.object(proxy, '_send_raw',
                               return_value=failed) as send:
            self.assertRaises(api.VmstoreException, proxy._execute_strict,
                              'post', 'cinder/host/refresh')
        send.assert_called_once()
        proxy.delay.assert_not_called()

    def test_execute_strict_last_no_answer_raises_resource_not_found(self):
        refused = requests.exceptions.ConnectionError('refused')
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[refused, refused]) as send:
            exc = self.assertRaises(
                api.VmstoreException, self.proxy._execute_strict,
                'post', 'cinder/host/refresh')
        self.assertEqual(2, send.call_count)
        self.assertEqual('RESOURCE_NOT_FOUND', exc.code)
        self.assertIn('refused', str(exc))

    def test_execute_strict_last_unreadable_answer_raises_parse_error(self):
        """A 5xx without JSON is retried, then raised as before."""
        html = _make_response(503)
        html.content = b'<html>Service Unavailable</html>'
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[html, html]) as send:
            exc = self.assertRaises(
                api.VmstoreException, self.proxy._execute_strict,
                'post', 'cinder/host/refresh')
        self.assertEqual(2, send.call_count)
        self.assertEqual('INVALID_ARGUMENT', exc.code)

    def test_execute_strict_logs_in_again_on_401(self):
        unauthorized = _make_response(401, {'code': 'ERR-API-0104',
                                            'message': 'Invalid session'})
        ok = _make_response(200, {'status': 'ok'})
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[unauthorized, ok]) as send, \
                mock.patch.object(self.proxy, '_auth',
                                  return_value=True) as auth:
            result = self.proxy._execute_strict('post', 'cinder/host/refresh')
        self.assertEqual({'status': 'ok'}, result)
        auth.assert_called_once_with()
        self.assertEqual(2, send.call_count)
        # The resend is part of the same attempt, as in _attempt.
        self.proxy.delay.assert_not_called()

    def test_execute_strict_401_after_failed_login_is_raised(self):
        unauthorized = _make_response(401, {'code': 'ERR-API-0104',
                                            'message': 'Invalid session'})
        with mock.patch.object(self.proxy, '_auth', return_value=False):
            exc = self._assert_not_retried(unauthorized)
        self.assertEqual('ERR-API-0104', exc.code)


class VmstoreSnapshotDeleteSharedTestCase(test.TestCase):
    """VME-48: a snapshot a live file still shares (filesystem error 27035).

    VMstore answers with ERR-API-3107 and the reason in causeDetails, so the
    delete is not retried, like any 3107.
    """

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreSnapshotDeleteSharedTestCase, self).setUp()
        mock_conf = mock.Mock()
        mock_conf.vmstore_rest_protocol = 'https'
        mock_conf.vmstore_rest_address = '192.168.1.1'
        mock_conf.vmstore_rest_port = 443
        mock_conf.vmstore_user = 'admin'
        mock_conf.vmstore_password = 'secret'
        mock_conf.vmstore_rest_retry_count = 2
        mock_conf.vmstore_refresh_retry_count = 1
        mock_conf.vmstore_rest_backoff_factor = 0
        mock_conf.vmstore_rest_connect_timeout = 30
        mock_conf.vmstore_rest_read_timeout = 300
        mock_conf.driver_ssl_cert_verify = False
        mock_conf.driver_ssl_cert_path = None
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', mock_conf)
        self.proxy.delay = mock.Mock(return_value=0)
        self.proxy.update_host = mock.Mock()
        self.snapshots = api.VmstoreSnapshots(self.proxy)

    def _delete_answered(self, body):
        response = _make_response(500, body, method='DELETE')
        with mock.patch.object(self.proxy, '_send_raw',
                               return_value=response) as send:
            exc = self.assertRaises(
                api.VmstoreException, self.snapshots.delete,
                'array-uuid-1', missing_ok=False)
        return exc, send

    def test_shared_with_live_file_is_raised_at_once(self):
        exc, send = self._delete_answered(SHARED_WITH_LIVE_FILE_ERROR)

        self.assertEqual('ERR-API-3107', exc.code)
        self.assertIn('its live VM is still present', str(exc))
        send.assert_called_once_with(
            'delete', 'snapshot/array-uuid-1', 'array-uuid-1')
        self.proxy.delay.assert_not_called()

    def test_other_delete_error_is_retried(self):
        """Contrast: a code that is not final uses the retry budget."""
        exc, send = self._delete_answered(
            {'code': 'ERR-API-0007', 'message': 'Internal error'})

        self.assertEqual('ERR-API-0007', exc.code)
        self.assertEqual(3, send.call_count)


class VmstoreClonesNoRetryTestCase(test.TestCase):
    """Clone requests are not retried on ERR-API-3206 (VMTS-225)."""

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreClonesNoRetryTestCase, self).setUp()
        mock_conf = mock.Mock()
        mock_conf.vmstore_rest_protocol = 'https'
        mock_conf.vmstore_rest_address = '192.168.1.1'
        mock_conf.vmstore_rest_port = 443
        mock_conf.vmstore_user = 'admin'
        mock_conf.vmstore_password = 'secret'
        mock_conf.vmstore_rest_retry_count = 2
        mock_conf.vmstore_refresh_retry_count = 1
        mock_conf.vmstore_rest_backoff_factor = 0
        mock_conf.vmstore_rest_connect_timeout = 30
        mock_conf.vmstore_rest_read_timeout = 300
        mock_conf.driver_ssl_cert_verify = False
        mock_conf.driver_ssl_cert_path = None
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', mock_conf)
        self.proxy.delay = mock.Mock(return_value=0)
        self.proxy.update_host = mock.Mock()
        self.clones = api.VmstoreClones(self.proxy)

    def test_clone_3206_raised_after_one_attempt(self):
        error = api.VmstoreException(code='ERR-API-3206')
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=error) as attempt:
            self.assertRaises(api.VmstoreException, self.clones.create,
                              {'destinationPaths': 'x'})
        attempt.assert_called_once()

    def test_clone_other_errors_still_retried(self):
        error = api.VmstoreException(code='RESOURCE_BUSY')
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=[error, error, {'ok': 1}]) as attempt:
            self.assertEqual({'ok': 1}, self.clones.create({}))
        self.assertEqual(3, attempt.call_count)

    def test_clone_resource_exist_is_success(self):
        error = api.VmstoreException(code='RESOURCE_EXIST')
        with mock.patch.object(self.proxy, '_attempt', side_effect=error):
            self.assertIsNone(self.clones.create({}))

    def test_other_posts_still_retry_3206(self):
        """Only the clone collection opts out of retries."""
        error = api.VmstoreException(code='ERR-API-3206')
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=[error, {'ok': 1}]) as attempt:
            self.assertEqual({'ok': 1}, self.proxy.post('snapshot', {}))
        self.assertEqual(2, attempt.call_count)
