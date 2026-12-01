# Lab helper for the basic operations lab test: test/lab/basic-ops/run.sh.
#
# Runs on a cinder-volume host with the service's own Python and environment,
# for example on PCD:
#   (set -a; . /opt/pf9/pf9-cindervolume-base/cinder.env; set +a;
#    /opt/pf9/pf9-cindervolume-base/bin/python basic_lab.py \
#        --conf-dir /opt/pf9/etc/pf9-cindervolume-base/conf.d appliance-info)
#
# VMstore calls use the installed driver's own REST client, built from the
# backend's section of the service configuration the way cinder-volume builds
# it (as test/lab/snapshots/snapshot_lab.py does). Credentials are read in
# place and never printed, logged or written.
#
# Read-only, except two commands: `pattern write` (qemu-io into the file of a
# detached test volume named <prefix>-*) and `refresh` (a hypervisor refresh on
# VMstore, as the Refresh of a hypervisor manager in the VMstore UI). The VMstore
# checks (`vd`, `wait`) send GET requests only and never ask for a refresh, so
# they measure what VMstore discovered by itself or after the driver's refresh.
#
# Commands (the last output line is END when the command completed):
#   appliance-info        APPLIANCE line per VMstore backend of the service (or
#                         --backend): model, OS version, OpenStack managers
#   driver-version        VERSION line (needs --backend)
#   file <volume-id>...   FILE line per volume: its file on the share
#   pattern write|check <volume-id> <byte>@<offset>+<length>...
#                         PATTERN line per region, for example 5a@0+16M
#   vd <volume-id>...     VD line per volume: VMstore's virtual disk for it
#   wait <kind> --timeout S --since EPOCH [--instance ID] [--name NAME] <id>...
#                         WAIT line per id when it reached the state, or at the
#                         timeout. Kinds: seen (a virtual disk with the volume's
#                         UUID), under (that disk belongs to VM --instance),
#                         gone (no such disk), vm-seen and vm-gone (a VM named
#                         like --name whose instance UUIDs hold the id).
#   refresh               REFRESH line per OpenStack hypervisor manager
#   share                 SHARE line (volume files and their GiB, as the driver
#                         reports them) and a TMP line per temporary clone
#                         directory at the share root
#   password-log <log> [--since EPOCH]
#                         PWLOG line: how many log lines hold the backend's
#                         VMstore password (the value is never printed) and
#                         how many DEBUG lines the log has since EPOCH
import argparse
import hashlib
import importlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from urllib import parse

from oslo_config import cfg
from oslo_utils import importutils

from cinder.common import config  # noqa: F401  registers options
from cinder import context
from cinder import objects
from cinder.volume import configuration
from cinder.volume import driver as volume_driver

POLL = 3  # seconds between two VMstore checks of `wait`
APPLIANCE_TIMEOUT = 60  # seconds per backend for appliance-info
SPEC_RE = re.compile(r'^([0-9a-fA-F]{2})@([0-9]+[KMG]?)\+([0-9]+[KMG]?)$')
UNITS = {'': 1, 'K': 1 << 10, 'M': 1 << 20, 'G': 1 << 30}
QCOW2_MAGIC = b'QFI\xfb'
STAMP_RE = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$')


def backend_conf(backend):
    """The backend's configuration, as the volume manager and driver see it."""
    # Imported here: the volume manager needs objects.register_all() first.
    from cinder.volume import manager

    if backend not in cfg.CONF.list_all_sections():
        raise RuntimeError('no [%s] section in the service configuration'
                           % backend)
    conf = configuration.Configuration(manager.volume_backend_opts,
                                       config_group=backend)
    conf.append_config_values(volume_driver.volume_opts)
    return conf


def driver_modules(conf):
    """Driver class from volume_driver, plus api and options next to it."""
    cls = importutils.import_class(conf.volume_driver)
    package = cls.__module__.rsplit('.', 1)[0]
    api = importlib.import_module(package + '.api')
    options = importlib.import_module(package + '.options')
    return cls, api, options


def driver_conf(backend):
    """Backend configuration with the driver's and the NAS options."""
    from cinder.volume.drivers import remotefs

    conf = backend_conf(backend)
    cls, api, options = driver_modules(conf)
    conf.append_config_values(options.VMSTORE_NFS_OPTS)
    conf.append_config_values(remotefs.nas_opts)
    return conf, cls, api


def vmstore_client(backend):
    conf, _cls, api = driver_conf(backend)
    # Same constructor arguments in every 3.0.x release.
    return api.VmstoreProxy('nfs', backend, conf), conf


