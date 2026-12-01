# Read-only lab helper for the cross-VMstore suite: test/lab/cross-vmstore/run.sh.
#
# Runs on a cinder-volume host with the service's own Python and environment,
# for example on PCD:
#   (set -a; . /opt/pf9/pf9-cindervolume-base/cinder.env; set +a;
#    /opt/pf9/pf9-cindervolume-base/bin/python cross_lab.py \
#        --conf-dir /opt/pf9/etc/pf9-cindervolume-base/conf.d \
#        --prefix xvlab backend-info --backend <section>)
#
# It reads Cinder records and the service configuration, lists the root of a
# mounted VMstore share, and calls VMstore with GET requests only, through the
# installed driver's own REST client built from the backend's section the way
# cinder-volume builds it (the client logs in to VMstore as the driver does).
# It changes nothing. Credentials are read in place and never printed, logged
# or written. Addresses and the VMstore identity are printed only as short
# hashes, enough to tell whether two backends share them.
#
# Output lines start with a tag (INFO, ENABLED, REPL, VOL, VD, REFRESH, REC,
# FILE, ERROR); the last line is END when the command completed.
import argparse
import datetime
import hashlib
import importlib
import logging
import os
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


def short_hash(text):
    """First 12 hex digits of a SHA-256: compares values without showing them."""
    if not text:
        return '-'
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:12]


def word(value):
    """A value as one word, for 'key=value' output lines."""
    text = '-' if value in (None, '') else str(value)
    return '_'.join(text.split())


def backend(section):
    """Configuration, driver class and package of one backend section."""
    # Imported here: the volume manager needs objects.register_all() first.
    from cinder.volume import manager

    if section not in cfg.CONF.list_all_sections():
        raise RuntimeError('no [%s] section in the service configuration'
                           % section)
    conf = configuration.Configuration(manager.volume_backend_opts,
                                       config_group=section)
    conf.append_config_values(volume_driver.volume_opts)
    cls = importutils.import_class(conf.volume_driver)
    package = cls.__module__.rsplit('.', 1)[0]
    options = importlib.import_module(package + '.options')
    # nas_host and nas_share_path; the driver class import loaded the module.
    from cinder.volume.drivers import remotefs as cinder_remotefs
    conf.append_config_values(options.VMSTORE_NFS_OPTS)
    conf.append_config_values(cinder_remotefs.nas_opts)
    return conf, cls, package


def share_of(conf):
    return '%s:%s' % (conf.nas_host, conf.nas_share_path)


def mount_point(conf, share):
    """Where cinder-volume mounts a share of this backend.

    The driver gives os-brick's RemoteFsClient the real path of
    vmstore_mount_point_base; os-brick mounts each share in the MD5 of the
    share string under it.
    """
    base = os.path.realpath(conf.vmstore_mount_point_base)
    digest = hashlib.md5(share.encode('utf-8'),
                         usedforsecurity=False).hexdigest()
    return os.path.join(base, digest)


def vmstore_client(section):
    conf, _cls, package = backend(section)
    api = importlib.import_module(package + '.api')
    # Same constructor arguments in every 3.0.x release.
    return api.VmstoreProxy('nfs', section, conf), package


def section_of(host):
    """Backend section from host@section#pool."""
    return (host or '').partition('@')[2].partition('#')[0]


def cmd_backend_info(section):
    conf, cls, package = backend(section)
    mnt = mount_point(conf, share_of(conf))
    try:
        client, _package = vmstore_client(section)
        # The client's coordination lock is the MD5 of the VMstore appliance
        # UUID (GET appliance at login): equal on two backends of one VMstore.
        appliance = client.lock[:12] if client.lock else 'unknown'
    except Exception as error:
        appliance = 'error:%s' % type(error).__name__
    print('INFO section=%s version=%s appliance=%s rest=%s nas=%s share=%s '
          'repl_option=%s qcow2_option=%s mounted=%s'
          % (section, word(getattr(cls, 'VERSION', '?')), appliance,
             short_hash(conf.vmstore_rest_address), short_hash(conf.nas_host),
             short_hash(share_of(conf)),
             conf.safe_get('cross_backend_clone_use_repl_path'),
             conf.safe_get('vmstore_qcow2_volumes'),
             'yes' if os.path.ismount(mnt) else 'no'))
    for name in cfg.CONF.enabled_backends or []:
        try:
            other = backend(name)[0]
            print('ENABLED %s nas=%s' % (name, short_hash(other.nas_host)))
        except Exception:
            print('ENABLED %s nas=-' % name)


