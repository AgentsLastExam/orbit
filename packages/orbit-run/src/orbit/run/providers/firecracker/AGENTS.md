# Firecracker Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#firecracker). This file
records the problems peculiar to it and what we decided.

## A microVM booted from a snapshot counts what the snapshot holds

**Problem.** The guest's `df /` shows only the writable disk, so a microVM booted from a
snapshot could write `storage_mb` again over what the snapshot's layers hold.

**Decision.** A save frees Orbit's reserve and records the writable disk's use plus what its
own snapshot held (`written_mb`, also the runner's label `orbit.firecracker.written_mb`); a
microVM booted from it gets what `storage_mb` leaves beyond that as its room.

## The writable disk

**Problem.** ext4 keeps 5% of a disk for root, which `df` leaves out but an agent that is
root could write.

**Decision.** The runner makes the writable disk sparse and with `mke2fs -m 0`, of
`storage.disk_mb(0, room)`, and Orbit's reserve takes what the agent may not use once the
microVM is up.

## A Sandbox that will be saved can boot from a snapshot it cannot save again

**Problem.** A microVM stacks at most eight layers, since each is a drive and Firecracker's
virtio-mmio devices share 19 interrupt lines, which a separate verifier attaching a
snapshot's drives beside its own must also fit. So one booted from a snapshot of eight fails
when it is saved, after the agent's whole run, as a snapshot verifier's solver or a solver
kept as a snapshot would be.

**Decision.** The profile declares `max_saves = 8`, so selection passes over a Task, or
refuses its Run, whose episode plans more saves in a row (`SandboxRequest.saves`, counted as
[Provider selection](../../../../../../../docs/specs/sandbox-image.md#provider-selection)
says). `create` refuses before it boots a request whose snapshot's layers and saves together
exceed eight. Refused rather than flattened: merging the layers would copy the whole disk,
which the layers exist to avoid.

## Volumes on a microVM

**Problem.** A separate verifier of another image must see the solver's volumes as its
snapshot keeps them, without a copy through the Host, and a microVM has few devices.

**Decision.** Each volume is an overlay of the image's directory and of what each layer
wrote for it, `volumes/<hash>/upper` on that layer's disk, under a layer on the writable
disk, so a snapshot keeps it as it keeps the root. A separate verifier attaches the
snapshot's disks read-only after its own, mounts the same layers under one of its own, and
then detaches the disks' mounts so the rest of the solver's disk is out of its tree.
- On the writable disk rather than a disk per volume: no more devices, and `storage_mb`
  counts it as it counts the rest.
- Named by a hash of the path, the same in every snapshot, so a verifier finds a volume's
  directory in each layer without a record of its own.
