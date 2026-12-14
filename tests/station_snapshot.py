"""A Station's machine state, before and after a Run, for the claim that the default
retention leaves the machine as it was.

``SNAPSHOT`` (Linux) and ``SNAPSHOT_MACOS`` run as root there and print sections (``### name``)
of everything a Run could leave: accounts, units, cgroups, processes, files in shared and state
directories, IPC, mounts, ``/etc`` by content; on a Mac, the directory's accounts and groups,
launchd's records, loginwindow's, the privacy database, login records. Values that change on
their own are left out or named for what they are (login session numbers, the observer's own
login and its user manager, the console user's own processes and files), so that two snapshots
differ only where the machine's state differs. On a Mac what only a reboot clears is left out
too: launchd's labels of each login, the skeletons of removed accounts'
``/private/var/folders``, which SIP keeps, the system's diagnostic reports and the console user
key, which names the last login.

``WINDOWS_SNAPSHOT`` does the same on Windows for what a Run or its Lanes could leave there:
accounts, groups, profiles, services and their start types, scheduled tasks, firewall rules
and whether each is on, Remote Desktop's setting and services, the machine's search path, user
rights, the files accounts own where every account writes, Remote Desktop's per-session
devices and keys, LogonUI's last account, and every registry key or value that names one of
the machine's accounts by SID. What Windows changes on its own, timestamps, event logs, app
caches, Windows Update's tasks and the firewall rules Edge's updater adds, it leaves
out.
"""

from __future__ import annotations

import difflib
import shlex

from orbit.core.taskspec import OperatingSystem
from orbit.run.providers.station.machine import Machine

__all__ = [
    "SNAPSHOT",
    "SNAPSHOT_MACOS",
    "WINDOWS_SNAPSHOT",
    "WINDOWS_WALKER",
    "differences",
    "snapshot",
    "windows_snapshot",
]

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