def cmd_repl_paths(section, source):
    """Replication paths from the source backend's VMstore to this one's."""
    src, package = vmstore_client(source)
    dst, _package = vmstore_client(section)
    utils = importlib.import_module(package + '.utils')
    paths = utils.get_replication_paths(src, dst) or []
    print('REPL from=%s to=%s paths=%d' % (source, section, len(paths)))


def cmd_volume(ctx, volume_ids):
    for vid in volume_ids:
        vol = objects.Volume.get_by_id(ctx, vid)
        section = section_of(vol.host)
        path, mounted = '-', 'no'
        if (vol.provider_location
                and section in cfg.CONF.list_all_sections()):
            mnt = mount_point(backend(section)[0], vol.provider_location)
            if os.path.ismount(mnt):
                mounted = 'yes'
                path = os.path.join(mnt, vol.name)
        print('VOL %s status=%s migration=%s host=%s section=%s name_id=%s '
              'record=%s deleted=%s mounted=%s path=%s'
              % (vid, word(vol.status), word(vol.migration_status),
                 word(vol.host), word(section), vol.name_id,
                 word((vol.admin_metadata or {}).get('format')),
                 vol.deleted, mounted, word(path)))


def cmd_vd(section, volume_ids):
    """GET virtualDisk?uuid=<id> on the backend's VMstore, per volume ID."""
    client, _package = vmstore_client(section)
    for vid in volume_ids:
        items = client.virtual_disk.get(vid) or []
        if isinstance(items, dict):
            items = items.get('items', [items])
        first = items[0] if items and isinstance(items[0], dict) else {}
        print('VD %s found=%d path=%s name=%s instance=%s'
              % (vid, len(items), word(first.get('path')),
                 word(first.get('name')),
                 'same' if first.get('instanceUuid') == vid
                 else word(first.get('instanceUuid'))))


def cmd_refresh(section):
    """One hypervisor refresh of the OpenStack managers on the backend's VMstore.

    What Refresh does in the VMstore UI. Only the managers of the driver's
    vmstore_refresh_openstack_region when it is set and matches one.
    """
    conf = backend(section)[0]
    client, _package = vmstore_client(section)
    items = client.get('datastore/default/hypervisorManagerConfig') or []
    if isinstance(items, dict):
        items = items.get('items', [items])
    managers = [m for m in items if isinstance(m, dict)
                and str(m.get('hypervisorType') or '').upper() == 'OPENSTACK']
    region = str(conf.safe_get('vmstore_refresh_openstack_region')
                 or '').strip().lower()
    if region:
        same = [m for m in managers
                if str(m.get('region') or '').strip().lower() == region]
        managers = same or managers
    if not managers:
        print('REFRESH manager=- error=no_OpenStack_hypervisor_manager')
        return
    # The refresh answers when it is complete: allow it more than a REST call.
    client.timeout = (client.timeout[0], max(client.timeout[1], 900))
    for manager in managers:
        ident = str(manager.get('hypervisorManagerId') or '')
        start = time.time()
        try:
            client.get('datastore/default/hypervisorManagerConfig/%s'
                       '?refresh=true' % parse.quote(ident))
            print('REFRESH manager=%s region=%s s=%d ok' % (
                word(ident), word(manager.get('region')), time.time() - start))
        except Exception as error:
            print('REFRESH manager=%s region=%s s=%d error=%s' % (
                word(ident), word(manager.get('region')), time.time() - start,
                word(str(error)[:200])))


