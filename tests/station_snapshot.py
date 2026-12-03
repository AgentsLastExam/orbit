"""A Station's machine state, before and after a Run, for the claim that the default
retention leaves the machine as it was.

``SNAPSHOT`` runs as root there and prints sections (``### name``) of everything a Run could
leave: accounts, units, cgroups, processes, files in shared and state directories, IPC,
mounts, ``/etc`` by content. Values that change on their own are left out or named for what
they are (login session numbers, the observer's own login and its user manager), so that two
snapshots differ only where the machine's state differs.
"""

from __future__ import annotations

import difflib
import shlex

from orbit.run.providers.station.machine import Machine

__all__ = ["SNAPSHOT", "differences", "snapshot"]

SNAPSHOT = r"""
set -u
export LC_ALL=C
observer=${SUDO_UID:-0}
sec() { printf '\n### %s\n' "$1"; }
listing() { # every entry below, without following links, with owner, mode, type, size
    for p in "$@"; do
        [ -e "$p" ] || { echo "(absent) $p"; continue; }
        # A directory's size is its entries', which the listing shows.
        find "$p" -xdev -printf '%p\t%u:%g\t%m\t%y\t%s\t%l\n' 2>/dev/null \
            | awk -F '\t' 'BEGIN {OFS = "\t"} $4 == "d" {$5 = "-"} {print}' | sort
    done
}
sessions() { sed -E 's/session-[0-9]+/session-N/g'; }

sec passwd; sort /etc/passwd
sec group; sort /etc/group
sec shadow-names; cut -d: -f1,2 /etc/shadow | sed -E 's/:(\$[^:]*)$/:<hash>/' | sort
sec gshadow-names; cut -d: -f1 /etc/gshadow | sort
sec subuid; sort /etc/subuid 2>/dev/null
sec subgid; sort /etc/subgid 2>/dev/null
sec account-db-hashes
for f in /etc/passwd /etc/group /etc/shadow /etc/gshadow /etc/subuid /etc/subgid \
         /etc/passwd- /etc/group- /etc/shadow- /etc/gshadow- /etc/subuid- /etc/subgid-; do
    if [ -e "$f" ]; then echo "$(sha256sum < "$f" | cut -c1-16) $(stat -c '%U:%G %a' "$f") $f"
    else echo "absent $f"; fi
done
sec homes; listing /home /root
sec system-unit-files
systemctl list-unit-files --no-legend --no-pager | awk '{print $1, $2}' | sessions | sort -u
sec user-unit-files-global
systemctl --global list-unit-files --no-legend --no-pager 2>/dev/null | awk '{print $1, $2}' | sort
sec loaded-units
systemctl list-units --all --no-legend --no-pager --plain | awk '{print $1, $2, $3, $4}' \
    | sessions | grep -v -E "^(user@|user-runtime-dir@|user-)$observer[.]" | sort -u
sec systemd-runtime-dirs
listing /run/systemd/transient /run/systemd/system.control /etc/systemd/system.control \
    /run/systemd/users | sessions \
    | grep -v -E "^/run/systemd/(users/$observer|transient/session-N)" | sort -u
sec etc-systemd; listing /etc/systemd /etc/xdg/autostart
sec lingering; ls -A /var/lib/systemd/linger 2>/dev/null
sec logind-users
loginctl list-users --no-legend 2>/dev/null | awk -v o="$observer" '$1 != o {print $1, $2}' | sort
sec crontabs
listing /var/spool/cron /etc/cron.d /etc/cron.allow /etc/cron.deny /etc/at.allow /etc/at.deny
sec at-jobs; atq 2>/dev/null | awk '{print $NF}' | sort | uniq -c
sec sudoers
for f in /etc/sudoers /etc/sudoers.d/*; do
    echo "$(sha256sum < "$f" | cut -c1-16) $(stat -c '%U:%G %a' "$f") $f"
done
sec sudo-state; listing /var/lib/sudo /run/sudo | grep -v -E "^/run/sudo/ts/"
sec listening
ss -H -ltnup 2>/dev/null | awk '{print $1, $5, $7}' | sed -E 's/pid=[0-9]+,//g; s/fd=[0-9]+//g' \
    | sort -u
sec packages
{ dpkg-query -W -f '${Package} ${Version} ${db:Status-Abbrev}\n' 2>/dev/null
  rpm -qa --qf '%{NAME} %{VERSION}-%{RELEASE}.%{ARCH}\n' 2>/dev/null; } | sort
sec processes
# The user and command of every process but kernel threads, udev's workers, which come and go,
# and the observer's own login: this snapshot's chain and its user manager.
python3 -I - "$$" "$observer" <<'PY'
import collections, os, pwd, sys
me, observer = int(sys.argv[1]), sys.argv[2]
procs = {}
for d in os.listdir("/proc"):
    if not d.isdigit():
        continue
    try:
        st = open(f"/proc/{d}/stat").read()
        comm = st[st.index("(") + 1 : st.rindex(")")]
        ppid = int(st[st.rindex(")") + 2 :].split()[1])
        uid = os.stat(f"/proc/{d}").st_uid
        group = open(f"/proc/{d}/cgroup").read()
    except (OSError, ValueError):
        continue
    procs[int(d)] = (ppid, comm, uid, group)
def chain(pid):
    seen = []
    while pid in procs and pid not in seen:
        seen.append(pid); pid = procs[pid][0]
    return seen
mine = set(chain(me))
def user(uid):
    try: return pwd.getpwuid(uid).pw_name
    except KeyError: return str(uid)
count = collections.Counter()
for pid, (ppid, comm, uid, group) in procs.items():
    if pid == 2 or ppid == 2 or pid in mine or me in chain(pid) or comm == "(udev-worker)":
        continue
    if comm == "systemd-udevd" and procs.get(ppid, (0, ""))[1] == "systemd-udevd":
        continue  # udev's workers before systemd 251 named them so
    if f"/user.slice/user-{observer}.slice/" in group:
        continue
    count[(user(uid), comm)] += 1
for (u, c), n in sorted(count.items()):
    print(n, u, c)
PY
sec cgroups
find /sys/fs/cgroup -maxdepth 3 -type d -printf '%P\n' | sessions \
    | grep -v -E "^user.slice/user-$observer[.]slice" | sort -u
sec sysv-ipc; ipcs -a 2>/dev/null | awk 'NF>=5 && $1 ~ /^0x/ {print $3, $4}' | sort | uniq -c
sec shared-dirs
listing /tmp /var/tmp /dev/shm /opt /usr/local /var/mail /var/crash /var/lib/apport \
    /var/lib/AccountsService /var/lib/systemd/coredump
ls -d /logs /opt/orbit /opt/validation /opt/orbit-python 2>&1
sec journal-files
# Each journal by name: what journald archives as it rotates, as it does once a file is full,
# is the same journal's logs.
find /var/log/journal /run/log/journal -name '*.journal*' -printf '%f\t%u:%g\n' 2>/dev/null \
    | sed -E 's/@[^\t]*\.journal~?\t/.journal\t/' | sort -u
sec lastlog-records
if command -v lastlog >/dev/null; then
    lastlog 2>/dev/null | awk 'NR>1 && $0 !~ /Never logged in/ {print $1}' | sort
fi
sec unowned-files
for m in $(findmnt -rn -o TARGET -t ext4,xfs,btrfs,tmpfs,vfat); do
    find "$m" -xdev \( -nouser -o -nogroup \) -printf '%p\t%U:%G\n' 2>/dev/null
done | sort -u
sec state-dirs
for p in /var/lib /var/cache /var/spool /run/lock /etc; do
    find "$p" -xdev -not -path '/var/lib/dpkg/*' -not -path '/var/lib/apt/lists/*' \
        -not -path '/var/cache/apt/*' -printf '%p\t%u:%g\t%m\t%y\n' 2>/dev/null
done | sort
sec run-dir
find /run -xdev -not -path '/run/user/*' -not -path '/run/systemd/journal/streams/*' \
    -not -path '/run/udev/data/*' -not -path '/run/systemd/units/*' \
    -not -path '/run/systemd/inhibit/*' -not -path '/run/systemd/sessions/*' \
    -not -path '/run/systemd/users/*' -not -path '/run/systemd/transient/session-*' \
    -not -path '/run/sudo/*' -printf '%p\t%u:%g\t%m\t%y\n' 2>/dev/null | sessions | sort
sec mounts; findmnt -rn -o TARGET,FSTYPE | grep -v -E "^/run/user/$observer( |/)" | sort
sec etc-content
find /etc -xdev -type f -print0 2>/dev/null | sort -z | xargs -0 sha256sum 2>/dev/null \
    | awk '{print substr($1,1,16), $2}'
sec etc-links; find /etc -xdev -type l -printf '%p -> %l\n' | sort
"""


async def snapshot(machine: Machine) -> dict[str, list[str]]:
    """The machine's state, by section, as its administrator sees it."""
    code, stdout, stderr = await machine.run(
        f"bash -c {shlex.quote(SNAPSHOT)}", root=True, timeout_sec=600
    )
    assert code == 0, stderr[-2000:]
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in stdout.splitlines():
        if line.startswith("### "):
            current = sections.setdefault(line[4:].strip(), [])
        elif current is not None and line.strip():
            current.append(line)
    return sections


def differences(before: dict[str, list[str]], after: dict[str, list[str]]) -> str:
    """Each section that differs, its lines removed (``-``) and added (``+``); empty when
    none differs."""
    out: list[str] = []
    for name in dict.fromkeys([*before, *after]):
        old, new = before.get(name, []), after.get(name, [])
        if old == new:
            continue
        out.append(f"=== {name}")
        out.extend(
            line
            for line in difflib.unified_diff(old, new, lineterm="", n=0)
            if not line.startswith(("---", "+++", "@@"))
        )
    return "\n".join(out)
