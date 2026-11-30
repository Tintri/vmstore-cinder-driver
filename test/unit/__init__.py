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

"""Unit tests for VMstore Cinder driver."""

from oslo_config import cfg

CONF = cfg.CONF


def set_vmstore_overrides():
    """Set vmstore config options for tests.

    Sets fake values for vmstore_password and vmstore_rest_address
    which are validated by the driver during do_setup().
    """
    CONF.set_override('vmstore_password', 'fake_password',
                      group='backend_defaults')
    CONF.set_override('vmstore_rest_address', 'fake_address',
                      group='backend_defaults')


# VMstore's answer when its filesystem refuses a snapshot delete with error
# 27035 (CANNOT_DELETE_SHARED_SNAPSHOT_WITH_LIVE_FILE): HTTP 500 with the
# generic DELETE_SNAPSHOT_FAILED code and the reason in causeDetails. The
# number 27035 is not in the answer (VME-48).
SHARED_WITH_LIVE_FILE_ERROR = {
    'typeId': 'com.tintri.api.rest.v310.dto.domain.beans.TintriError',
    'code': 'ERR-API-3107',
    'message': 'Delete snapshot failed.',
    'causeDetails': ('Failed to delete snapshot (ID=array-uuid-1) of VM '
                     'volume-1. Reason: Cannot delete the shared snapshot '
                     'because its live VM is still present'),
}

# VMstore's answer when its filesystem service is not running: the same
# code, with the reason alone in causeDetails (VME-48).
FILESYSTEM_NOT_RUNNING_ERROR = {
    'typeId': 'com.tintri.api.rest.v310.dto.domain.beans.TintriError',
    'code': 'ERR-API-3107',
    'message': 'Delete snapshot failed.',
    'causeDetails': 'Filesystem is not running.  Please retry',
}
