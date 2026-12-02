#!/usr/bin/env bash
# Install the checkout's build of Orbit's runtime on the Host's rootful Docker daemon, as
# README.md#install-on-a-host describes, changing only what differs: the build's directory
# is unpacked beside its place and renamed into it when it is missing, and the three
# registrations README.md shows are written whole into /etc/docker/daemon.json, whose other
# runtimes and keys stay, and applied with a reload, when they differ from what is there.
#
#   images/runtimes/gvisor/install.sh [--wait]
#
# The build comes from the image build.sh leaves in Docker, or else from the image of the build
# published for the Host's architecture; --wait waits up to 30 minutes for that, as CI on main
# does while the images workflow of the same push publishes it.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
version=$(sed -n 's/^VERSION=\([0-9.]*\)$/\1/p' "$here/build.sh")
build=$("$here/build.sh" --id)
dir=/usr/local/lib/orbit-gvisor/$version.$build
if [[ ! -x $dir/runsc ]]; then
    image=ghcr.io/agentslastexam/orbit-gvisor:$version
    label='{{index .Config.Labels "orbit.gvisor.build"}}'
    if [[ $(docker image inspect -f "$label" "$image" 2>/dev/null) != "$build" ]]; then
        image=$image-$build-$(docker version -f '{{.Server.Arch}}')
        tries=1
        [[ ${1-} == --wait ]] && tries=60
        until docker pull --quiet "$image" >/dev/null; do
            (( --tries > 0 )) || {
                echo "ERROR: cannot pull $image: the images workflow publishes a build once it" \
                    "reaches main. To install this one first, build it with" \
                    "$here/build.sh WORKDIR and run this again." >&2
                exit 1
            }
            sleep 30
        done
    fi
    id=$(docker create "$image")
    trap 'docker rm "$id" >/dev/null' EXIT
    # Renamed into place once whole: a copy cut short stays in the partial directory, which
    # the next run starts afresh.
    sudo rm -rf "$dir.partial"
    sudo mkdir -p "$dir.partial"
    docker cp "$id":/gvisor/. - | sudo tar -x -C "$dir.partial"
    sudo mv -T "$dir.partial" "$dir"
fi

config=/etc/docker/daemon.json
current=$(if [[ -e $config ]]; then cat "$config"; else echo '{}'; fi)
wanted=$(awk '/^```$/ { p = 0 } p; /^```json$/ { p = 1 }' "$here/README.md" \
    | sed "s/<build>/$build/" \
    | jq --argjson current "$current" '.runtimes as $orbit | $current | .runtimes += $orbit')
if [[ $(jq -S . <<<"$current") != "$(jq -S . <<<"$wanted")" ]]; then
    sudo tee "$config" <<<"$wanted" >/dev/null
    # dockerd reloads its runtimes on SIGHUP, leaving running containers alone.
    sudo systemctl reload docker
fi
"$dir/runsc" --version