def text(value):
    """One token for an output line: no spaces, never empty."""
    value = '' if value is None else str(value)
    return re.sub(r'\s+', '_', value.strip()) or '-'


def nested(item, key):
    """item[key]['uuid'] for VMstore's {'uuid': {'uuid': ...}} shapes."""
    value = item.get(key) if isinstance(item, dict) else None
    if isinstance(value, dict):
        value = value.get('uuid')
    return str(value or '')


def to_bytes(size):
    """'16M' -> 16777216, as qemu-io reads sizes."""
    unit = size[-1] if size[-1] in UNITS else ''
    return int(size[:-1] if unit else size) * UNITS[unit]


def as_list(content):
    if isinstance(content, list):
        return [item for item in content if isinstance(item, dict)]
    if isinstance(content, dict):
        return [item for item in content.get('items') or []
                if isinstance(item, dict)]
    return []


# ---------------------------------------------------------------- share
def mount_point(conf, share):
    """Where this host mounts share, as the driver computes it."""
    base = os.path.realpath(conf.vmstore_mount_point_base)
    digest = hashlib.md5(share.encode('utf-8'),
                         usedforsecurity=False).hexdigest()
    path = os.path.join(base, digest)
    if os.path.ismount(path):
        return path
    with open('/proc/mounts') as mounts:
        for line in mounts:
            fields = line.split()
            if len(fields) > 1 and fields[0] == share:
                return fields[1].replace('\\040', ' ')
    raise RuntimeError('share %s is not mounted on this host' % share)


def backend_share(conf):
    return '%s:%s' % (conf.nas_host, conf.nas_share_path)


def volume_file(conf, volume):
    """Path of the volume's active file (follows a .info file if any)."""
    share = volume.provider_location or backend_share(conf)
    path = os.path.join(mount_point(conf, share), 'volume-%s' % volume.name_id)
    info = path + '.info'
    if os.path.exists(info):
        with open(info) as handle:
            active = json.load(handle).get('active')
        if active:
            path = os.path.join(os.path.dirname(path), active)
    return path


def file_format(path):
    with open(path, 'rb') as handle:
        return 'qcow2' if handle.read(4) == QCOW2_MAGIC else 'raw'


def virtual_size(path, fmt):
    if fmt == 'raw':
        return os.stat(path).st_size
    out = subprocess.run(['qemu-img', 'info', '-U', '-f', fmt,
                          '--output=json', path],
                         capture_output=True, text=True, check=True).stdout
    return int(json.loads(out).get('virtual-size', 0))


def cmd_file(conf, ctx, ids):
    for vol_id in ids:
        volume = objects.Volume.get_by_id(ctx, vol_id)
        path = volume_file(conf, volume)
        if not os.path.exists(path):
            print('FILE %s exists=no name_id=%s format=- size=0 bytes=0 '
                  'path=%s' % (vol_id, volume.name_id, path))
            continue
        fmt = file_format(path)
        print('FILE %s exists=yes name_id=%s format=%s size=%d bytes=%d '
              'path=%s' % (vol_id, volume.name_id, fmt,
                           virtual_size(path, fmt), os.stat(path).st_size,
                           path))


def cmd_pattern(conf, ctx, prefix, action, vol_id, specs):
    volume = objects.Volume.get_by_id(ctx, vol_id)
    if action == 'write':
        name = volume.display_name or ''
        if not prefix or not name.startswith(prefix + '-'):
            print('REFUSED volume %s is named %r, not %s-*: not a test object'
                  % (vol_id, name, prefix))
            return 2
        if (volume.deleted or volume.status != 'available'
                or volume.attach_status != 'detached'):
            print('REFUSED volume %s is %s/%s: write only into a detached '
                  'available test volume'
                  % (vol_id, volume.status, volume.attach_status))
            return 2
    path = volume_file(conf, volume)
    fmt = file_format(path)
    for spec in specs:
        match = SPEC_RE.match(spec)
        if not match:
            print('PATTERN %s %s error=bad_spec' % (vol_id, spec))
            continue
        byte, offset, length = match.groups()
        size = to_bytes(length)
        if action == 'write':
            argv = ['qemu-io', '-f', fmt, '-c',
                    'write -P 0x%s %s %s' % (byte, offset, length), path]
            want = 'wrote %d/%d bytes' % (size, size)
        else:
            argv = ['qemu-io', '-r', '-U', '-f', fmt, '-c',
                    'read -P 0x%s %s %s' % (byte, offset, length), path]
            want = 'read %d/%d bytes' % (size, size)
        result = subprocess.run(argv, capture_output=True, text=True)
        out = result.stdout + result.stderr
        if 'Pattern verification failed' in out:
            state = 'bad'
        elif want in out:
            state = 'ok'
        else:
            state = 'error=%s' % text(out.splitlines()[0] if out else
                                      'qemu-io exit %d' % result.returncode)
        print('PATTERN %s %s %s' % (vol_id, spec, state))
    return 0


