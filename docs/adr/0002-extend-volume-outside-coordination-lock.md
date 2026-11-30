# Call extend_volume outside the coordination lock after clone completes

When creating a volume from a snapshot or clone with a larger requested size, `extend_volume` must be called after the VMstore clone operation to resize the file from the source size to the requested size. The clone API inherits the source file size; the resize is a separate local operation. Since 3.0.12 it goes through the driver's own detached extend (`_extend_detached_volume`, ADR-0004), not the base NFS driver's `qemu-img resize`: a raw file is grown with `truncate` and a qcow2 file with `qemu-img resize`, under the new volume's own coordination lock; the file is never shrunk and its size is checked afterwards.

The clone's coordination lock protects VMstore API calls (snapshot lookup, clone creation, file rename) from racing on the same snapshot or volume. `extend_volume` is a local filesystem operation with no VMstore API dependency and does not need that lock. We call it in the outer method, after the locked clone operation returns but before returning `provider_location` to Cinder, so the clone lock is held only for VMstore operations while Cinder still does not consider the volume ready until the extend completes. The extend takes only the new volume's lock, which nothing else holds while the volume is being created.

Calling extend inside the lock (the earlier approach) was safe but unnecessarily widened the lock window, blocking concurrent operations on the same snapshot or volume during what could be a multi-second file resize.

## Consequences

If `extend_volume` fails after a successful clone, the cloned file is left at the source size and Cinder marks the volume as `error`. There is no automatic rollback of the clone. This is consistent with other Cinder NFS driver failure modes and is acceptable: an admin can retry or delete the errored volume.
