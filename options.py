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

"""Configuration options for VMstore Cinder driver."""

from oslo_config import cfg

from cinder.volume import configuration as config

VMSTORE_CONNECTION_OPTS = [
    cfg.StrOpt('vmstore_rest_protocol',
               default='https',
               choices=['http', 'https'],
               help='Vmstore RESTful API interface protocol.'),
    cfg.IntOpt('vmstore_rest_port',
               default=443,
               help='Vmstore RESTful API interface port'),
    cfg.StrOpt('vmstore_user',
               default='admin',
               help='User name to connect to Vmstore RESTful API '
                    'interface.'),
    cfg.StrOpt('vmstore_password',
               secret=True,
               help='User password to connect to Vmstore RESTful API '
                    'interface.'),
    cfg.StrOpt('vmstore_rest_address',
               help='IP address or hostname for management '
                    'communication with Vmstore RESTful API interface.'),
    cfg.FloatOpt('vmstore_rest_connect_timeout',
                 default=30,
                 help='Specifies the time limit (in seconds), within '
                      'which the connection to Vmstore RESTful '
                      'API interface must be established.'),
    cfg.FloatOpt('vmstore_rest_read_timeout',
                 default=300,
                 help='Specifies the time limit (in seconds), '
                      'within which Vmstore RESTful API '
                      'interface must send a response.'),
    cfg.FloatOpt('vmstore_rest_backoff_factor',
                 default=1,
                 help='Specifies the backoff factor to apply between '
                      'connection attempts to Vmstore RESTful '
                      'API interface.'),
    cfg.IntOpt('vmstore_rest_retry_count',
               default=5,
               min=0,
               help='Number of extra attempts for a VMstore REST API '
                    'request, with exponential backoff '
                    '(vmstore_rest_backoff_factor). A request is sent '
                    'again when it did not reach VMstore (connection '
                    'refused, host name not resolved, or connect timeout), '
                    'whatever its method. GET and DELETE requests are also '
                    'sent again after a 5xx answer or a dropped '
                    'connection. Never sent again: 4xx answers (after a '
                    '401 the driver logs in again and sends the request '
                    'once more), read timeouts, and TLS errors. POST '
                    'requests that create snapshots or clones '
                    '(cinder/snapshot, cinder/clone, and vm for remote '
                    'clones) are never sent again once they may have '
                    'reached VMstore. Driver setup also tries this many '
                    'more times to reach VMstore. 0: one attempt.'),
    cfg.StrOpt('vmstore_refresh_openstack_region',
               default='',
               help='Openstack region for Vmstore hypervisor refresh call.'),
    cfg.StrOpt('vmstore_openstack_hostname',
               help='OpenStack controller hostname or IP address. '
                    'Used for VMstore hypervisor refresh operations. '
                    'If not set, attempts to resolve from Keystone config.'),
    cfg.IntOpt('vmstore_refresh_retry_count',
               default=1,
               min=0,
               help='Number of extra attempts for the hypervisor refresh '
                    'request (POST cinder/host/refresh), with the backoff '
                    'of vmstore_rest_backoff_factor. VMstore ignores a '
                    'refresh for a host already in its queue, so the '
                    'request is sent again when it did not reach VMstore '
                    '(connection refused, host name not resolved, or '
                    'connect timeout), after a dropped connection, and '
                    'after a 5xx answer (VMstore answers a full refresh '
                    'queue with HTTP 500 ERR-API-9926) or HTTP 429. Never '
                    'sent again: other 4xx answers (after a 401 the driver '
                    'logs in again and sends the request once more), read '
                    'timeouts, and TLS errors. 0: one attempt.'),
    cfg.IntOpt('vmstore_get_vd_timeout',
               default=8,
               help='Cap in seconds on the sleep between two virtual disk '
                    'lookups of a volume. The sleep starts at '
                    'vmstore_snapshot_poll_initial_delay and doubles after '
                    'each failed lookup. Not a timeout on the lookup '
                    'request.'),
]

