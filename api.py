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

"""VMstore REST API client for Cinder driver.

    Version history:

    .. code-block:: none
        3.0-beta - Initial driver version.
        3.0.6    - cache volume stats, filter list snapshots
        3.0.8    - Fix BUG: lock uuid Encode
        3.0.10   - Refactor -> Transport layer: proxy dispatch + request engine
        3.0.12   - [VME-34] Every DELETE 404 is typed RESOURCE_NOT_FOUND and
                   is not retried; delete(missing_ok=False) lets a caller
                   check that the object is really gone. Snapshot delete
                   does not retry ERR-API-3107 (snapshot still shared).
                   [VME-48] The refresh retry works: _execute_strict sends
                   cinder/host/refresh again, up to refresh_retries
                   (vmstore_refresh_retry_count) more times, after no
                   connection, a dropped connection, a 5xx answer (a full
                   refresh queue is HTTP 500 ERR-API-9926) or HTTP 429.
                   Other 4xx answers, TLS errors and read timeouts are
                   raised at once. Before, the first failure was raised.
                   VmstoreException keeps VMstore's causeDetails
                   (cause_details) for messages.
                   [VME-49] Transport errors are raised as VmstoreException
                   (CONNECTION_ERROR, CONNECTION_ABORTED, TIMEOUT,
                   TRANSPORT_ERROR), never RESOURCE_NOT_FOUND; error answers
                   carry http_status. A request is sent again only when it
                   never reached VMstore (any method), or for GET and
                   DELETE after a 5xx answer or a dropped connection.
                   Snapshot and clone POSTs (cinder/snapshot, cinder/clone,
                   vm) are never sent again once they may have reached
                   VMstore. No 4xx answer is sent again (a 401 logs in
                   again and resends once), nor a read timeout.
"""

import hashlib
import json
import posixpath
from typing import Any
from urllib import parse as urlparse

from eventlet import greenthread
from oslo_log import log as logging
from oslo_utils import strutils
import requests
import urllib3

from cinder import exception
from cinder.i18n import _

LOG = logging.getLogger(__name__)

ASYNC_WAIT = 0.25

# Codes of the VmstoreException raised when a request gets no answer
# (VME-49). Never RESOURCE_NOT_FOUND, which delete() counts as deleted.
#   CONNECTION_ERROR: the request never left: connection refused, host name
#     not resolved, connect timeout. Safe to send again, whatever the verb.
#   CONNECTION_ABORTED: the connection dropped once the request may have
#     gone out ("Connection aborted", reset, broken answer).
#   TIMEOUT: no answer within vmstore_rest_read_timeout; VMstore has the
#     request.
#   TRANSPORT_ERROR: anything else, such as TLS errors.
CONNECTION_ERROR = 'CONNECTION_ERROR'
CONNECTION_ABORTED = 'CONNECTION_ABORTED'
TIMEOUT = 'TIMEOUT'
TRANSPORT_ERROR = 'TRANSPORT_ERROR'

# Verbs that may be sent again after VMstore may have received them.
IDEMPOTENT_METHODS = ('get', 'delete')


class VmstoreException(exception.VolumeDriverException):
    """Exception class for VMstore driver errors.

    http_status is the HTTP status of VMstore's answer, or None when there
    was no answer.
    """

    def __init__(self, data=None, http_status=None, **kwargs):
        self.http_status = http_status
        defaults = {
            'typeId': 'VmstoreError',
            'code': 'ERR_API',
            'source': 'CinderDriver',
            'message': 'Unknown error',
            'causeDetails': 'No details'
        }
        if isinstance(data, dict):
            for key in defaults:
                if key in kwargs:
                    continue
                if key in data:
                    kwargs[key] = data[key]
                else:
                    kwargs[key] = defaults[key]
        elif isinstance(data, str):
            if 'causeDetails' not in kwargs:
                kwargs['causeDetails'] = data
        for key in defaults:
            if key not in kwargs:
                kwargs[key] = defaults[key]
        if (kwargs['causeDetails'] == defaults['causeDetails'] and
                kwargs.get('message') and
                kwargs['message'] != defaults['message']):
            kwargs['causeDetails'] = kwargs['message']
        message = ('%(causeDetails)s (source: %(source)s, '
                   'typeId: %(typeId)s, code: %(code)s)') % kwargs
        self.code = kwargs['code']
        # VMstore's reason, for messages that quote it (VME-48).
        self.cause_details = kwargs['causeDetails']
        del kwargs['causeDetails']
        super(VmstoreException, self).__init__(message)