SNAPSHOT_MACOS = r"""
export LC_ALL=C PATH=/usr/bin:/bin:/usr/sbin:/sbin
sec() { printf '\n### %s\n' "$1"; }
# An owner that no account has any more is printed as a number.
owned() { stat -f '%Su %Sg %Sp %N' "$@" 2>/dev/null; }
sec users; dscl . -list /Users UniqueID | sort
for u in $(dscl . -list /Users UniqueID | awk '$2 >= 500 {print $1}'); do
    echo "$u: $(dscl . -read "/Users/$u" PrimaryGroupID NFSHomeDirectory UserShell GeneratedUID \
        2>/dev/null | tr '\n' ' ')"
done
sec groups; dscl . -list /Groups PrimaryGroupID | sort
sec group-membership
for g in $(dscl . -list /Groups); do
    m=$(dscl . -read "/Groups/$g" GroupMembership GroupMembers NestedGroups 2>/dev/null \
        | tr '\n' ' ')
    [ -n "$m" ] && echo "$g: $m"
done
sec dslocal; (cd /private/var/db/dslocal/nodes/Default && ls users groups)
sec homes; owned /Users/*
sec users-shared
find /Users/Shared -xdev -maxdepth 3 -exec stat -f '%Su %Sp %N' {} + 2>/dev/null | sort
sec launchd-disabled-system; launchctl print-disabled system
sec launchd-db; ls -la /private/var/db/com.apple.xpc.launchd | awk 'NR > 1 {print $1, $3, $NF}'
sec launchd-overrides
for f in /private/var/db/com.apple.xpc.launchd/disabled.*.plist \
         /private/var/db/com.apple.xpc.launchd/loginitems.*.plist; do
    [ -f "$f" ] && { echo "$f"; plutil -p "$f"; }
done
sec launch-agents-daemons
for d in /Library/LaunchAgents /Library/LaunchDaemons; do
    (cd "$d" && for f in *; do [ -e "$f" ] && echo "$d/$f $(shasum < "$f" | cut -c1-16)"; done)
done
sec launchd-labels
# Each login leaves a label of loginwindow's and the security agent's, which only a reboot
# clears, and each SSH login one of sshd's.
launchctl list | awk 'NR > 1 {print $3}' | grep -v -E \
    '^com\.(apple\.(loginwindow|security\.(agent\.login|authhost))|openssh\.sshd)\.' | sort -u
sec login-sessions; ps -axo user=,comm= | awk '$2 ~ /loginwindow$/ {print $1}' | sort
sec tcc
sqlite3 -readonly "/Library/Application Support/com.apple.TCC/TCC.db" \
    "select service, client, client_type, auth_value, auth_reason from access order by 1, 2"
sec tmp
find /private/tmp /private/var/tmp -xdev -mindepth 1 -maxdepth 2 -exec stat -f '%Su %Sp %N' {} + \
    2>/dev/null | awk '$1 == "root" || $1 ~ /^[0-9]+$/' | sort -k3
sec library-caches
find /Library/Caches -xdev -mindepth 1 -maxdepth 1 -exec stat -f '%Su %N' {} + | sort -k2
sec listening
lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | awk 'NR > 1 && ($3 == "root" || $3 ~ /^[0-9]+$/) \
    {print $1, $3, $9}' | sort -u
sec loopback; ifconfig lo0 | awk '/inet / {print $2}' | sort
sec opt-usr-local; ls -la /opt /usr/local /usr/local/libexec 2>&1 | awk '{print $1, $3, $NF}'
sec sudoers; ls -la /private/etc/sudoers.d | awk '{print $1, $3, $NF}'; shasum /private/etc/sudoers
sec loginwindow; defaults read /Library/Preferences/com.apple.loginwindow 2>&1
sec console; stat -f '/dev/console %Su' /dev/console
sec mini-setup; ls -la /private/tmp/.AppleMiniSetupDidRun 2>&1 | awk '{print $1, $3, $NF}'
sec cron; ls -la /usr/lib/cron/tabs /usr/lib/cron/jobs 2>&1 | awk '{print $1, $3, $NF}'
sec background-items; sfltool dumpbtm 2>/dev/null | grep -E '^ *Records for UID' | sort -u
sec utmpx; who | awk '{print $1, $2}'
sec processes-of-removed-accounts
ps -axo user=,comm= | awk '$1 ~ /^[0-9]+$/ {print $1, $2}' | sort | uniq -c
sec files-of-removed-accounts
# The skeletons of removed accounts' /private/var/folders, which SIP keeps, are left out.
find /System/Volumes/Data -xdev \( -nouser -o -nogroup \) -prune -print 2>/dev/null \
    | grep -v '^/System/Volumes/Data/private/var/folders/' | sort
"""


async def snapshot(
    machine: Machine, system: OperatingSystem = OperatingSystem.LINUX
) -> dict[str, list[str]]:
    """The machine's state, by section, as its administrator sees it."""
    script = SNAPSHOT_MACOS if system is OperatingSystem.MACOS else SNAPSHOT
    code, stdout, stderr = await machine.run(
        f"bash -c {shlex.quote(script)}", root=True, timeout_sec=900
    )
    assert code == 0, stderr[-2000:]
    return _sections(stdout)


