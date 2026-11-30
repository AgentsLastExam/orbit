#!/usr/bin/env bash
# Show a fresh code that exists in the Sandbox only as pixels while the agent works.
#
# Setup runs as the framework: the code's text stays in a directory only it reads, root
# renders it, and the viewer runs as the desktop's account with the image on its standard
# input. setsid keeps the viewer past setup, whose session's processes end as it returns.
set -euo pipefail

install -d -o user -g user /home/user/output
rm -f /home/user/output/code.txt
install -d -m 0700 /opt/screen-code
alphabet=ACDEFHJKMNPRTUVWXY34679  # none that reads as another
code=
for _ in 1 2 3 4 5 6; do code+=${alphabet:$((SRANDOM % ${#alphabet})):1}; done
(umask 077 && printf '%s\n' "$code" > /opt/screen-code/code)

lib=/usr/local/lib/screen-code
ready=/tmp/screen-code.ready
rm -f "$ready"
setsid --fork sh -c "/usr/bin/python3 $lib/render.py < /opt/screen-code/code \
    | runuser -u user -- /usr/bin/python3 $lib/show.py $ready" \
    </dev/null >/tmp/screen-code.log 2>&1

# The first screenshot is taken as setup returns, so wait until the code's window fills
# the screen.
for _ in $(seq 1 60); do
    [ -e "$ready" ] && { sleep 1; exit 0; }
    sleep 0.5
done
echo "the code's window never filled the screen" >&2
cat /tmp/screen-code.log >&2
exit 1
