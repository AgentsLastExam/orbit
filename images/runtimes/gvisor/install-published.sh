#!/usr/bin/env bash
# Install a published build of Orbit's gVisor runtime on this Host's rootful Docker daemon and
# register it as README.md#install-on-a-host shows, for a self-hosted CI runner whose account
# may not use sudo otherwise. Run as root from a root-owned copy, never from a checkout:
#
#   install -o root -g root -m 0755 install-published.sh /usr/local/sbin/orbit-gvisor-install-published
#   echo 'RUNNER ALL=(root) NOPASSWD: /usr/local/sbin/orbit-gvisor-install-published' \
#       > /etc/sudoers.d/orbit-gvisor-install-published
#
#   sudo /usr/local/sbin/orbit-gvisor-install-published VERSION BUILD
#
# It takes only the build's version and id, installs only the image Orbit's images workflow
# published of that build, and writes the runtime arguments held here, never ones a job
# gives it; daemon.json is backed up before it changes, and applied with a reload, which
# leaves running containers alone. A change to the arguments needs this copy updated too.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

(( $# == 2 )) || { echo "usage: $0 VERSION BUILD" >&2; exit 2; }
version=$1
build=$2
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && $build =~ ^[0-9a-f]{12}$ ]] || {
    echo "ERROR: not a version and a build id: $version $build" >&2
    exit 2
}
dir=/usr/local/lib/orbit-gvisor/$version.$build
if [[ ! -x $dir/runsc ]]; then
    image=ghcr.io/agentslastexam/orbit-gvisor:$version-$build-$(docker version -f '{{.Server.Arch}}')
    docker pull --quiet "$image" >/dev/null
    label='{{index .Config.Labels "orbit.gvisor.build"}}'
    [[ $(docker image inspect -f "$label" "$image") == "$build" ]] || {
        echo "ERROR: $image is not build $build" >&2
        exit 1
    }
    id=$(docker create "$image")
    trap 'docker rm "$id" >/dev/null' EXIT
    rm -rf "$dir.partial"
    mkdir -p "$dir.partial"
    docker cp "$id":/gvisor/. - | tar -x -C "$dir.partial"
    mv -T "$dir.partial" "$dir"
fi

common='["--overlay2=none", "--allow-suid", "--nvproxy-allowed-driver-capabilities=all",
    "--allow-flag-override", "--oci-seccomp=false", "--landlock=enabled"]'
config=/etc/docker/daemon.json
current=$(if [[ -e $config ]]; then cat "$config"; else echo '{}'; fi)
wanted=$(jq --arg runsc "$dir/runsc" --argjson common "$common" '.runtimes += {
    "runsc": {path: $runsc, runtimeArgs: $common},
    "runsc-net-raw": {path: $runsc, runtimeArgs: ($common + ["--net-raw"])},
    "runsc-nested": {path: $runsc, runtimeArgs: ($common + ["--TESTONLY-nftables"])}
}' <<<"$current")
if [[ $(jq -S . <<<"$current") != "$(jq -S . <<<"$wanted")" ]]; then
    [[ ! -e $config ]] || cp -p "$config" "$config.orbit-$(date -u +%Y%m%dT%H%M%SZ)"
    jq . <<<"$wanted" >"$config.partial"
    mv "$config.partial" "$config"
    # dockerd reloads its runtimes on SIGHUP, leaving running containers alone.
    systemctl reload docker
    [[ $(docker info -f '{{(index .Runtimes "runsc").Path}}') == "$dir/runsc" ]] || {
        echo "ERROR: Docker did not take the new runtimes; it was not restarted" >&2
        exit 1
    }
fi
"$dir/runsc" --version