class VmstoreCollections(object):
    # Delete errors that are final: retrying cannot change the answer.
    DELETE_NO_RETRY_CODES = ('RESOURCE_NOT_FOUND',)

    def __init__(self, proxy):
        self.proxy = proxy
        self.namespace = 'vmstore'
        self.prefix = 'instance'
        self.root = '/collections'
        self.subj = 'collection'
        self.properties = []

    def path(self, name):
        quoted_name = urlparse.quote_plus(name)
        return posixpath.join(self.root, quoted_name)

    def key(self, name):
        return '%s:%s_%s' % (self.namespace, self.prefix, name)

    def get(self, payload):
        LOG.debug('Get properties of %(subj)s %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        return self.proxy.get(self.root, payload)

    def set(self, payload=None):
        LOG.debug('Modify properties of %(subj)s %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        return self.proxy.put(self.root, payload)

    def list(self, payload=None):
        LOG.debug('Getting list of %(subj)s: %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        return self.proxy.get(self.root, payload)

    def create(self, payload=None):
        LOG.debug('Create %(subj)s: %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        try:
            return self.proxy.post(self.root, payload)
        except VmstoreException as error:
            if error.code != 'RESOURCE_EXIST':
                raise

    def delete(self, payload, missing_ok=True):
        """Delete one object.

        A NotFound answer is final and is not retried. With missing_ok (the
        default) it counts as deleted. Callers that must know the object is
        really gone pass missing_ok=False and get the RESOURCE_NOT_FOUND
        error, because VMstore can answer NotFound for an object that still
        exists (VME-34).
        """
        LOG.debug('Delete %(subj)s %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        path = self.path(payload)
        try:
            return self.proxy.delete(
                path, payload, no_retry_codes=self.DELETE_NO_RETRY_CODES)
        except VmstoreException as error:
            if error.code == 'RESOURCE_NOT_FOUND' and missing_ok:
                LOG.debug('Resource not found during delete, treating as '
                          'success: %(payload)s', {'payload': payload})
                return
            raise


class VmstoreClones(VmstoreCollections):
    # ERR-API-3206 (CLONE_REQUEST_FAILED) is not retried: the array already
    # retries a clone while its filesystem service is busy, and after a
    # failed attempt the destination path may exist, so another request
    # fails the same way (VMTS-225). Since VME-49 no POST is sent again
    # once VMstore may have it (see VmstoreProxy._execute); the code stays
    # listed so the clone never depends on that rule alone.
    NO_RETRY_CODES = ('ERR-API-3206',)

    def __init__(self, proxy):
        super(VmstoreClones, self).__init__(proxy)
        self.root = 'cinder/clone'
        self.subj = 'Clones'

    def create(self, payload=None):
        LOG.debug('Create %(subj)s: %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        try:
            return self.proxy.post(self.root, payload,
                                   no_retry_codes=self.NO_RETRY_CODES)
        except VmstoreException as error:
            if error.code != 'RESOURCE_EXIST':
                raise


class VmstoreVirtualDisks(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreVirtualDisks, self).__init__(proxy)
        self.root = 'virtualDisk'
        self.subj = 'VirtualDisk'

    def get(self, uuid):
        path = '%s?uuid=%s' % (self.root, uuid)
        return self.proxy.get(path)


class VmstoreSnapshots(VmstoreCollections):
    # ERR-API-3107 is VMstore's DELETE_SNAPSHOT_FAILED: VMstore answers every
    # refused snapshot delete, other than not found, with this code and puts
    # the reason in causeDetails. For a shared snapshot (clones, or a
    # leftover clone directory, still use it) the reason is "its live VM is
    # still present", which is filesystem error 27035
    # (CANNOT_DELETE_SHARED_SNAPSHOT_WITH_LIVE_FILE; the number itself is
    # not in the answer), or "has younger or older siblings". It cannot be
    # deleted until they are gone, so retrying only delays the answer by
    # about 30 s (VME-34, VME-48).
    DELETE_NO_RETRY_CODES = ('RESOURCE_NOT_FOUND', 'ERR-API-3107')

    def __init__(self, proxy):
        super(VmstoreSnapshots, self).__init__(proxy)
        self.root = 'snapshot'
        self.subj = 'VolumeSnapshot'

    def list(self, payload=None):
        """List snapshots with optional filtering.

        :param payload: Dict of filter parameters (e.g. {'contain': name}).
                        Keys and values are URL-encoded into the query string.
        :return: List of snapshots matching the filters
        """
        path = self.root
        if payload and isinstance(payload, dict):
            query_params = []
            for key, value in payload.items():
                encoded_value = urlparse.quote_plus(str(value))
                query_params.append('%s=%s' % (key, encoded_value))
            if query_params:
                path = '%s?%s' % (self.root, '&'.join(query_params))
        LOG.debug('Getting list of %(subj)s with path: %(path)s',
                  {'subj': self.subj, 'path': path})
        return self.proxy.get(path)

    def create(self, payload=None):
        LOG.debug('Create %(subj)s: %(payload)s',
                  {'subj': self.subj, 'payload': payload})
        path = posixpath.join('cinder', self.root)
        try:
            return self.proxy.post(path, payload)
        except VmstoreException as error:
            if error.code != 'RESOURCE_EXIST':
                raise


class VmstoreAppliance(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreAppliance, self).__init__(proxy)
        self.root = 'appliance'
        self.subj = 'appliance'

    def getAllIPs(self):
        path = posixpath.join(self.root, 'default', 'ips')
        return self.proxy.get(path)


class VmstoreCinderRefresh(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreCinderRefresh, self).__init__(proxy)
        self.root = 'cinder/host/refresh'
        self.subj = 'cinderRefresh'

    def create(self, payload=None):
        """Ask VMstore to refresh the hypervisor.

        Overrides base create() to use _execute_strict, which retries only
        failures that another attempt can fix, with its own budget
        (vmstore_refresh_retry_count), and then raises. VMstore ignores a
        refresh for a host already in its queue, so the request is retried
        like a GET. The caller, refresh_hypervisor, logs the failure and
        goes on.
        """
        LOG.debug('Create %s: %s', self.subj, payload)
        return self.proxy._execute_strict('post', self.root, payload)


class VmstoreDatastore(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreDatastore, self).__init__(proxy)
        self.root = 'datastore'
        self.subj = 'datastore'

    def getReplicationPaths(self):
        path = posixpath.join(self.root, 'default', 'replicationPath')
        return self.proxy.get(path)


class VmstoreVirtualMachines(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreVirtualMachines, self).__init__(proxy)
        self.root = 'vm'
        self.subj = 'VirtualMachines'


class VmstoreTasks(VmstoreCollections):
    def __init__(self, proxy):
        super(VmstoreTasks, self).__init__(proxy)
        self.root = 'task'
        self.subj = 'Tasks'

    def getTaskById(self, task_id):
        path = posixpath.join(self.root, task_id)
        return self.proxy.get(path)

class VmstoreProxy(object):
    def __init__(self, proto, backend, conf, client_version=None):
        self.clones = VmstoreClones(self)
        self.virtual_disk = VmstoreVirtualDisks(self)
        self.snapshots = VmstoreSnapshots(self)
        self.appliance = VmstoreAppliance(self)
        self.cinder_refresh = VmstoreCinderRefresh(self)
        self.datastore = VmstoreDatastore(self)
        self.virtual_machines = VmstoreVirtualMachines(self)
        self.tasks = VmstoreTasks(self)
        self.version = None
        self.lock = None
        # REST API minor version negotiated at login via fullApiVersion.
        # Left None until fetched from /api/info; without it the appliance
        # falls back to a very old schema (e.g. no ipCidr on appliance IPs).
        self.api_version = None

        if client_version is None:
            client_version = 'Tintri-Cinder-Driver'
        self.headers = {
            'Content-Type': 'application/json',
            'X-XSS-Protection': '1',
            'Tintri-Api-Client': client_version
        }
        self.scheme = conf.vmstore_rest_protocol
        self.host = conf.vmstore_rest_address
        self.port = conf.vmstore_rest_port
        self.username = conf.vmstore_user
        self.password = conf.vmstore_password
        self.backend = backend
        self.retries = conf.vmstore_rest_retry_count
        self.refresh_retries = conf.vmstore_refresh_retry_count
        self.backoff = conf.vmstore_rest_backoff_factor
        self.timeout = (conf.vmstore_rest_connect_timeout,
                        conf.vmstore_rest_read_timeout)
        self.session = requests.Session()
        self.session.verify = conf.driver_ssl_cert_verify
        self.session.auth = (self.username, self.password)
        if self.session.verify and conf.driver_ssl_cert_path:
            self.session.verify = conf.driver_ssl_cert_path
        self.session.headers.update(self.headers)
        if not conf.driver_ssl_cert_verify:
            requests.packages.urllib3.disable_warnings()
        self.token = ""
        # Log in up front so the session negotiates the appliance's preferred
        # API version (fullApiVersion). This must happen before any request so
        # responses use the modern schema rather than the basic-auth default.
        self._auth()
        self.update_lock()

    # ------------------------------------------------------------------
    # Public HTTP interface — four explicit verbs
    # ------------------------------------------------------------------

    def get(self, path, payload=None):
        return self._execute('get', path, payload)

    def post(self, path, payload=None, no_retry_codes=()):
        return self._execute('post', path, payload,
                             no_retry_codes=no_retry_codes)

    def delete(self, path, payload=None, no_retry_codes=()):
        return self._execute('delete', path, payload,
                             no_retry_codes=no_retry_codes)

    def put(self, path, payload=None):
        return self._execute('put', path, payload)

    # ------------------------------------------------------------------
    # Execution engine
    # ------------------------------------------------------------------

    def _execute(self, method, path, payload=None, no_retry_codes=()):
        """Send a request, and send it again only when that is safe.

        Up to retries (vmstore_rest_retry_count) more sends, each after
        delay() and update_host(), while _may_resend allows it: the request
        never reached VMstore (CONNECTION_ERROR), whatever the verb, or the
        verb is GET or DELETE and VMstore answered 5xx (RESOURCE_BUSY
        included) or the connection dropped (CONNECTION_ABORTED).

        Raised at once: any 4xx (a 401 logs in again and resends once
        within the attempt, see _attempt), a read timeout (TIMEOUT), TLS
        and other transport errors, a code in no_retry_codes, and any
        failure of a POST or PUT that may have reached VMstore. POST
        cinder/snapshot, POST cinder/clone and POST vm (remote clone)
        create objects, so a resend could make a second one (VME-49).
        After the last attempt its error is raised.
        """
        info = '%s %s' % (method.upper(), self.url(path))
        attempts = max(self.retries, 0) + 1
        for attempt in range(attempts):
            if attempt:
                self.delay(attempt)
                self.update_host()
                LOG.debug('Retry %s attempt %s/%s', info, attempt,
                          self.retries)
            try:
                return self._attempt(method, path, payload)
            except VmstoreException as exc:
                LOG.error('Failed %s: %s', info, exc)
                if (exc.code in no_retry_codes
                        or not self._may_resend(
                            exc, method in IDEMPOTENT_METHODS)):
                    raise
                if attempt == attempts - 1:
                    LOG.error('Reached maximum %s retries for %s',
                              self.retries, info)
                    raise

    @staticmethod
    def _may_resend(error, idempotent):
        """True if sending the failed request again is safe and may help.

        :param error: the VmstoreException the request failed with
        :param idempotent: True if VMstore may get the request twice
        """
        if error.code == CONNECTION_ERROR:
            return True
        if not idempotent:
            return False
        if error.http_status is not None:
            return error.http_status >= requests.codes.server_error
        return error.code in (CONNECTION_ABORTED, 'RESOURCE_BUSY')

    def _execute_strict(self, method, path, payload=None):
        """Send a request with its own retry budget, refresh_retries.

        Used by VmstoreCinderRefresh, whose request VMstore may get twice:
        it ignores a refresh for a host already in its queue. Up to
        refresh_retries more attempts (vmstore_refresh_retry_count), each
        after delay() and update_host() as in _execute, when _may_resend
        allows it for an idempotent request: no connection
        (CONNECTION_ERROR), a dropped connection (CONNECTION_ABORTED) or a
        5xx answer. VMstore answers a full refresh queue with HTTP 500
        ERR-API-9926 (OPENSTACK_HOST_REFRESH_TOO_MANY_REQUESTS). HTTP 429
        is retried too; VMstore does not send it for a refresh. Raised at
        once: other 4xx answers, TLS errors (TRANSPORT_ERROR), and a read
        timeout (TIMEOUT): VMstore queues the refresh and answers at once,
        so a read timeout means it has the request, and another attempt
        could wait vmstore_rest_read_timeout again. A 401 logs in again and
        resends once within the attempt, as _attempt does.

        The error raised after the last attempt has the same form as with
        one attempt: no answer raises the codes _execute uses (VME-49;
        before, RESOURCE_NOT_FOUND), an error answer raises VMstore's
        error. Before VME-48 the first failure was raised at once, so the
        option never added an attempt.
        """
        attempts = max(self.refresh_retries, 0) + 1
        info = '%s %s' % (method.upper(), self.url(path))
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                self.delay(attempt - 1)
                self.update_host()
            try:
                response = self._send(method, path, payload)
                if (response.status_code == requests.codes.unauthorized
                        and self._auth()):
                    response = self._send(method, path, payload)
                if response.ok:
                    return self._parse_content(response)
                error = VmstoreException(self._parse_content(response),
                                         http_status=response.status_code)
            except VmstoreException as exc:
                error = exc
            retriable = (
                self._may_resend(error, idempotent=True)
                or error.http_status == requests.codes.too_many_requests)
            if not retriable or attempt == attempts:
                raise error
            LOG.warning('%(info)s failed (attempt %(attempt)s of '
                        '%(attempts)s), retrying: %(err)s',
                        {'info': info, 'attempt': attempt,
                         'attempts': attempts, 'err': error})

    def _attempt(self, method, path, payload=None):
        """Single attempt: send request, re-auth on 401, collect response."""
        response = self._send(method, path, payload)
        if response.status_code == requests.codes.unauthorized:
            if self._auth():
                response = self._send(method, path, payload)
        return self._collect(method, response)

    def _collect(self, method, response):
        """Parse response and follow pagination links for GET requests.

        Pagination uses an explicit loop rather than recursive hook callbacks,
        making each page fetch visible and independently testable.
        """
        content = self._parse_content(response)
        # Raises for every error response, so only successes go past here.
        self._check_error(response, content)

        # Some endpoints return None or 0 for success with no body
        if content is None or content == 0:
            return content

        # POST 201 Created with items: return immediately, no pagination
        if (response.status_code == requests.codes.created
                and isinstance(content, dict)
                and 'items' in content):
            return content['items']

        # Non-paginated response or non-GET verb: return content as-is
        if (method != 'get'
                or not isinstance(content, dict)
                or 'items' not in content):
            return content

        # Paginated GET: explicit loop
        results = list(content['items'])
        next_path, next_payload = self._next_link(content)
        while next_path:
            r = self._send('get', next_path, next_payload)
            c = self._parse_content(r)
            self._check_error(r, c)
            if isinstance(c, dict):
                results.extend(c.get('items', []))
                next_path, next_payload = self._next_link(c)
            else:
                break
        return results

    # ------------------------------------------------------------------
    # HTTP primitives
    # ------------------------------------------------------------------

    def _send(self, method, path, payload=None):
        """Send one request with _send_raw.

        A requests exception is raised as a VmstoreException with one of
        the codes CONNECTION_ERROR, CONNECTION_ABORTED, TIMEOUT or
        TRANSPORT_ERROR (VME-49). Before, it went past every caller that
        handles VmstoreException.
        """
        try:
            return self._send_raw(method, path, payload)
        except requests.exceptions.RequestException as exc:
            raise VmstoreException(
                code=self._transport_error_code(exc),
                message='%s %s: %s' % (method.upper(), self.url(path),
                                       exc)) from exc

    @staticmethod
    def _transport_error_code(exc):
        """Return the VmstoreException code for a requests exception."""
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return CONNECTION_ERROR
        if isinstance(exc, requests.exceptions.Timeout):
            return TIMEOUT
        if isinstance(exc, requests.exceptions.SSLError):
            return TRANSPORT_ERROR
        if isinstance(exc, requests.exceptions.ConnectionError):
            # Refused or unresolved: urllib3 could not open a connection,
            # so nothing was sent. Without that cause the request may have
            # gone out before the connection dropped.
            cause = exc.args[0] if exc.args else None
            if isinstance(cause, urllib3.exceptions.MaxRetryError):
                cause = cause.reason
            if isinstance(cause, (urllib3.exceptions.NewConnectionError,
                                  urllib3.exceptions.ConnectTimeoutError)):
                return CONNECTION_ERROR
            return CONNECTION_ABORTED
        if isinstance(exc, (requests.exceptions.ChunkedEncodingError,
                            requests.exceptions.ContentDecodingError)):
            return CONNECTION_ABORTED
        return TRANSPORT_ERROR

    def _send_raw(self, method, path, payload=None):
        """Send one HTTP request. No retry, no error handling, no side effects."""
        if method not in ('get', 'post', 'put', 'delete'):
            raise VmstoreException(
                code='INVALID_ARGUMENT',
                message=_('Request method %s not supported') % method)
        if not path:
            raise VmstoreException(
                code='INVALID_ARGUMENT',
                message=_('Request path is required'))
        url = self.url(path)
        kwargs: dict[str, Any] = {'timeout': self.timeout}
        if payload and method in ('post', 'put'):
            kwargs['data'] = json.dumps(payload)
        if 'v310/appliance' not in url:
            # Mask password/secret-like keys so credentials never hit the logs.
            safe_payload = (strutils.mask_dict_password(payload)
                            if isinstance(payload, dict) else payload)
            LOG.debug('%s %s %s', method.upper(), url, safe_payload)
        return self.session.request(method, url, **kwargs)

    def _parse_content(self, response):
        """Parse JSON response body. Returns None for empty responses."""
        if not response.content:
            return None
        try:
            return json.loads(response.content)
        except (TypeError, ValueError) as exc:
            raise VmstoreException(
                code='INVALID_ARGUMENT',
                message=_('JSON parse error on response: %s') % exc,
                http_status=response.status_code)

    def _check_error(self, response, content):
        """Raise VmstoreException for every error response.

        Typed codes:
          - Any DELETE 404, whatever its wording ("Failed to lookup" and the
            ResourceNotFoundException text alike): RESOURCE_NOT_FOUND.
            VmstoreCollections.delete() decides whether a missing object
            counts as deleted (VME-34).
          - Any response whose message says 'does not exist':
            RESOURCE_NOT_FOUND. A GET 404 with other text is left untyped,
            because it can also mean a wrong endpoint or API version.
          - 500 RESOURCE_BUSY: propagated so the caller can retry.

        Every error carries the answer's HTTP status (http_status), which
        _execute uses to decide whether to send the request again.
        Snapshot-delete with active clones is logged before raising.
        """
        if response.ok:
            return
        status = response.status_code
        if (status == requests.codes.not_found
                and response.request.method == 'DELETE'):
            if isinstance(content, dict):
                raise VmstoreException(content, code='RESOURCE_NOT_FOUND',
                                       http_status=status)
            raise VmstoreException(code='RESOURCE_NOT_FOUND',
                                   message=_('Not found (HTTP 404)'),
                                   http_status=status)
        # Typed not-found
        if (isinstance(content, dict)
                and content.get('message')
                and 'does not exist' in content['message']):
            raise VmstoreException(content['message'],
                                   code='RESOURCE_NOT_FOUND',
                                   http_status=status)
        # Resource busy — let the retry loop handle it
        if (status == requests.codes.server_error
                and isinstance(content, dict)
                and content.get('code') == 'RESOURCE_BUSY'):
            raise VmstoreException(content, http_status=status)
        # Shared snapshot on delete: VMstore's text for filesystem error
        # 27035, sent with ERR-API-3107 (see VmstoreSnapshots).
        if (isinstance(content, dict)
                and 'live VM is still present' in (
                    content.get('causeDetails') or '')):
            LOG.info('VMstore refused to delete a snapshot that clones '
                     'still use (ERR-API-3107, filesystem error 27035)')
        raise VmstoreException(content, http_status=status)

    def _next_link(self, content):
        """Return (path, payload) for the next page link, or (None, None)."""
        for link in content.get('links', []):
            if isinstance(link, dict) and link.get('rel') == 'next':
                href = link.get('href', '')
                parsed = urlparse.urlparse(href)
                payload = urlparse.parse_qs(parsed.query)
                return parsed.path, payload
        return None, None

    def _auth(self):
        """Re-authenticate and update session token. Returns True on success.

        Sends fullApiVersion so the appliance serves the modern API schema
        (e.g. ipCidr on appliance IPs). On success the session cookie becomes
        the sole credential; basic auth is dropped so the negotiated version
        governs every subsequent request.
        """
        payload = {
            'username': self.username,
            'typeId': ('com.tintri.api.rest.vcommon.dto.rbac.'
                       'RestApiCredentials'),
            'password': self.password,
        }
        version = self._get_preferred_api_version()
        if version:
            payload['fullApiVersion'] = version
        self.delete_bearer()
        # Transport errors are VmstoreExceptions (VME-49), which _do_setup
        # catches to try again.
        response = self._send('post', '/session/login', payload)
        if 'JSESSIONID' in response.cookies:
            token = response.cookies['JSESSIONID']
            if token:
                self.update_token(token)
                # Rely on the versioned session cookie, not basic auth, so the
                # appliance keeps using the fullApiVersion we negotiated.
                self.session.auth = None
                return True
        return False

    def _get_preferred_api_version(self):
        """Return the appliance's preferred REST API version from /api/info.

        The value is cached after the first successful lookup. Returns None on
        any failure so login can still proceed (falling back to the default
        API version). Note /api/info lives outside the /api/v310 base path, so
        the URL is built directly rather than via url().
        """
        if self.api_version:
            return self.api_version
        netloc = '%s:%d' % (self.host, self.port)
        info_url = urlparse.urlunsplit(
            (self.scheme, netloc, '/api/info', None, None))
        try:
            response = self.session.get(info_url, timeout=self.timeout)
            content = self._parse_content(response)
            if isinstance(content, dict) and content.get('preferredVersion'):
                self.api_version = content['preferredVersion']
                LOG.info('Using VMstore preferred API version %s',
                         self.api_version)
        except Exception as exc:
            LOG.warning('Could not fetch preferred API version from '
                        '%(url)s: %(err)s', {'url': info_url, 'err': exc})
        return self.api_version

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def delete_bearer(self):
        if 'Authorization' in self.session.headers:
            del self.session.headers['Authorization']

    def update_bearer(self, token):
        bearer = 'JSESSIONID=%s' % token
        self.session.headers['cookie'] = bearer

    def update_token(self, token):
        self.token = token
        self.update_bearer(token)

    def update_host(self):
        self.update_lock()
        self.update_bearer(self.token)

    def update_lock(self):
        """Refresh the appliance UUID-based coordination lock.

        Uses _attempt (single try, no retry) rather than the public get() to
        avoid infinite recursion: _execute calls update_host() between retries,
        which calls update_lock(), which must not re-enter _execute.
        """
        try:
            result = self._attempt('get', 'appliance')
            if not result:
                return False
            uuid = result[0]['uuid']
        except Exception:
            return False

        lock = uuid['uuid'].encode('utf-8')
        self.lock = hashlib.md5(lock, usedforsecurity=False).hexdigest()
        LOG.info('Coordination lock for group %(backend)s: %(lock)s',
                 {'backend': self.backend, 'lock': self.lock})
        return True

    def url(self, path=None):
        if not path:
            path = ''
        netloc = '%s:%d/api/v310' % (self.host, self.port)
        components = (self.scheme, netloc, path, None, None)
        return urlparse.urlunsplit(components)

    def delay(self, attempt, sync=True):
        backoff = self.backoff
        if not sync:
            backoff = ASYNC_WAIT
        if self.retries > 0:
            attempt %= self.retries
            if attempt == 0:
                attempt = self.retries
        interval = float(backoff * (2 ** (attempt - 1)))
        LOG.debug('Waiting for %(interval)s seconds', {'interval': interval})
        greenthread.sleep(interval)  # type: ignore # eventlet accepts float seconds
        return interval
