#!/bin/sh
# orbit-rdp PORT DOMAIN USER WIDTH HEIGHT, the password on standard input: signs USER in to
# its own Remote Desktop session at 127.0.0.1:PORT and keeps it connected, reconnecting after
# a drop. The X server listens on no network and no abstract socket, so the clients of every
# Lane share the Host's network without meeting.
set -eu
port=$1 domain=$2 user=$3 width=$4 height=$5
Xvfb :0 -screen 0 "${width}x${height}x24" -nolisten tcp -nolisten local -noreset \
    >/tmp/xvfb.log 2>&1 &
for _ in $(seq 100); do
    [ -S /tmp/.X11-unix/X0 ] && break
    sleep 0.1
done
[ -S /tmp/.X11-unix/X0 ] || { cat /tmp/xvfb.log >&2; exit 1; }
export DISPLAY=:0
exec xfreerdp3 "/v:127.0.0.1:$port" "/d:$domain" "/u:$user" /from-stdin:force /cert:ignore \
    -clipboard "/size:${width}x${height}" +auto-reconnect /auto-reconnect-max-retries:1000 \
    /log-level:WARN
