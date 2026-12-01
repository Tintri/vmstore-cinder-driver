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

from oslo_config import cfg
import requests
import urllib3

from cinder.tests.unit import test
from cinder.tests.unit.volume.drivers.vmstore import set_vmstore_overrides
from cinder.tests.unit.volume.drivers.vmstore import SHARED_WITH_LIVE_FILE_ERROR
from cinder.volume.drivers.vmstore import api
from cinder.volume.drivers.vmstore import options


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


# What requests raises, as seen in the test harness (requests 2.32, urllib3
# 1.26), when a request fails before it is sent: connection refused or host
# name not resolved. urllib3 could not open a connection (VME-49).
def _refused():
    reason = urllib3.exceptions.NewConnectionError(
        None, 'Failed to establish a new connection: [Errno 111] '
              'Connection refused')
    return requests.exceptions.ConnectionError(
        urllib3.exceptions.MaxRetryError(None, '/api/v310/x', reason))


# What requests raises when the connection drops after the request went
# out: VMstore may have the request (VME-49).
def _aborted():
    return requests.exceptions.ConnectionError(
        urllib3.exceptions.ProtocolError(
            'Connection aborted.',
            ConnectionResetError(104, 'Connection reset by peer')))


# VMstore's answer when its hypervisor refresh queue is full: HTTP 500
# OPENSTACK_HOST_REFRESH_TOO_MANY_REQUESTS (VMstore REST API ErrorCodes,
# CinderResource.refreshOpenStackHost). Not HTTP 429.
REFRESH_QUEUE_FULL_ERROR = {
    'typeId': 'com.tintri.api.rest.v310.dto.domain.beans.TintriError',
    'code': 'ERR-API-9926',
    'message': 'Too many refresh requests. Try again after some time',
}