VMSTORE_NFS_OPTS = [
    cfg.BoolOpt('vmstore_qcow2_volumes',
                default=False,
                deprecated_for_removal=True,
                deprecated_since='3.0.12',
                deprecated_reason='Ignored from 3.0.12 (rc2 and later): new '
                                  'volumes are always raw. VMstore takes '
                                  'snapshots and clones on the array, so '
                                  'qcow2 adds nothing, and the recorded '
                                  'format of a qcow2 volume can drift from '
                                  'its file. Existing qcow2 volumes keep '
                                  'their format.',
                help='Ignored from 3.0.12 (rc2 and later): every new empty '
                     'volume that is not encrypted is a raw file recorded '
                     'raw, and True only logs a warning once per backend. An '
                     'encrypted volume starts as the small qcow2 file with '
                     'LUKS inside that Cinder creates, and is handled as '
                     'raw. Before 3.0.12-rc2 it created new volumes as '
                     'qcow2 files. Remove the line and leave '
                     'the option unset: oslo.config logs a deprecation '
                     'notice whenever it is present, even when it is False. '
                     'Existing qcow2 volumes keep their format.'),
    cfg.StrOpt('vmstore_mount_point_base',
               default='$state_path/mnt',
               help='Base directory that contains NFS share mount points.'),
    cfg.IntOpt('vmstore_stats_cache_period',
               default=59,
               help='Period in seconds for caching volume statistics. '
                    'Stats will be refreshed only if the cache is older '
                    'than this value. Set to 0 to disable caching.'),
    cfg.BoolOpt('vmstore_online_extend_nova_check',
                default=True,
                help='When extending an attached qcow2 volume, ask Nova '
                     'whether every attached instance is shut off and, if '
                     'so, resize the file in the driver. Requires the [nova] '
                     'section credentials. If disabled, attached qcow2 '
                     'volumes are always left to Nova to resize, and a file '
                     'Nova did not resize is grown before its next attach.'),
    cfg.IntOpt('vmstore_nova_api_timeout',
               default=30,
               help='Timeout in seconds for the Nova API call used by '
                    'vmstore_online_extend_nova_check.'),
]

VMSTORE_DATASET_OPTS = [
    cfg.BoolOpt('vmstore_sparsed_volumes',
                default=True,
                help='Defines whether the volumes need to be '
                     'thin-provisioned.'),
    cfg.StrOpt('vmstore_dataset_description',
               default='',
               help='Human-readable description for the backend.')
]

VMSTORE_PERF_OPTS = [
    cfg.IntOpt('vmstore_snapshot_poll_timeout',
               default=30,
               help='Maximum time in seconds to poll for a snapshot by name, '
                    'when the driver has no VMstore UUID for it. Default '
                    '30s.'),
    cfg.FloatOpt('vmstore_snapshot_poll_initial_delay',
                 default=0.5,
                 help='First sleep in seconds between two snapshot polls, '
                      'doubled after each up to '
                      'vmstore_snapshot_max_delay. Also the first sleep '
                      'between two virtual disk lookups, doubled up to '
                      'vmstore_get_vd_timeout.'),
    cfg.IntOpt('vmstore_virtual_disk_retries',
               default=3,
               help='Number of virtual disk lookups before failing, the '
                    'first one included (3 means at most 3 lookups).'),
    cfg.IntOpt('vmstore_refresh_cooldown',
               default=600,
               min=0,
               help='After a failed virtual disk lookup, refresh the '
                    'hypervisor for that volume at most once per this many '
                    'seconds; lookups still retry. Limits the refreshes '
                    'sent for a volume that VMstore no longer associates '
                    'with its file. 0 refreshes before every retry, as '
                    'before 3.0.12.'),
    cfg.BoolOpt('vmstore_use_volume_locks',
                default=True,
                help='Use volume-level locks instead of backend-wide locks '
                     'to allow concurrent operations on different volumes. '
                     'Set to False for legacy backend-wide locking.'),
    cfg.FloatOpt('vmstore_snapshot_max_delay',
                 default=12.0,
                 help='Cap in seconds on the sleep between two snapshot '
                      'polls, which doubles after each poll.'),
    cfg.IntOpt('vmstore_task_timeout',
               default=86400,
               help='Maximum time to wait for a VMstore async task (such as '
                    'a remote replication clone) to complete, in seconds. '
                    'Defaults to 24 hours.'),
    cfg.IntOpt('vmstore_task_poll_interval',
               default=5,
               help='Interval in seconds between polls when waiting for a '
                    'VMstore async task to complete.'),
    cfg.BoolOpt('cross_backend_clone_use_repl_path',
                default=False,
                help='When creating a volume from a snapshot that resides on a '
                     'different VMstore backend, use a VMstore replication path '
                     'to remotely clone the data. When False (the default), the '
                     'clone is created on the source backend and the file is '
                     'moved to the destination backend instead. Creating a '
                     'volume from a snapshot on another backend is not '
                     'supported for production in 3.0.12: keep Cinder\'s '
                     'snapshot_same_host = true (the default), so that a '
                     'volume is created on its snapshot\'s backend, and do '
                     'not set this to True on TxOS 6.0.x.'),
]

VMSTORE_NFS_OPTS += (
    VMSTORE_CONNECTION_OPTS +
    VMSTORE_DATASET_OPTS +
    VMSTORE_PERF_OPTS
)

CONF = cfg.CONF
CONF.register_opts(VMSTORE_NFS_OPTS, group=config.SHARED_CONF_GROUP)
