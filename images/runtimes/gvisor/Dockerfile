# Orbit's gVisor runtime, as gVisor's release tarball lays it out: runsc, the containerd
# shim and the sidecars runsc runs from gvisor-bin/ next to itself, all from one build of
# Orbit's gVisor fork; and ptq, the quota FUSE server a rootless Sandbox's disk runs on
# (README.md).
#
# Nothing runs this image as a sandbox: an operator copies /gvisor onto the Host and
# registers its runsc with Docker (README.md), and a Slurm compute node copies it into
# Orbit's cache. The entrypoint lets `docker create` take it and `docker run --rm <image>
# --version` print the build. build.sh builds the tarball with gVisor's own Bazel build and
# then this image; .github/workflows/images.yml publishes it whenever its build changes.

# ptq: libfuse's passthrough_hp with ptq.patch, linked statically.
FROM debian:trixie AS ptq
RUN apt-get update && apt-get install -y --no-install-recommends g++ meson ninja-build patch \
        pkg-config && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:bcd19582c5e30f7fe45dd86a5540e998590aa01903afc7ebcbeea6c8ac5421ee \
    https://github.com/libfuse/libfuse/releases/download/fuse-3.18.3/fuse-3.18.3.tar.gz /fuse.tar.gz
COPY ptq.patch /
RUN mkdir /fuse && tar -xzf /fuse.tar.gz -C /fuse --strip-components=1 && cd /fuse \
    && patch -p1 < /ptq.patch \
    && meson setup build -Dbuildtype=release -Ddefault_library=static -Dutils=false \
        -Dtests=false -Denable-io-uring=false -Dcpp_link_args=-static \
    && ninja -C build example/passthrough_hp && strip -o /ptq build/example/passthrough_hp

FROM scratch

ADD gvisor.tar.bz2 /gvisor/
COPY --from=ptq /ptq /gvisor/ptq

ARG GVISOR_TAG
ARG BUILD_ID
LABEL org.opencontainers.image.source="https://github.com/AgentsLastExam/orbit" \
      org.opencontainers.image.description="gVisor runsc from Orbit's fork" \
      orbit.role="gvisor-runtime" \
      orbit.gvisor.release="${GVISOR_TAG}" \
      orbit.gvisor.build="${BUILD_ID}"

ENTRYPOINT ["/gvisor/runsc"]