def _proxy_conf(retries=2, refresh_retries=1):
    """A backend configuration for VmstoreProxy, with no backoff."""
    conf = mock.Mock()
    conf.vmstore_rest_protocol = 'https'
    conf.vmstore_rest_address = '192.168.1.1'
    conf.vmstore_rest_port = 443
    conf.vmstore_user = 'admin'
    conf.vmstore_password = 'secret'
    conf.vmstore_rest_retry_count = retries
    conf.vmstore_refresh_retry_count = refresh_retries
    conf.vmstore_rest_backoff_factor = 0
    conf.vmstore_rest_connect_timeout = 30
    conf.vmstore_rest_read_timeout = 300
    conf.driver_ssl_cert_verify = False
    conf.driver_ssl_cert_path = None
    return conf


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
        error = api.VmstoreException(
            {'code': 'ERR-API-0007', 'message': 'Internal error'},
            http_status=500)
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
        error = api.VmstoreException(
            {'code': 'ERR-API-0007', 'message': 'Internal error'},
            http_status=500)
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

    def test_execute_strict_retries_connection_refused(self):
        self._assert_retried_once_then_ok(_refused())

    def test_execute_strict_retries_dropped_connection(self):
        """VMstore ignores a refresh already queued, so a resend is safe."""
        self._assert_retried_once_then_ok(_aborted())

    def test_execute_strict_retries_connect_timeout(self):
        self._assert_retried_once_then_ok(
            requests.exceptions.ConnectTimeout('connect timed out'))

    def test_execute_strict_retries_refresh_queue_full(self):
        """VMstore answers a full refresh queue with HTTP 500 ERR-API-9926."""
        self._assert_retried_once_then_ok(
            _make_response(500, REFRESH_QUEUE_FULL_ERROR, method='POST'))

    def test_execute_strict_retries_429(self):
        """VMstore does not send 429 for a refresh; retrying it is harmless."""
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
        self.assertEqual('TIMEOUT', exc.code)

    def test_execute_strict_does_not_retry_tls_error(self):
        exc = self._assert_not_retried(
            requests.exceptions.SSLError('certificate verify failed'))
        self.assertEqual('TRANSPORT_ERROR', exc.code)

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

    def test_execute_strict_last_no_answer_raises_connection_error(self):
        """VME-49: the same codes as _execute, never RESOURCE_NOT_FOUND."""
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[_refused(), _refused()]) as send:
            exc = self.assertRaises(
                api.VmstoreException, self.proxy._execute_strict,
                'post', 'cinder/host/refresh')
        self.assertEqual(2, send.call_count)
        self.assertEqual('CONNECTION_ERROR', exc.code)
        self.assertIn('Connection refused', str(exc))

    def test_execute_strict_login_failure_is_a_vmstore_exception(self):
        """A 401 whose login cannot connect raises like any no answer."""
        unauthorized = _make_response(401, {'code': 'ERR-API-0104',
                                            'message': 'Invalid session'})
        ok = _make_response(200, {'status': 'ok'})
        login = mock.Mock(side_effect=[
            api.VmstoreException(code='CONNECTION_ERROR', message='refused'),
            True])
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[unauthorized, unauthorized, ok]), \
                mock.patch.object(self.proxy, '_auth', login):
            result = self.proxy._execute_strict('post', 'cinder/host/refresh')
        self.assertEqual({'status': 'ok'}, result)
        self.proxy.delay.assert_called_once_with(1)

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

    def test_clone_busy_is_not_sent_again(self):
        """VME-49: a clone POST that reached VMstore is never sent again.

        Before, any other error answer sent it again, which could make a
        second clone.
        """
        error = api.VmstoreException(
            {'code': 'RESOURCE_BUSY', 'message': 'busy'}, http_status=500)
        with mock.patch.object(self.proxy, '_attempt',
                               side_effect=[error, {'ok': 1}]) as attempt:
            self.assertRaises(api.VmstoreException, self.clones.create, {})
        attempt.assert_called_once()

    def test_clone_resource_exist_is_success(self):
        error = api.VmstoreException(code='RESOURCE_EXIST')
        with mock.patch.object(self.proxy, '_attempt', side_effect=error):
            self.assertIsNone(self.clones.create({}))

    def test_clone_not_sent_is_sent_again(self):
        """VME-49: a clone POST that never reached VMstore is sent again."""
        ok = _make_response(200, {'ok': 1}, method='POST')
        with mock.patch.object(self.proxy, '_send_raw',
                               side_effect=[_refused(), ok]) as send:
            self.assertEqual({'ok': 1}, self.clones.create({}))
        self.assertEqual(2, send.call_count)


