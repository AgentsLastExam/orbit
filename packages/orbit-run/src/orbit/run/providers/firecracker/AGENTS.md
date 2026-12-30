# Firecracker Provider: problems and decisions

How this Provider works is in the Providers [README](README.md#firecracker). This file
records the problems peculiar to it and what we decided.

## A single writable disk across saved rounds

**Problem.** Each read-only layer takes one of Firecracker's few virtio-mmio devices. An
agent deleting or replacing files from a prior round also leaves all their old blocks
charged to the next one.

**Decision.** A snapshot keeps the immutable root and a checked sparse copy of the one
writable ext4. Its next boot gets a private clone of that copy. Reflinks share unchanged
blocks where available. If copying all allocated blocks would use the Host reserve,
the copy requires a reflink. The runner's e2fsck checks the saved copy and discards free
extents before Orbit records its identity. A larger budget grows only the clone using
resize2fs in the same runner image. The Host never mounts a guest filesystem.

**Problem.** The runner seeds each new disk with the current settings. Reusing settings
from a previous boot could restore stale environment variables or resolvers.

**Decision.** The init always reads fresh settings on vdb and unlinks them. On a fresh
boot this disk also holds the overlay. On a restored boot the init unmounts the small seed
and mounts the private copy on vdc for the overlay.

## The writable disk

**Problem.** ext4 keeps 5% of a disk for root, which `df` leaves out but an agent that is
root could write.

**Decision.** The runner makes the writable disk sparse and with `mke2fs -m 0`, of
`storage.disk_mb(0, storage_mb)`. Orbit saves the first ready disk use in bytes. Each boot
gets its budget less current use over that baseline. The runner directory keeps the
baseline and active disk for a later reattachment. A save frees the reserve before
measuring usage.

## Volumes on a microVM

**Problem.** A separate verifier of another image must see the solver's volumes as its
snapshot keeps them, without a copy through the Host, and a microVM has few devices.

**Decision.** Each volume overlays the image directory with `volumes/<hash>/upper` on
the writable disk, sharing the root's quota. A separate verifier attaches the solver's
two disks read-only and mounts the saved volume directories over the solver's image
directories, with writable changes on its own disk. It then detaches the mounts of the
solver's disks so the rest of their contents are outside the verifier's tree.
