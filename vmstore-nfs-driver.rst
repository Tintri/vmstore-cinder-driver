=====================================
VMstore Openstack Cinder Driver (NFS)
=====================================

Compatibility Matrix
====================

================== =====================
Vmstore version    Cinder driver version
================== =====================
>=6.0.1.1          >=3.0.10
================== =====================

Prerequisites
=============

Install NFS client::

    apt install nfs-common

Installation
============
Configure ``/etc/cinder/cinder.conf`` to use the Vmstore cinder driver.

Example configuration::

    [DEFAULT]
    default_volume_type = vmstore
    enabled_backends = vmstore

    [vmstore]
    volume_driver = cinder.volume.drivers.vmstore.nfs.VmstoreNfsDriver
    nas_host = <VMstoreDataIP>
    nas_share_path = <VMstoreSharePath>  # example: /tintri/cinder
    nfs_mount_options = vers=3
    vmstore_user = <VMstore_UserName>
    vmstore_password = <VMstore_Password>
    vmstore_rest_address = <VMstoreAdminIP, or FQDN>
    volume_backend_name = vmstore
    # vmstore_qcow2_volumes is deprecated and ignored: leave it unset (new volumes are raw).

.. note::

   **Cinder** ``snapshot_same_host``: keep it ``true`` (the Cinder default,
   ``[DEFAULT]`` section of ``cinder.conf``). With ``true``, Cinder creates a
   volume from a snapshot on the snapshot's own backend, so the driver clones
   it on the VMstore array. ``false`` lets the scheduler place the new volume
   on another backend, and the driver then uses the cross-backend path (clone
   on the source array and move the file), which is not supported for
   production in 3.0.12.

Configuration Parameters
========================

.. list-table::
   :header-rows: 1
   :widths: 25 10 15 10 40

   * - Configuration Option
     - Type
     - Default Value
     - Required
     - Description
   * - ``vmstore_rest_address``
     - String
     - \-
     - yes
     - IP address or hostname for management communication with Vmstore REST API interface.
   * - ``vmstore_rest_protocol``
     - String
     - ``https``
     - no
     - Vmstore RESTful API interface protocol.
   * - ``vmstore_rest_port``
     - Integer
     - ``443``
     - no
     - Vmstore RESTful API interface port.
   * - ``nas_host``
     - String
     - \-
     - yes
     - Vmstore data IP for volume mount, IO operations.
   * - ``vmstore_user``
     - String
     - ``admin``
     - yes
     - Username to connect to Vmstore REST API interface.
   * - ``vmstore_password``
     - String
     - \-
     - yes
     - User password to connect to Vmstore RESTful API interface.
   * - ``vmstore_rest_connect_timeout``
     - Float
     - ``30``
     - no
     - Specifies the time limit (in seconds) to establish connection to Vmstore REST API interface.
   * - ``vmstore_rest_read_timeout``
     - Float
     - ``300``
     - no
     - Specifies the time limit (in seconds) for Vmstore REST API interface to send a response.
   * - ``vmstore_rest_backoff_factor``
     - Float
     - ``1``
     - no
     - Specifies the backoff factor to apply between connection attempts to Vmstore REST API interface.
   * - ``vmstore_rest_retry_count``
     - Int
     - ``5``
     - no
     - Number of extra attempts for a VMstore REST API request, with exponential backoff (``vmstore_rest_backoff_factor``). A request is sent again when it did not reach VMstore (connection refused, host name not resolved, or connect timeout), whatever its method. GET and DELETE requests are also sent again after a 5xx answer or a dropped connection. Never sent again: 4xx answers (after a 401 the driver logs in again and sends the request once more), read timeouts, and TLS errors. POST requests that create snapshots or clones (``cinder/snapshot``, ``cinder/clone``, and ``vm`` for remote clones) are never sent again once they may have reached VMstore. Driver setup also tries this many more times to reach VMstore. 0: one attempt.
   * - ``vmstore_refresh_retry_count``
     - Int
     - ``1``
     - no
     - Number of extra attempts for the hypervisor refresh request (``POST cinder/host/refresh``), with the backoff of ``vmstore_rest_backoff_factor``. VMstore ignores a refresh for a host already in its queue, so the request is sent again when it did not reach VMstore (connection refused, host name not resolved, or connect timeout), after a dropped connection, and after a 5xx answer (VMstore answers a full refresh queue with HTTP 500 ERR-API-9926) or HTTP 429. Never sent again: other 4xx answers (after a 401 the driver logs in again and sends the request once more), read timeouts, and TLS errors. 0: one attempt.
   * - ``vmstore_qcow2_volumes``
     - Boolean
     - ``False``
     - no
     - Deprecated since 3.0.12 and ignored from 3.0.12 (rc2 and later): remove the line, leave it unset. New volumes are always raw; ``True`` only logs a warning. Before 3.0.12 it created new volumes as qcow2 files. See `Volume Format`_.
   * - ``vmstore_mount_point_base``
     - String
     - ``$state_path/mnt``
     - no
     - Base directory containing NFS share mount points.
   * - ``vmstore_sparsed_volumes``
     - Boolean
     - ``True``
     - no
     - Defines whether the volumes need to be thin-provisioned.
   * - ``vmstore_dataset_description``
     - String
     - \-
     - no
     - Human-readable description for the backend.
   * - ``vmstore_refresh_openstack_region``
     - String
     - (empty)
     - no
     - OpenStack region for Vmstore hypervisor refresh call.
   * - ``vmstore_openstack_hostname``
     - String
     - \-
     - no
     - OpenStack controller hostname or IP. Used for VMstore hypervisor refresh. If not set, attempts to resolve from Keystone config.