class VmstoreProxyResendTestCase(test.TestCase):
    """VME-49: which failures _execute sends again, per verb.

    Any request is sent again when it never reached VMstore (connection
    refused, host name not resolved, connect timeout). GET and DELETE are
    also sent again after a 5xx answer or a dropped connection. A POST is
    not: POST cinder/snapshot, POST cinder/clone and POST vm (remote clone)
    create objects, and before VME-49 an error answer sent them again,
    which could make a second snapshot or clone. No 4xx is sent again,
    except once after logging in again on a 401. A read timeout is never
    sent again. Transport errors are raised as VmstoreException, never as
    RESOURCE_NOT_FOUND, which delete() counts as deleted.
    """

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyResendTestCase, self).setUp()
        self.proxy = self._proxy(retries=2)

    @staticmethod
    def _proxy(retries):
        with mock.patch('requests.Session'):
            proxy = api.VmstoreProxy('nfs', 'b', _proxy_conf(retries=retries))
        proxy.delay = mock.Mock(return_value=0)
        proxy.update_host = mock.Mock()
        return proxy

    def _run(self, call, *answers, proxy=None):
        """Run call while _send_raw gives answers in turn.

        :returns: (what call returned or raised, the _send_raw mock)
        """
        proxy = proxy or self.proxy
        with mock.patch.object(proxy, '_send_raw',
                               side_effect=list(answers)) as send:
            try:
                result = call()
            except Exception as exc:
                result = exc
        return result, send

    def _creates(self):
        """The POSTs that create objects on VMstore, by path."""
        return [
            ('cinder/snapshot',
             lambda: self.proxy.snapshots.create({'file': 'volume-1'})),
            ('vm',
             lambda: self.proxy.virtual_machines.create({'name': 'vm-1'})),
            ('cinder/clone',
             lambda: self.proxy.clones.create({'destinationPaths': 'd'})),
        ]

    def _assert_raised(self, result, code, path=None):
        self.assertIsInstance(result, api.VmstoreException,
                              '%s raised %r' % (path, result))
        self.assertEqual(code, result.code, path)

    # GET

    def test_get_connection_refused_then_ok_sends_twice(self):
        result, send = self._run(lambda: self.proxy.get('virtualDisk'),
                                 _refused(), _make_response(200, {'a': 1}))
        self.assertEqual({'a': 1}, result)
        self.assertEqual(2, send.call_count)
        self.proxy.delay.assert_called_once_with(1)

    def test_get_read_timeout_sends_once_and_raises_timeout(self):
        result, send = self._run(
            lambda: self.proxy.get('virtualDisk'),
            requests.exceptions.ReadTimeout('read timed out'),
            _make_response(200, {'a': 1}))
        self._assert_raised(result, 'TIMEOUT')
        self.assertEqual(1, send.call_count)

    def test_get_dropped_connection_is_sent_again(self):
        result, send = self._run(lambda: self.proxy.get('virtualDisk'),
                                 _aborted(), _make_response(200, {'a': 1}))
        self.assertEqual({'a': 1}, result)
        self.assertEqual(2, send.call_count)

    def test_get_and_delete_5xx_are_sent_again(self):
        busy = {'code': 'RESOURCE_BUSY', 'message': 'busy'}
        for method in ('get', 'delete'):
            result, send = self._run(
                lambda: getattr(self.proxy, method)('task/1'),
                _make_response(500, busy, method=method.upper()),
                _make_response(503, {'message': 'unavailable'},
                               method=method.upper()),
                _make_response(200, {'a': 1}, method=method.upper()))
            self.assertEqual({'a': 1}, result, method)
            self.assertEqual(3, send.call_count, method)

    def test_get_refused_every_time_raises_connection_error(self):
        result, send = self._run(lambda: self.proxy.get('virtualDisk'),
                                 _refused(), _refused(), _refused())
        self._assert_raised(result, 'CONNECTION_ERROR')
        self.assertEqual(3, send.call_count)

    def test_retry_count_zero_sends_once(self):
        proxy = self._proxy(retries=0)
        result, send = self._run(lambda: proxy.get('virtualDisk'),
                                 _refused(), proxy=proxy)
        self._assert_raised(result, 'CONNECTION_ERROR')
        self.assertEqual(1, send.call_count)

    def test_paginated_get_wraps_transport_error_on_next_page(self):
        page = {'items': [{'id': 'a'}],
                'links': [{'rel': 'next',
                           'href': 'https://host/api/v310/snapshot?page=2'}]}
        timeout = requests.exceptions.ReadTimeout('read timed out')
        result, send = self._run(lambda: self.proxy.get('snapshot'),
                                 _make_response(200, page), timeout)
        self._assert_raised(result, 'TIMEOUT')
        self.assertEqual(2, send.call_count)

    # POST cinder/snapshot, POST vm (remote clone), POST cinder/clone

    def test_create_500_sends_once_and_raises(self):
        for path, create in self._creates():
            result, send = self._run(
                create,
                _make_response(500, {'code': 'ERR-API-3106',
                                     'message': 'Create snapshot failed.'},
                               method='POST'),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self._assert_raised(result, 'ERR-API-3106', path)
            self.assertEqual(1, send.call_count, path)
            self.assertEqual(('post', path), send.call_args.args[:2])

    def test_create_busy_sends_once_and_raises(self):
        for path, create in self._creates():
            result, send = self._run(
                create,
                _make_response(500, {'code': 'RESOURCE_BUSY',
                                     'message': 'busy'}, method='POST'),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self._assert_raised(result, 'RESOURCE_BUSY', path)
            self.assertEqual(1, send.call_count, path)

    def test_create_connect_timeout_then_ok_sends_twice(self):
        for path, create in self._creates():
            result, send = self._run(
                create, requests.exceptions.ConnectTimeout('connect timed out'),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self.assertEqual(['array-uuid-1'], result, path)
            self.assertEqual(2, send.call_count, path)

    def test_create_connection_refused_then_ok_sends_twice(self):
        for path, create in self._creates():
            result, send = self._run(
                create, _refused(),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self.assertEqual(['array-uuid-1'], result, path)
            self.assertEqual(2, send.call_count, path)

    def test_create_read_timeout_sends_once_and_raises_timeout(self):
        for path, create in self._creates():
            result, send = self._run(
                create, requests.exceptions.ReadTimeout('read timed out'),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self._assert_raised(result, 'TIMEOUT', path)
            self.assertEqual(1, send.call_count, path)

    def test_create_dropped_connection_sends_once_and_raises(self):
        for path, create in self._creates():
            result, send = self._run(
                create, _aborted(),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self._assert_raised(result, 'CONNECTION_ABORTED', path)
            self.assertEqual(1, send.call_count, path)

    def test_create_resource_exist_sends_once(self):
        for path, create in self._creates():
            result, send = self._run(
                create,
                _make_response(409, {'code': 'RESOURCE_EXIST',
                                     'message': 'exists'}, method='POST'),
                _make_response(200, ['array-uuid-1'], method='POST'))
            self.assertIsNone(result, path)
            self.assertEqual(1, send.call_count, path)

    # Any verb

    def test_any_400_sends_once(self):
        bad = {'code': 'ERR-API-0006',
               'message': 'Request improperly formatted'}
        for method in ('get', 'delete', 'post', 'put'):
            result, send = self._run(
                lambda: getattr(self.proxy, method)('snapshot', {'a': 1}),
                _make_response(400, bad, method=method.upper()),
                _make_response(200, {'a': 1}, method=method.upper()))
            self._assert_raised(result, 'ERR-API-0006', method)
            self.assertEqual(1, send.call_count, method)

    def test_401_logs_in_again_and_resends_once(self):
        unauthorized = {'code': 'ERR-API-0104', 'message': 'Invalid session'}
        calls = [('get', lambda: self.proxy.get('virtualDisk')),
                 ('post', lambda: self.proxy.snapshots.create({'a': 1}))]
        for method, call in calls:
            with mock.patch.object(self.proxy, '_auth',
                                   return_value=True) as login:
                result, send = self._run(
                    call,
                    _make_response(401, unauthorized, method=method.upper()),
                    _make_response(200, ['ok'], method=method.upper()))
            self.assertEqual(['ok'], result, method)
            self.assertEqual(2, send.call_count, method)
            login.assert_called_once_with()

            # A second 401 is a 4xx like any other: not sent again.
            with mock.patch.object(self.proxy, '_auth',
                                   return_value=True) as login:
                result, send = self._run(
                    call,
                    _make_response(401, unauthorized, method=method.upper()),
                    _make_response(401, unauthorized, method=method.upper()),
                    _make_response(200, ['ok'], method=method.upper()))
            self._assert_raised(result, 'ERR-API-0104', method)
            self.assertEqual(2, send.call_count, method)
            login.assert_called_once_with()

    # DELETE

    def test_delete_read_timeout_is_not_taken_as_deleted(self):
        """3.0.9 typed every transport error RESOURCE_NOT_FOUND."""
        result, send = self._run(
            lambda: self.proxy.snapshots.delete('array-uuid-1'),
            requests.exceptions.ReadTimeout('read timed out'),
            _make_response(204, method='DELETE'))
        self._assert_raised(result, 'TIMEOUT')
        self.assertEqual(1, send.call_count)

    def test_delete_refused_every_time_is_not_taken_as_deleted(self):
        result, send = self._run(
            lambda: self.proxy.snapshots.delete('array-uuid-1'),
            _refused(), _refused(), _refused())
        self._assert_raised(result, 'CONNECTION_ERROR')
        self.assertEqual(3, send.call_count)

    def test_snapshot_delete_keeps_3107_and_not_found(self):
        shared = _make_response(500, SHARED_WITH_LIVE_FILE_ERROR,
                                method='DELETE')
        result, send = self._run(
            lambda: self.proxy.snapshots.delete('array-uuid-1'), shared)
        self._assert_raised(result, 'ERR-API-3107')
        self.assertEqual(1, send.call_count)

        missing = {'code': 'ERR-API-1404', 'message': 'Snapshot not found'}
        result, send = self._run(
            lambda: self.proxy.snapshots.delete('array-uuid-1',
                                                missing_ok=False),
            _make_response(404, missing, method='DELETE'))
        self._assert_raised(result, 'RESOURCE_NOT_FOUND')
        self.assertEqual(1, send.call_count)

        result, send = self._run(
            lambda: self.proxy.snapshots.delete('array-uuid-1'),
            _make_response(404, missing, method='DELETE'))
        self.assertIsNone(result)
        self.assertEqual(1, send.call_count)


class VmstoreTransportErrorTestCase(test.TestCase):
    """VME-49: each requests exception becomes a VmstoreException.

    3.0.10 to the 3.0.12 beta let them out of the REST client unwrapped.
    3.0.9 typed them all RESOURCE_NOT_FOUND, which delete() takes as
    deleted.
    """

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreTransportErrorTestCase, self).setUp()
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b',
                                          _proxy_conf(retries=0))

    def test_codes(self):
        cases = [
            (_refused(), 'CONNECTION_ERROR'),
            (requests.exceptions.ConnectTimeout('connect timed out'),
             'CONNECTION_ERROR'),
            (requests.exceptions.ReadTimeout('read timed out'), 'TIMEOUT'),
            (_aborted(), 'CONNECTION_ABORTED'),
            # No cause to show the request was not sent: it may have been.
            (requests.exceptions.ConnectionError('connection error'),
             'CONNECTION_ABORTED'),
            (requests.exceptions.ChunkedEncodingError('broken answer'),
             'CONNECTION_ABORTED'),
            (requests.exceptions.SSLError('certificate verify failed'),
             'TRANSPORT_ERROR'),
            (requests.exceptions.InvalidURL('bad URL'), 'TRANSPORT_ERROR'),
        ]
        for raised, code in cases:
            error = None
            with mock.patch.object(self.proxy, '_send_raw',
                                   side_effect=raised):
                try:
                    self.proxy.get('virtualDisk')
                except Exception as exc:
                    error = exc
            self.assertIsInstance(error, api.VmstoreException, repr(raised))
            self.assertEqual(code, error.code, repr(raised))
            self.assertIn(str(raised), str(error))
            self.assertIsNone(error.http_status, repr(raised))

    def test_answer_errors_carry_the_http_status(self):
        cases = [
            (_make_response(500, {'code': 'ERR-API-0007'}), 500),
            (_make_response(404, None, method='DELETE'), 404),
            (_make_response(404, {'message': 'VM does not exist'}), 404),
        ]
        for response, status in cases:
            content = self.proxy._parse_content(response)
            error = self.assertRaises(api.VmstoreException,
                                      self.proxy._check_error,
                                      response, content)
            self.assertEqual(status, error.http_status)

        html = _make_response(502)
        html.content = b'<html>Bad Gateway</html>'
        error = self.assertRaises(api.VmstoreException,
                                  self.proxy._parse_content, html)
        self.assertEqual(502, error.http_status)


class VmstoreProxyLoginTestCase(test.TestCase):
    """VME-49: the login in the constructor raises VmstoreException.

    _do_setup catches VmstoreException and tries again; the requests
    exception went past it.
    """

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreProxyLoginTestCase, self).setUp()

    def _construct(self, error):
        with mock.patch('requests.Session') as session:
            session.return_value.request.side_effect = error
            return self.assertRaises(api.VmstoreException, api.VmstoreProxy,
                                     'nfs', 'b', _proxy_conf())

    def test_login_connection_refused_raises_vmstore_exception(self):
        exc = self._construct(_refused())
        self.assertEqual('CONNECTION_ERROR', exc.code)

    def test_login_read_timeout_raises_vmstore_exception(self):
        exc = self._construct(requests.exceptions.ReadTimeout('read timed out'))
        self.assertEqual('TIMEOUT', exc.code)


class VmstoreRetryOptionsTestCase(test.TestCase):
    """VME-49: the retry counts cannot be negative."""

    def test_retry_counts_have_minimum_zero(self):
        for name in ('vmstore_rest_retry_count',
                     'vmstore_refresh_retry_count'):
            opt = [o for o in options.VMSTORE_CONNECTION_OPTS
                   if o.name == name][0]
            conf = cfg.ConfigOpts()
            conf.register_opt(opt)
            conf.set_override(name, 0)
            self.assertEqual(0, conf[name])
            self.assertRaises(ValueError, conf.set_override, name, -1)


class VmstoreCredentialLoggingTestCase(test.TestCase):
    """The VMstore password and session token never reach the log (TC-19).

    The driver logs every request at DEBUG with its body. The bundled 3.0.9
    logged the login body as it was, password included; _send_raw masks
    password-like keys since PR #14. Unique values make a leak easy to find.
    """

    PASSWORD = 'Pw-7c1e9b-must-not-be-logged'
    TOKEN = 'Tk-5d2a8f-must-not-be-logged'
    LOGGER = 'cinder.volume.drivers.vmstore.api'

    def setUp(self):
        set_vmstore_overrides()
        super(VmstoreCredentialLoggingTestCase, self).setUp()
        conf = _proxy_conf(retries=1)
        conf.vmstore_password = self.PASSWORD
        with mock.patch('requests.Session'):
            self.proxy = api.VmstoreProxy('nfs', 'b', conf)
        self.proxy.delay = mock.Mock(return_value=0)
        self.proxy.update_host = mock.Mock()
        # GET /api/info, which login reads first (not through _send).
        self.proxy.session.get.return_value = _make_response(
            200, {'preferredVersion': 'v310.205'})

    def _login_response(self):
        response = _make_response(200, {}, method='POST')
        response.cookies = {'JSESSIONID': self.TOKEN}
        return response

    def _logged(self, records, error=None):
        """All logged text; fails if it holds the password or the token."""
        text = '\n'.join(record.getMessage() for record in records)
        self.assertNotIn(self.PASSWORD, text)
        self.assertNotIn(self.TOKEN, text)
        if error is not None:
            self.assertNotIn(self.PASSWORD, str(error))
        return text

    def test_login_body_is_logged_masked(self):
        self.proxy.session.request.return_value = self._login_response()
        with self.assertLogs(self.LOGGER, level='DEBUG') as logs:
            self.assertTrue(self.proxy._auth())
        text = self._logged(logs.records)
        # The login request is logged, so the check above saw it.
        self.assertIn('/session/login', text)
        self.assertIn('***', text)

    def test_login_again_after_401_is_logged_masked(self):
        self.proxy.session.request.side_effect = [
            _make_response(401, {'code': 'ERR-API-0401',
                                 'message': 'Session expired'}),
            self._login_response(),
            _make_response(200, [{'id': '1'}]),
        ]
        with self.assertLogs(self.LOGGER, level='DEBUG') as logs:
            self.assertEqual([{'id': '1'}],
                             self.proxy._execute('get', 'some/path'))
        self.assertIn('/session/login', self._logged(logs.records))

    def test_failed_login_does_not_log_the_password(self):
        self.proxy.session.request.side_effect = _refused()
        with self.assertLogs(self.LOGGER, level='DEBUG') as logs:
            error = self.assertRaises(api.VmstoreException, self.proxy._auth)
        self.assertIn('/session/login', self._logged(logs.records, error))
