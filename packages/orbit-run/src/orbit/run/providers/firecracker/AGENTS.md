# Firecracker Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#firecracker). This file
records the problems peculiar to it: what we saw, what we measured, and what we decided.

## A microVM booted from a snapshot counts what the snapshot holds

**Decision.** A save frees Orbit's reserve and records the writable disk's use as the
guest's `df /` shows it, plus what its own snapshot held (`written_mb`, also a runner
label); a microVM booted from it has `storage_mb` less that as its room. Overlayfs reports
only the writable disk, so without it a snapshot's layers would not count.

## The writable disk

**Decision.** One sparse `truncate` and `mke2fs -m 0`, of `storage.disk_mb(0, room)`, and
Orbit's reserve takes what the agent may not use once the microVM is up. ext4 otherwise
keeps 5 % for root, which `df` leaves out but an agent that is root could write.

## A Sandbox that will be saved can boot from a snapshot it cannot save again

**Problem.** A microVM stacks at most eight layers, so one booted from a snapshot of eight
fails when it is saved, after the agent's whole run, as a snapshot verifier's solver or a
solver kept as a snapshot would be.

**Solution.** A request says how many snapshots in a row its episode may save
(`SandboxRequest.saves`), counted as
[Provider selection](../../../../../../../docs/specs/sandbox-image.md#provider-selection)
says. The profile declares the limit (`max_saves = 8`), so selection passes a Task over, or
refuses its Run, before anything starts when it plans more; `create` refuses, before it
boots anything, a request whose snapshot's layers and saves together exceed eight, as one
booted from a snapshot an earlier episode left may.

**Decisions.**
- Refused rather than flattened: merging the layers would copy the whole disk, which the
  layers exist to avoid.

## Volumes on a microVM

**Problem.** A separate verifier of another image must see the solver's volumes as its
snapshot keeps them without a copy through the Host, and a microVM's devices are few.

**Solution.** The init mounts each volume as an overlay of the image's directory and of
what each layer wrote for it, `volumes/<hash>/upper` on that layer's disk, under a layer on
the writable disk, apart from the root's own upper. A snapshot keeps it as it keeps the
root, with no file of its own. A separate verifier attaches the snapshot's root and layer
disks read-only after its own, at most nine more drives beside its own two, within
Firecracker's 19 interrupt lines, and mounts the same layers under one of its own.

**Decisions.**
- On the writable disk rather than a disk per volume: no more devices, and `storage_mb`
  counts it as it counts the rest.
- Named by a hash of the path, the same in every snapshot, so a verifier finds a volume's
  layers without a record of their order.
- The verifier detaches the snapshot's disks once the overlays hold them, so the rest of
  the solver's disk is not in its tree.
