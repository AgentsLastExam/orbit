# The Remote Desktop client a Windows Station's Lane signs in to its own desktop session with.
#
# The station Provider runs one per Lane on the Host, on the Host's network, where the Lane's
# SSH session forwards the machine's Remote Desktop port to a loopback port of the Host's:
# FreeRDP 3 draws into an Xvfb of its own, which nothing else reads, since the agent's desktop
# is captured on the machine itself. The Lane's password arrives on standard input, never on
# a command line.
#
# Published under each engine version by .github/workflows/images.yml; `images/build.sh
# orbit-rdp-client` builds a version not yet published.
FROM ubuntu:24.04@sha256:261d8cb462e9e7dba34577fd5e443220b1d9cc650157958bbab4523a5c5124e2
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        freerdp3-x11 xvfb xauth ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY entrypoint.sh /usr/local/bin/orbit-rdp
ENTRYPOINT ["/usr/local/bin/orbit-rdp"]
