#!/usr/bin/env bash
# Scan folder sizes on a schedule (a systemd user timer), for Alexandria's
# folder sizes and `gu` largest-folders view.
#   data/dirsize/install.sh                       weekly, Sunday 02:00
#   data/dirsize/install.sh --at 'Sat 03:30'      any systemd OnCalendar= spec
#   data/dirsize/install.sh --uninstall
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
repo=$(cd -- "$here/../.." && pwd)
python=${PYTHON:-/usr/bin/python3}
unit=alexandria-dirsize
unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
when='Sun *-*-* 02:00:00'

case ${1:-} in
    --uninstall)
        systemctl --user disable --now "$unit.timer" 2>/dev/null || true
        rm -f -- "$unit_dir/$unit.service" "$unit_dir/$unit.timer"
        systemctl --user daemon-reload
        echo "Removed the folder size timer. The last scan stays in ~/.cache/alexandria/dirsizes.db."
        exit 0
        ;;
    --at)
        when=${2:?--at needs an OnCalendar= spec, e.g. 'Sun 02:00'}
        ;;
    "") ;;
    *)
        echo "usage: $0 [--at SPEC | --uninstall]" >&2
        exit 2
        ;;
esac

systemd-analyze calendar "$when" >/dev/null || { echo "Not a valid OnCalendar= spec: $when" >&2; exit 1; }

mkdir -p -- "$unit_dir"

cat > "$unit_dir/$unit.service" <<UNIT
[Unit]
Description=Alexandria folder size scan

[Service]
Type=oneshot
Environment=PYTHONPATH=$repo
ExecStart=$python -m alexandria.dirsize scan
# stay out of the way of anything interactive
Nice=19
CPUSchedulingPolicy=idle
IOSchedulingClass=idle
UNIT

# Persistent: if the machine was off or asleep at that time, scan soon after
# it's next up instead of waiting another week.
cat > "$unit_dir/$unit.timer" <<TIMER
[Unit]
Description=Scan folder sizes for Alexandria

[Timer]
OnCalendar=$when
Persistent=true
RandomizedDelaySec=5min

[Install]
WantedBy=timers.target
TIMER

systemctl --user daemon-reload
systemctl --user enable --now "$unit.timer" >/dev/null
next=$(systemctl --user show "$unit.timer" -p NextElapseUSecRealtime --value)
echo "Folder sizes will be scanned at: $when (next: ${next:-unknown})."
echo "Scan now with: systemctl --user start $unit   (logs: journalctl --user -u $unit)"
