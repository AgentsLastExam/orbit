# The container that hosts a virtual machine.
#
# Orbit does not run `qemu-system-x86_64` on the host. This image does, and it is inherited
# rather than written: the parts that are tedious and easy to get subtly wrong — device
# permissions, the guest's bridge and its DHCP, port forwarding to the guest, signal
# handling — were already solved here, and re-solving them would buy nothing.
#
# What we change is small and deliberate: the entrypoint states what *this* framework
# expects, checks the disk chain the way our overlays are actually built, keeps the disk at
# the size Orbit gave it, and carries no configuration for a benchmark we do not run.
# Publishing it under our own namespace is the other half — a run should not depend on an
# image someone else can move or delete.
#
# Published under each engine version by .github/workflows/images.yml; `images/build.sh
# orbit-qemu-runner` builds a version not yet published.
FROM agentslastexam/ale-qemu:0.2.0

# The Docker leaf's disk helper, which runs in this image, finds a container's writable
# snapshot with containerd's ctr: the official static release, pinned.
ARG CONTAINERD_VERSION=2.4.2
ARG TARGETARCH=amd64
RUN case "$TARGETARCH" in \
        amd64) sha256=da656542e754c699a0f438eab925e6ffdbd6346a4428e659f83dc058f04dcffe ;; \
        arm64) sha256=37b84b9534533672528141b9d815f58621a2fe5deee2daa84317800255756689 ;; \
        *) echo "no containerd release pinned for $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo /tmp/containerd.tar.gz \
        "https://github.com/containerd/containerd/releases/download/v${CONTAINERD_VERSION}/containerd-static-${CONTAINERD_VERSION}-linux-${TARGETARCH}.tar.gz" \
    && echo "${sha256}  /tmp/containerd.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/containerd.tar.gz -C /usr/local bin/ctr \
    && chmod 0755 /usr/local/bin/ctr \
    && rm /tmp/containerd.tar.gz

COPY entrypoint.sh /usr/local/bin/orbit-qemu-entrypoint
RUN chmod 0755 /usr/local/bin/orbit-qemu-entrypoint

# What the guest service listens on, so the entrypoint can say so rather than a reader
# having to know. The provider publishes this port; nothing here binds it.
ENV ORBIT_GUEST_PORT=7411

LABEL org.opencontainers.image.source="https://github.com/AgentsLastExam/orbit" \
      org.opencontainers.image.description="Hosts an Orbit guest VM under qemu/KVM" \
      orbit.role="qemu-runner"

ENTRYPOINT ["/usr/local/bin/orbit-qemu-entrypoint"]
