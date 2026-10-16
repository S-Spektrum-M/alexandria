#!/usr/bin/env bash
# Make Alexandria the system file chooser (xdg-desktop-portal FileChooser backend).
#   data/portal/install.sh              install for this user (asks for sudo once)
#   data/portal/install.sh --uninstall  go back to the desktop's own file chooser
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
repo=$(cd -- "$here/../.." && pwd)
python=${PYTHON:-/usr/bin/python3}
name=org.freedesktop.impl.portal.desktop.alexandria
iface=org.freedesktop.impl.portal.FileChooser

unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
dbus_dir=${XDG_DATA_HOME:-$HOME/.local/share}/dbus-1/services
conf_dir=${XDG_CONFIG_HOME:-$HOME/.config}/xdg-desktop-portal
portal_file=/usr/share/xdg-desktop-portal/portals/alexandria.portal

# xdg-desktop-portal uses the first <desktop>-portals.conf it finds for the
# entries of XDG_CURRENT_DESKTOP ("ubuntu:GNOME" -> ubuntu-, then gnome-), user
# config first. Override the one the system is actually using.
system_conf=
conf=
IFS=: read -ra desktops <<< "${XDG_CURRENT_DESKTOP:-}"
for d in "${desktops[@]}"; do
    d=${d,,}
    for dir in "$conf_dir" /etc/xdg/xdg-desktop-portal /usr/share/xdg-desktop-portal; do
        if [[ -f $dir/$d-portals.conf ]]; then
            conf=$conf_dir/$d-portals.conf
            [[ $dir != "$conf_dir" ]] && system_conf=$dir/$d-portals.conf
            break 2
        fi
    done
done
if [[ -z $conf ]]; then
    d=${desktops[0]:-}
    conf=$conf_dir/${d:+${d,,}-}portals.conf
fi
for dir in /etc/xdg/xdg-desktop-portal /usr/share/xdg-desktop-portal; do
    [[ -z $system_conf && -f $dir/$(basename -- "$conf") ]] && system_conf=$dir/$(basename -- "$conf")
done

restart() {
    systemctl --user daemon-reload
    # dbus-broker doesn't watch service dirs; without this the name isn't activatable.
    busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig >/dev/null || true
    systemctl --user restart xdg-desktop-portal.service
}

if [[ ${1:-} == --uninstall ]]; then
    systemctl --user stop alexandria-portal.service 2>/dev/null || true
    rm -f -- "$unit_dir/alexandria-portal.service" "$dbus_dir/$name.service"
    if [[ -f $conf ]]; then
        sed -i "/^$iface=alexandria$/d" "$conf"
        # Drop our copy if it's back to the system file, so system updates apply again.
        [[ -n $system_conf ]] && cmp -s -- "$conf" "$system_conf" && rm -f -- "$conf"
    fi
    [[ -f $portal_file ]] && sudo rm -f -- "$portal_file"
    restart
    echo "Removed. File dialogs use the desktop's chooser again."
    exit 0
fi

"$python" -c 'import gi' 2>/dev/null || { echo "$python can't import gi (PyGObject)" >&2; exit 1; }

mkdir -p -- "$unit_dir" "$dbus_dir" "$conf_dir"

cat > "$unit_dir/alexandria-portal.service" <<UNIT
[Unit]
Description=Portal service (Alexandria file chooser)
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=dbus
BusName=$name
Environment=PYTHONPATH=$repo
ExecStart=$python -m alexandria.portal
UNIT

cat > "$dbus_dir/$name.service" <<SVC
[D-BUS Service]
Name=$name
Exec=/usr/bin/env PYTHONPATH=$repo $python -m alexandria.portal
SystemdService=alexandria-portal.service
SVC

# Route only the FileChooser to us. A user config replaces the system one for
# this desktop, so start from the system file to keep its other preferences.
if [[ ! -f $conf ]]; then
    if [[ -n $system_conf ]]; then
        cp -- "$system_conf" "$conf"
    else
        printf '[preferred]\ndefault=gnome;gtk;\n' > "$conf"
    fi
fi
sed -i "/^$iface=/d" "$conf"
grep -q '^\[preferred\]' "$conf" || printf '[preferred]\n' >> "$conf"
sed -i "/^\[preferred\]/a $iface=alexandria" "$conf"

if ! cmp -s -- "$here/alexandria.portal" "$portal_file"; then
    echo "Installing $portal_file (needs sudo)…"
    sudo install -Dm644 -- "$here/alexandria.portal" "$portal_file"
fi

restart
echo "Done. Routing in $conf:"
sed 's/^/  /' -- "$conf"