Volume Format
=============

From 3.0.12 (rc2 and later) every new empty volume that is not encrypted is
a raw file recorded ``raw``, whatever ``vmstore_qcow2_volumes`` says, and so
is every volume created from an image. Encrypted volumes start differently
and are handled as raw; see the bullet below. The option is deprecated and
ignored: a backend with
it set to ``True`` logs one warning that it is ignored, and the backend
always reports the pool capability ``vmstore_qcow2_volumes: False``. VMstore
takes snapshots and clones on the array and raw volumes are sparse files, so
qcow2 adds nothing, while with qcow2 the format Cinder records can drift from
the file and break VMs on their next migrate, resize or hard reboot.

- **Remove the option.** Delete the ``vmstore_qcow2_volumes`` line from the
  backend's section on every cinder-volume host that serves the backend, then
  restart cinder-volume on each of them. Leave it unset rather than
  ``False``: oslo.config logs its own deprecation notice whenever the option
  is present, even when it is ``False``; the driver's warning appears only
  when it is ``True``. On Platform9 PCD, change it in the cluster blueprint:
  a hand edit of ``cinder.conf`` is rewritten.
- **Clones and volumes from snapshots** are array copies of their source
  file, so they are not always raw. A copy of an existing qcow2 volume is
  still a qcow2 file, and it gets no format record: a new volume inherits its
  source's record only when that record is ``raw``.
- **Existing qcow2 volumes keep working** side by side with raw ones (attach,
  extend, snapshots, clones, migration within the share), except for revert:
  **in 3.0.12, revert to snapshot works for raw files only.** A qcow2 file is
  refused and left unchanged; Cinder marks the volume ``error``, and since
  its data is intact an administrator can set it back with
  ``cinder reset-state --state available <volume>``. To get the snapshot's
  data, create a new volume from the snapshot.
- **Old format records.** With ``vmstore_qcow2_volumes`` on, every driver
  before 3.0.11 except 3.0.9.1 recorded volumes created from an image as
  ``qcow2``, although their files are raw. 3.0.12 handles them as raw
  (attach, extend and migrate trust a raw file over a stale ``qcow2``
  record) but never rewrites a record. The platform operator has to correct
  the Cinder and Nova records; on Platform9 PCD that is a Platform9 database
  update.
- **Volume migration (3.0.12):** moving a volume to a host that serves the
  same VMstore share copies nothing; the file stays and only the volume's
  host changes, so qcow2 volumes keep their format and record. To another
  share or array, a qcow2 file is refused (Cinder's generic copy would cut
  it). A raw file is left to Cinder's generic copy; when the destination is
  a VMstore backend, only if it reports creating raw volumes
  (``vmstore_qcow2_volumes: False``, 3.0.12 or later). Cinder skips
  ``migrate_volume`` and goes straight to its generic copy for
  ``--force-host-copy`` and for a retype that migrates the volume: from
  3.0.12-rc2 the driver refuses that copy for a qcow2 file, and any generic
  copy that would change the volume's encryption.
- **Encrypted volumes** (a volume type with encryption) do not start as raw
  files, and the driver handles them as raw whatever their format record
  says:

  - Cinder creates a new empty encrypted volume as a small qcow2
    placeholder with LUKS inside (about 2.3 MB for a 1 GB volume), recorded
    ``raw``. Drivers before 3.0.12 could record ``qcow2`` for it; the record
    does not matter.
  - On its first attach, before Nova opens it, the driver grows the file to
    the volume size and logs the warning ``smaller than its size`` for it.
    Nova then reformats it as a raw LUKS file, and the guest sees the volume
    size minus the LUKS header.
  - A volume created from an image with an encrypted volume type is written
    by the driver as a raw LUKS file of the volume size (3.0.12-rc2 and
    later).
  - Extend grows the file with ``truncate``, revert goes through Cinder's
    generic copy, and migration follows the raw rules above. Cinder's
    generic copy is refused when it would change the volume's encryption (a
    retype between an encrypted and an unencrypted type, or between
    different encryption settings).
- **Converting existing qcow2 volumes to raw** is a separate, VMstore-side
  procedure, not part of the driver.

Design and plan: ``docs/adr/0005-raw-volumes-qcow2-deprecated.md`` in the
driver repository.

Creating Volume Types
=====================

.. code-block:: console

   $ openstack volume type create vmstore
   $ openstack volume type set --property volume_backend_name=vmstore vmstore