def cmd_share(conf):
    mount = mount_point(conf, backend_share(conf))
    count = 0
    total = 0
    temporary = []
    # Counted the way the driver's _scan_share counts for its pool stats.
    with os.scandir(mount) as entries:
        for entry in entries:
            name = entry.name
            if '-vol-' in name or name.startswith('clone-'):
                temporary.append(name)
            if not name.startswith('volume-') or name.endswith('.info'):
                continue
            count += 1
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    print('SHARE volumes=%d provisioned_gb=%.2f mount=%s'
          % (count, total / float(1 << 30), mount))
    for name in sorted(temporary):
        print('TMP %s' % name)


# ---------------------------------------------------------------- VMstore
def vdisks(client, vol_id):
    """VMstore virtual disks whose UUID is the volume ID (GET only)."""
    # The uuid filter is a case-insensitive substring match: keep exact ones.
    items = as_list(client.get('virtualDisk?uuid=%s' % parse.quote(vol_id)))
    return [d for d in items if nested(d, 'uuid').lower() == vol_id.lower()]


def vms_named(client, name):
    """VMstore VMs whose name contains name (GET only)."""
    if name:
        return as_list(client.get('vm?name=%s' % parse.quote(name)))
    return as_list(client.get('vm?limit=2000'))


def vms_of(vms, instance):
    """Not deleted VMs whose instance UUIDs hold instance."""
    out = []
    for vm in vms:
        vmware = vm.get('vmware') or {}
        ids = [str(i).lower() for i in vmware.get('instanceUuids') or []]
        if instance.lower() in ids and not vm.get('isDeleted'):
            out.append(vm)
    return out


def vd_detail(disks):
    if not disks:
        return 'vm=- instance=-'
    disk = disks[0]
    return 'vm=%s vm_uuid=%s instance=%s path=%s' % (
        text(disk.get('vmName')), text(nested(disk, 'vmUuid')),
        text(disk.get('instanceUuid')), text(disk.get('path')))


def vm_detail(vms):
    if not vms:
        return 'vm=-'
    vm = vms[0]
    vmware = vm.get('vmware') or {}
    return 'vm=%s vm_uuid=%s live=%s manager=%s' % (
        text(vmware.get('name')), text(nested(vm, 'uuid')),
        text(vm.get('isLive')), text(vmware.get('hypervisorPath')))


def check(client, kind, ident, instance, name):
    """One GET-only look at VMstore -> (reached, detail)."""
    if kind in ('seen', 'under', 'gone'):
        disks = vdisks(client, ident)
        if kind == 'seen':
            reached = bool(disks)
        elif kind == 'under':
            reached = any(str(d.get('instanceUuid') or '').lower()
                          == instance.lower() for d in disks)
        else:
            reached = not disks
        return reached, vd_detail(disks)
    vms = vms_of(vms_named(client, name), ident)
    return (bool(vms) if kind == 'vm-seen' else not vms), vm_detail(vms)


def cmd_wait(client, args):
    pending = list(args.ids)
    state = {}
    first = True
    deadline = time.time() + args.timeout
    while True:
        for ident in list(pending):
            try:
                reached, detail = check(client, args.kind, ident,
                                        args.instance or '', args.name or '')
            except Exception as error:  # keep polling; report at the end
                state[ident] = 'error=%s' % text(str(error)[:160])
                continue
            state[ident] = detail
            if reached:
                print('WAIT %s %s ok s=%d first=%s %s' % (
                    args.kind, ident, max(0, time.time() - args.since),
                    'yes' if first else 'no', detail))
                sys.stdout.flush()
                pending.remove(ident)
        first = False
        if not pending or time.time() >= deadline:
            break
        time.sleep(POLL)
    if pending and args.kind == 'vm-seen' and args.name:
        # Last chance: the VM may be listed under another name.
        try:
            every = vms_named(client, '')
        except Exception:
            every = []
        for ident in list(pending):
            vms = vms_of(every, ident)
            if vms:
                print('WAIT %s %s ok s=%d first=no other_name=yes %s' % (
                    args.kind, ident, max(0, time.time() - args.since),
                    vm_detail(vms)))
                pending.remove(ident)
    for ident in pending:
        print('WAIT %s %s timeout s=%d %s' % (
            args.kind, ident, max(0, time.time() - args.since),
            state.get(ident, '-')))