#: Walking the registry and the files' owners in PowerShell takes many minutes; C# seconds.
WINDOWS_WALKER = r"""Add-Type -TypeDefinition @'
using System; using System.Collections.Generic; using System.IO; using Microsoft.Win32;
using System.Security.AccessControl; using System.Security.Principal;
public static class OrbitSnapshot {
  static bool Names(string text, string prefix) {
    int at = text.IndexOf(prefix, StringComparison.OrdinalIgnoreCase);
    while (at >= 0) {
      int end = at + prefix.Length;
      while (end < text.Length && char.IsDigit(text[end])) end++;
      if (text.Substring(at + prefix.Length, end - at - prefix.Length) != "500") return true;
      at = text.IndexOf(prefix, end, StringComparison.OrdinalIgnoreCase);
    }
    return false;
  }
  static bool Exactly(string text, string sid) {
    int at = text.IndexOf(sid, StringComparison.OrdinalIgnoreCase);
    while (at >= 0) {
      int end = at + sid.Length;
      if (end >= text.Length || !char.IsDigit(text[end])) return true;
      at = text.IndexOf(sid, end, StringComparison.OrdinalIgnoreCase);
    }
    return false;
  }
  public static List<string> Naming(string root, string sid) {
    var found = new List<string>();
    foreach (string line in Mentions(root, sid, true)) found.Add(line);
    return found;
  }
  public static List<string> Mentions(string root, string prefix) {
    return Mentions(root, prefix, false);
  }
  static List<string> Mentions(string root, string prefix, bool exact) {
    var found = new List<string>(); var pending = new Stack<string>(); pending.Push(root);
    while (pending.Count > 0) {
      string path = pending.Pop(); RegistryKey key = null;
      try { key = Registry.LocalMachine.OpenSubKey(path, false); } catch { continue; }
      if (key == null) continue;
      using (key) {
        if (exact ? Exactly(path, prefix) : Names(path, prefix)) found.Add("key " + path);
        try {
          foreach (string name in key.GetValueNames()) {
            object value = null;
            var raw = RegistryValueOptions.DoNotExpandEnvironmentNames;
            try { value = key.GetValue(name, null, raw); } catch {}
            string text = value is string[]
              ? string.Join("|", (string[])value) : Convert.ToString(value);
            string named = name + " " + text;
            if (exact ? Exactly(named, prefix) : Names(named, prefix)) {
              found.Add("value " + path + " [" + name + "]");
            }
          }
          foreach (string child in key.GetSubKeyNames()) pending.Push(path + "\\" + child);
        } catch {}
      }
    }
    found.Sort(StringComparer.Ordinal); return found;
  }
  public static List<string> Owned(string root, bool below, string prefix) {
    var found = new List<string>(); var pending = new Stack<string>(); pending.Push(root);
    while (pending.Count > 0) {
      string directory = pending.Pop(); string[] entries;
      try { entries = Directory.GetFileSystemEntries(directory); } catch { continue; }
      foreach (string entry in entries) {
        FileAttributes attributes;
        try { attributes = File.GetAttributes(entry); } catch { continue; }
        bool folder = (attributes & FileAttributes.Directory) != 0;
        bool link = (attributes & FileAttributes.ReparsePoint) != 0;
        string owner = "?";
        try {
          var part = AccessControlSections.Owner;
          FileSystemSecurity security = folder
            ? (FileSystemSecurity)Directory.GetAccessControl(entry, part)
            : File.GetAccessControl(entry, part);
          owner = security.GetOwner(typeof(SecurityIdentifier)).Value;
        } catch {}
        if (Names(owner, prefix)) found.Add(entry + " " + owner);
        if (folder && !link && below) pending.Push(entry);
      }
    }
    found.Sort(StringComparer.Ordinal); return found;
  }
}
'@
"""
WINDOWS_SNAPSHOT = (
    r"""$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue
function sec($name) { ''; "### $name" }
"""
    + WINDOWS_WALKER
    + r"""
$administrator = Get-LocalUser | Where-Object { $_.SID.Value -like 'S-1-5-21-*-500' }
$machine = $administrator.SID.Value -replace '-500$', ''
sec accounts
Get-LocalUser | Sort-Object Name | ForEach-Object { "$($_.Name) $($_.SID.Value) $($_.Enabled)" }
sec groups
foreach ($g in Get-LocalGroup | Sort-Object Name) {
  $members = @(Get-LocalGroupMember -Group $g -ErrorAction SilentlyContinue |
    ForEach-Object { $_.SID.Value } | Sort-Object)
  "$($g.SID.Value) $($members -join ',')"
}
sec profiles
Get-ChildItem 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList' |
  ForEach-Object { "$($_.PSChildName) $((Get-ItemProperty $_.PSPath).ProfileImagePath)" } |
  Sort-Object
Get-ChildItem -Force C:\Users | ForEach-Object Name | Sort-Object
sec services
Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Services' | ForEach-Object {
  $p = Get-ItemProperty $_.PSPath
  "$($_.PSChildName) start=$($p.Start) delayed=$($p.DelayedAutostart)" } | Sort-Object
sec tasks
# Windows Update's orchestrator makes and removes tasks of its own, at sign-ins too.
Get-ScheduledTask | Where-Object TaskPath -ne '\Microsoft\Windows\UpdateOrchestrator\' |
  ForEach-Object { "$($_.TaskPath)$($_.TaskName) $($_.Principal.UserId)" } | Sort-Object
sec firewall-rules
# Edge's updater, run by its logon task at an account's sign-in, adds its own rules
# ('Microsoft Edge (mDNS-In)' and the like) when it installs a newer WebView2.
Get-NetFirewallRule | Where-Object DisplayName -notlike 'Microsoft Edge (*' |
  ForEach-Object { "$($_.Name) $($_.Owner) $($_.Enabled) $($_.Action)" } | Sort-Object
sec remote-desktop
$server = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
"fDenyTSConnections=$($server.fDenyTSConnections)"
Get-Service TermService, SessionEnv, UmRdpService | ForEach-Object { "$($_.Name) $($_.Status)" }
sec path
[Environment]::GetEnvironmentVariable('Path', 'Machine')
sec user-rights
$rights = Join-Path $env:TEMP "orbit-rights-$PID.inf"
secedit /export /areas USER_RIGHTS /cfg $rights /quiet | Out-Null
Get-Content $rights | Where-Object { $_ -like 'Se*' } | Sort-Object
Remove-Item $rights -Force -ErrorAction SilentlyContinue
sec framework
foreach ($p in 'C:\ProgramData\Orbit', 'C:\logs', 'C:\validation') {
  "$p $(Test-Path -LiteralPath $p)"
}
sec owned-files
$places = @(@('C:\ProgramData', $true), @('C:\Windows\Temp', $true),
  @('C:\Users\Public', $true), @('C:\', $false), @('C:\$Recycle.Bin', $true))
foreach ($place in $places) {
  [OrbitSnapshot]::Owned($place[0], $place[1], "$machine-")
}
sec session-devices
$rdp = '^(SWD\\REMOTEDISPLAYENUM|TERMINPUT_BUS|DISPLAY\\DEFAULT_MONITOR)'
Get-PnpDevice | Where-Object { $_.InstanceId -match $rdp } | ForEach-Object InstanceId |
  Sort-Object
sec session-keys
$volatile = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\VolatileUserMgrKey'
Get-ChildItem $volatile -ErrorAction SilentlyContinue | ForEach-Object PSChildName | Sort-Object
Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Services\bam\State\UserSettings' |
  ForEach-Object PSChildName | Sort-Object
sec logonui
$logonui = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI'
$values = Get-ItemProperty $logonui
foreach ($n in 'SelectedUserSID', 'LastLoggedOnUser', 'LastLoggedOnSAMUser',
             'LastLoggedOnUserSID') {
  "$n=$($values.$n)"
}
sec registry-accounts
# Every key, value name or string value of SOFTWARE and SYSTEM that names an account of the
# machine's by SID, but for its built-in administrator.
foreach ($hive in 'SOFTWARE', 'SYSTEM') {
  [OrbitSnapshot]::Mentions($hive, "$machine-") | Where-Object { $_ -notmatch 'hivelist' }
}
"""
)


async def windows_snapshot(machine: Machine) -> dict[str, list[str]]:
    """A Windows machine's state, by section, as its administrator sees it."""
    from orbit.run.providers.station.windows import WindowsBackend

    code, stdout, stderr = await WindowsBackend().powershell(
        machine, WINDOWS_SNAPSHOT, timeout_sec=1200
    )
    assert code == 0, (stderr or stdout)[-2000:]
    return _sections(stdout)


def _sections(stdout: str) -> dict[str, list[str]]:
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
