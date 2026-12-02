#!/bin/sh
# The Pod's account: an entry of its own, and 65,536 subordinate IDs above it.
set -e
uid=$(id -u)
gid=$(id -g)
getent passwd "$uid" >/dev/null || echo "orbit:x:$uid:$gid::$HOME:/bin/sh" >>/etc/passwd
getent group "$gid" >/dev/null || echo "orbit:x:$gid:" >>/etc/group
start=$((uid < 100000 ? 100000 : uid + 1))
echo "$(id -un):$start:65536" >>/etc/subuid
echo "$(id -un):$start:65536" >>/etc/subgid
exec "$@"