def openstack_managers(client, conf):
    items = as_list(client.get('datastore/default/hypervisorManagerConfig'))
    managers = [m for m in items
                if str(m.get('hypervisorType') or '').upper() == 'OPENSTACK']
    region = (conf.vmstore_refresh_openstack_region or '').strip().lower()
    if region:
        same = [m for m in managers
                if str(m.get('region') or '').strip().lower() == region]
        managers = same or managers
    return managers


def cmd_refresh(client, conf):
    managers = openstack_managers(client, conf)
    if not managers:
        print('REFRESH manager=- error=no_OpenStack_hypervisor_manager')
        return 1
    # The refresh answers when it is complete: allow it more than a REST call.
    client.timeout = (client.timeout[0], max(client.timeout[1], 900))
    bad = 0
    for manager in managers:
        ident = str(manager.get('hypervisorManagerId') or '')
        start = time.time()
        try:
            client.get('datastore/default/hypervisorManagerConfig/%s'
                       '?refresh=true' % parse.quote(ident))
            print('REFRESH manager=%s region=%s s=%d ok' % (
                text(ident), text(manager.get('region')),
                time.time() - start))
        except Exception as error:
            bad = 1
            print('REFRESH manager=%s region=%s s=%d error=%s' % (
                text(ident), text(manager.get('region')),
                time.time() - start, text(str(error)[:200])))
    return bad


class BackendTimeout(BaseException):
    """Not an Exception: the driver's retry loops must not swallow it."""


def on_alarm(_signum, _frame):
    raise BackendTimeout()


def api_version(client):
    """REST API version the driver's client talks.

    3.0.12 negotiates one (a string); older drivers use the fixed /api/v310
    path, and api_version is not a string there.
    """
    value = getattr(client, 'api_version', None)
    if isinstance(value, str) and value:
        return value
    try:
        match = re.search(r'/api/(v[0-9.]+)', client.url(''))
    except Exception:
        match = None
    return match.group(1) if match else 'unknown'


def cmd_appliance_info(backend):
    errors = 0
    if backend:
        backends = [backend]
    else:
        backends = []
        for name in cfg.CONF.enabled_backends or []:
            try:
                if 'vmstore' in (backend_conf(name).volume_driver or '').lower():
                    backends.append(name)
            except RuntimeError:
                continue
        if not backends:
            print('APPLIANCE backend=- error=no_VMstore_backend_enabled')
            return 1
    # One VMstore that does not answer must not hang the others: a time limit
    # per backend.
    previous = signal.signal(signal.SIGALRM, on_alarm)
    for name in backends:
        signal.alarm(APPLIANCE_TIMEOUT)
        try:
            client, conf = vmstore_client(name)
            info = client.get('appliance/default/info')
            info = info if isinstance(info, dict) else {}
            managers = len(openstack_managers(client, conf))
            print('APPLIANCE backend=%s model=%s os=%s api=%s '
                  'openstack_managers=%d' % (
                      name, text(info.get('modelName')),
                      text(info.get('osVersion')), text(api_version(client)),
                      managers))
        except BackendTimeout:
            errors += 1
            print('APPLIANCE backend=%s error=timeout: no answer within %d s'
                  % (name, APPLIANCE_TIMEOUT))
        except Exception as error:
            errors += 1
            print('APPLIANCE backend=%s error=%s: %s' % (
                name, type(error).__name__, text(str(error)[:200])))
        finally:
            signal.alarm(0)
        sys.stdout.flush()
    signal.signal(signal.SIGALRM, previous)
    return 1 if errors else 0


# ---------------------------------------------------------------- log
def cmd_password_log(backend, log, since):
    conf, _cls, _api = driver_conf(backend)
    try:
        debug_conf = cfg.CONF.debug
    except cfg.NoSuchOptError:
        debug_conf = '?'
    secret = (conf.vmstore_password or '').encode('utf-8')
    start = (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(since))
             if since else '')
    lines = hits = recent_hits = debug_lines = 0
    recent = not start
    with open(log, 'rb') as handle:
        for line in handle:
            lines += 1
            stamp = line[:19].decode('ascii', 'replace')
            # Continuation lines (tracebacks) have no time: they belong to
            # the line before.
            if STAMP_RE.match(stamp):
                recent = stamp >= start
            if secret and secret in line:
                hits += 1
                recent_hits += recent
            if recent and b' DEBUG ' in line:
                debug_lines += 1
    del secret
    if not conf.vmstore_password:
        print('PWLOG count=- run=- lines=%d debug_run=%d debug_conf=%s '
              'note=no_vmstore_password_in_the_section'
              % (lines, debug_lines, debug_conf))
        return 0
    print('PWLOG count=%d run=%d lines=%d debug_run=%d debug_conf=%s'
          % (hits, recent_hits, lines, debug_lines, debug_conf))
    return 0