def cmd_records(ctx, prefix, since):
    """Every volume record named <prefix>-*, deleted ones included.

    Temporary migration volumes carry the source volume's name, so they are
    listed too (migration=target:<source id>).
    """
    when = datetime.datetime.fromtimestamp(
        since, datetime.timezone.utc).replace(tzinfo=None)
    try:
        vols = objects.VolumeList.get_all(
            ctx, filters={'created_at': {'gte': when}})
    except Exception:  # no time filter in this Cinder: list everything
        vols = objects.VolumeList.get_all(ctx)
    for vol in vols:
        if not (vol.display_name or '').startswith(prefix + '-'):
            continue
        print('REC %s name=%s status=%s migration=%s host=%s name_id=%s '
              'deleted=%s'
              % (vol.id, word(vol.display_name), word(vol.status),
                 word(vol.migration_status), word(vol.host), vol.name_id,
                 vol.deleted))


def cmd_files(section, ids):
    """Entries at the root of the backend's share whose name holds an ID."""
    conf = backend(section)[0]
    mnt = mount_point(conf, share_of(conf))
    if not os.path.ismount(mnt):
        raise RuntimeError('the share of [%s] is not mounted on this host'
                           % section)
    ids = [i for i in ids if len(i) >= 32]
    count = 0
    for entry in sorted(os.listdir(mnt)):
        if any(i in entry for i in ids):
            kind = 'dir' if os.path.isdir(os.path.join(mnt, entry)) else 'file'
            print('FILE %s %s' % (kind, entry))
            count += 1
    print('FILES section=%s matched=%d' % (section, count))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--conf-dir', required=True)
    parser.add_argument('--conf-file', action='append', default=[])
    parser.add_argument('--prefix', default='',
                        help='test object prefix (records lists only those)')
    parser.add_argument('--backend', help='backend section')
    parser.add_argument('--source', help='repl-paths: source backend section')
    parser.add_argument('--since', type=int, default=0,
                        help='records: epoch seconds, created at or after')
    parser.add_argument('command', choices=[
        'backend-info', 'repl-paths', 'volume', 'vd', 'refresh', 'records',
        'files'])
    parser.add_argument('ids', nargs='*')
    args = parser.parse_args()
    if args.command in ('backend-info', 'repl-paths', 'vd', 'refresh',
                        'files') \
            and not args.backend:
        parser.error('%s needs --backend' % args.command)
    if args.command == 'repl-paths' and not args.source:
        parser.error('repl-paths needs --source')
    if args.command in ('volume', 'vd', 'files') and not args.ids:
        parser.error('%s needs IDs' % args.command)
    if args.command == 'records' and not args.prefix:
        parser.error('records needs --prefix')

    # The driver and Cinder log through std logging; with nothing configured,
    # warnings would reach stderr. Silence them all: this helper's output is
    # only its own tagged lines.
    logging.disable(logging.CRITICAL)

    objects.register_all()
    cfg.CONF([], project='cinder',
             default_config_files=args.conf_file or None,
             default_config_dirs=[args.conf_dir])
    # read_deleted: records and volume also show what Cinder deleted.
    ctx = context.get_admin_context(read_deleted='yes')

    if args.command == 'backend-info':
        cmd_backend_info(args.backend)
    elif args.command == 'repl-paths':
        cmd_repl_paths(args.backend, args.source)
    elif args.command == 'volume':
        cmd_volume(ctx, args.ids)
    elif args.command == 'vd':
        cmd_vd(args.backend, args.ids)
    elif args.command == 'refresh':
        cmd_refresh(args.backend)
    elif args.command == 'records':
        cmd_records(ctx, args.prefix, args.since)
    else:
        cmd_files(args.backend, args.ids)
    print('END')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:  # report one line; never a traceback
        text = ' '.join(str(error).split())
        print('ERROR %s: %s' % (type(error).__name__, text[:400]))
        sys.exit(1)
