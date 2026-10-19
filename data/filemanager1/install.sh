#!/usr/bin/env bash
# Make Alexandria the org.freedesktop.FileManager1 service ("Show in folder").
#   data/filemanager1/install.sh              install for this user
#   data/filemanager1/install.sh --uninstall  hand "Show in folder" back to Nautilus
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
repo=$(cd -- "$here/../.." && pwd)
python=${PYTHON:-/usr/bin/python3}
name=org.freedesktop.FileManager1
unit=alexandria-filemanager1.service

unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
dbus_dir=${XDG_DATA_HOME:-$HOME/.local/share}/dbus-1/services
app_dir=${XDG_DATA_HOME:-$HOME/.local/share}/applications

reload() {
    systemctl --user daemon-reload
    # dbus-broker doesn't watch service dirs; without this the name isn't activatable.
    busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig >/dev/null || true
}

owner() {
    busctl --user status "$name" 2>/dev/null | sed -n 's/^CommandLine=//p'
}

if [[ ${1:-} == --uninstall ]]; then
    systemctl --user disable --now "$unit" 2>/dev/null || true
    rm -f -- "$unit_dir/$unit" "$dbus_dir/$name.service"
    reload
    echo "Removed. \"Show in folder\" goes to Nautilus again (started on demand)."
    exit 0
fi

"$python" -c 'import gi' 2>/dev/null || { echo "$python can't import gi (PyGObject)" >&2; exit 1; }

mkdir -p -- "$unit_dir" "$dbus_dir" "$app_dir"

# Started with the session so we own the name before Nautilus can. Type=simple,
# not dbus: if Nautilus got there first we wait in the queue instead of timing out.
# KillMode=process: windows we launched outlive a restart of the service.
cat > "$unit_dir/$unit" <<UNIT
[Unit]
Description=Alexandria as the file manager for "Show in folder" (org.freedesktop.FileManager1)
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Environment=PYTHONPATH=$repo
ExecStart=$python -m alexandria.filemanager1
KillMode=process
Restart=on-failure

[Install]
WantedBy=graphical-session.target
UNIT

# Same file name as Nautilus's in /usr/share/dbus-1/services. The bus reads
# ~/.local/share first and ignores later files for a name it already has.
cat > "$dbus_dir/$name.service" <<SVC
[D-BUS Service]
Name=$name
Exec=/usr/bin/env PYTHONPATH=$repo $python -m alexandria.filemanager1
SystemdService=$unit
SVC

# Windows we open are matched to this by app id (name, icon in the dash).
sed -e "s|@REPO@|$repo|g" -e "s|@PYTHON@|$python|g" \
    -- "$repo/data/dev.alexandria.Alexandria.desktop" > "$app_dir/dev.alexandria.Alexandria.desktop"

reload
systemctl --user enable "$unit" >/dev/null
systemctl --user restart "$unit"

for _ in 1 2 3 4 5 6 7 8 9 10; do
    [[ $(owner) == *alexandria.filemanager1* ]] && break
    sleep 0.2
done
current=$(owner)
if [[ $current == *alexandria.filemanager1* ]]; then
    echo "Done. Alexandria owns $name."
else
    echo "Installed, but $name is held by: ${current:-nobody}"
    echo "Alexandria is queued and takes over when that exits (for Nautilus: nautilus -q)."
fi