# ---------------------------------------------------------------- main
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--conf-dir', required=True)
    parser.add_argument('--conf-file', action='append', default=[])
    parser.add_argument('--backend', help='backend section of the service '
                                          'configuration')
    parser.add_argument('--prefix', default='',
                        help='test object prefix; pattern write refuses '
                             'other volumes')
    parser.add_argument('--timeout', type=int, default=120)
    parser.add_argument('--since', type=float, default=0.0)
    parser.add_argument('--instance')
    parser.add_argument('--name')
    parser.add_argument('command', choices=[
        'appliance-info', 'driver-version', 'file', 'pattern', 'vd', 'wait',
        'refresh', 'share', 'password-log'])
    parser.add_argument('args', nargs='*')
    args = parser.parse_args()
    if args.command not in ('appliance-info',) and not args.backend:
        parser.error('%s needs --backend' % args.command)

    # The driver and Cinder log through std logging; with nothing configured,
    # warnings would reach stderr. Silence them all: this helper's output is
    # only its own tagged lines.
    logging.disable(logging.CRITICAL)

    objects.register_all()
    cfg.CONF([], project='cinder',
             default_config_files=args.conf_file or None,
             default_config_dirs=[args.conf_dir])
    # read_deleted: file checks run after Cinder deleted the volume.
    ctx = context.get_admin_context(read_deleted='yes')
    rc = 0

    if args.command == 'appliance-info':
        rc = cmd_appliance_info(args.backend)
    elif args.command == 'driver-version':
        cls, _api, _options = driver_modules(backend_conf(args.backend))
        module = sys.modules[cls.__module__]
        print('VERSION %s class=%s.%s file=%s'
              % (getattr(cls, 'VERSION', '?'), cls.__module__, cls.__name__,
                 getattr(module, '__file__', '?')))
    elif args.command == 'file':
        conf, _cls, _api = driver_conf(args.backend)
        cmd_file(conf, ctx, args.args)
    elif args.command == 'pattern':
        if len(args.args) < 3 or args.args[0] not in ('write', 'check'):
            parser.error('pattern write|check <volume-id> <spec>...')
        conf, _cls, _api = driver_conf(args.backend)
        rc = cmd_pattern(conf, ctx, args.prefix, args.args[0], args.args[1],
                         args.args[2:])
        if rc:
            return rc
    elif args.command == 'share':
        conf, _cls, _api = driver_conf(args.backend)
        cmd_share(conf)
    elif args.command == 'password-log':
        if len(args.args) != 1:
            parser.error('password-log <log file>')
        rc = cmd_password_log(args.backend, args.args[0], args.since)
    else:
        client, conf = vmstore_client(args.backend)
        if args.command == 'vd':
            for vol_id in args.args:
                disks = vdisks(client, vol_id)
                print('VD %s n=%d %s' % (vol_id, len(disks),
                                         vd_detail(disks)))
        elif args.command == 'refresh':
            rc = cmd_refresh(client, conf)
        else:
            if not args.args or args.args[0] not in (
                    'seen', 'under', 'gone', 'vm-seen', 'vm-gone'):
                parser.error('wait seen|under|gone|vm-seen|vm-gone <id>...')
            args.kind, args.ids = args.args[0], args.args[1:]
            if args.kind == 'under' and not args.instance:
                parser.error('wait under needs --instance')
            if args.kind.startswith('vm-') and not args.name:
                parser.error('wait %s needs --name' % args.kind)
            cmd_wait(client, args)
    print('END')
    return rc


if __name__ == '__main__':
    try:
        status = main()
    except Exception as error:  # report one line; never a traceback
        message = ' '.join(str(error).split())
        print('ERROR %s: %s' % (type(error).__name__, message[:400]))
        status = 1
    sys.stdout.flush()
    # A driver thread still waiting on a VMstore that does not answer must
    # not keep the process alive once the answer is out.
    os._exit(status or 0)
