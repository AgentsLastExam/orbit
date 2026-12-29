# Firecracker

[All Providers](../README.md)

`FirecrackerProvider` runs a container Task's prepared image, the one Docker runs, as a
Firecracker microVM with its own kernel. The Host needs Docker, `/dev/kvm` and
`/dev/net/tun`, so macOS and Windows Hosts cannot run it. The runner holds Firecracker
1.17.0 and the guest kernel 6.1.155 its CI publishes, which has no `nf_tables`, so an image
cannot run Docker or iptables-nft inside; the machine has no display device or GPU.

- **The disk.** The image, with the framework layer Docker adds, is exported and written by
  the runner's `mke2fs -d` into an ext4 without a journal, once per image, runner and init,
  in `firecracker-disks/` in the Orbit cache; the container base takes about a minute.
  Every Sandbox of the image mounts it read-only. It is one flat filesystem, so Tasks on
  one base share none of it.
- **The writable disk** is a sparse ext4 the init lays over the image with overlayfs.
  Its root and volume changes share one quota. A saved microVM keeps the image and this
  one checked disk, however many times it has been saved. A new boot takes a private
  writable copy and fresh settings. Removing inherited files returns room on that disk
  and on subsequent boots. A separate verifier views the saved volumes read-only under
  writable changes of its own.
- **The init**, `firecracker/guest_init.py`, is PID 1 on the framework's Python. It mounts
  the kernel's filesystems and `/dev/shm`, half the guest's memory, starts guestd as root,
  and runs the image's `ENTRYPOINT` and `CMD` as Docker would, with its `ENV`, `USER` and
  `WORKDIR` and the request's variables, their output going to `command.log` on the
  writable disk. When the command exits, the microVM stops.
- **The network.** The guest is `172.30.0.2` on the runner's `tap0`, NATed to the runner's
  Docker network; sealing adds the QEMU runner's rules on `tap0`.
