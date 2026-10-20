#!/usr/bin/env bash
# Make Alexandria the GNOME Shell Search Provider for file searches.
#   data/searchprovider/install.sh              install for this user
#   data/searchprovider/install.sh --uninstall  remove Alexandria search provider
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
repo=$(cd -- "$here/../.." && pwd)
python=${PYTHON:-/usr/bin/python3}
name=dev.alexandria.SearchProvider
unit=alexandria-searchprovider.service
desktop_id=dev.alexandria.Alexandria.desktop

unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
dbus_dir=${XDG_DATA_HOME:-$HOME/.local/share}/dbus-1/services
app_dir=${XDG_DATA_HOME:-$HOME/.local/share}/applications
# GNOME Shell only reads providers from the system data dirs, never ~/.local/share
provider_dir=/usr/local/share/gnome-shell/search-providers

# Make GNOME Shell rescan its search providers (it only does so at startup or
# when one of these settings changes)
rescan() {
    command -v gsettings >/dev/null 2>&1 || return 0
    gsettings set org.gnome.desktop.search-providers disable-external true
    gsettings set org.gnome.desktop.search-providers disable-external false
}

reload() {
    systemctl --user daemon-reload
    busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig >/dev/null || true
}

owner() {
    busctl --user status "$name" 2>/dev/null | sed -n 's/^CommandLine=//p'
}

if [[ ${1:-} == --uninstall ]]; then
    systemctl --user disable --now "$unit" 2>/dev/null || true
    rm -f -- "$unit_dir/$unit" "$dbus_dir/$name.service"
    sudo rm -f -- "$provider_dir/$name.ini" 2>/dev/null || true
    reload
    rescan
    # Re-enable Nautilus search provider if disabled
    if command -v gsettings >/dev/null 2>&1; then
        current_disabled=$(gsettings get org.gnome.desktop.search-providers disabled 2>/dev/null || echo "@as []")
        if [[ $current_disabled == *"org.gnome.Nautilus.desktop"* ]]; then
            python3 -c "
import ast, subprocess
raw = '''$current_disabled'''
items = ast.literal_eval(raw.replace('@as ', ''))
if 'org.gnome.Nautilus.desktop' in items:
    items.remove('org.gnome.Nautilus.desktop')
subprocess.run(['gsettings', 'set', 'org.gnome.desktop.search-providers', 'disabled', str(items)])
" 2>/dev/null || true
        fi
    fi
    rescan
    echo "Removed Alexandria search provider."
    exit 0
fi

"$python" -c 'import gi' 2>/dev/null || { echo "$python can't import gi (PyGObject)" >&2; exit 1; }

mkdir -p -- "$unit_dir" "$dbus_dir" "$app_dir"

# Systemd user unit
cat > "$unit_dir/$unit" <<UNIT
[Unit]
Description=Alexandria GNOME Shell Search Provider (org.gnome.Shell.SearchProvider2)
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Environment=PYTHONPATH=$repo
ExecStart=$python -m alexandria.searchprovider
KillMode=process
Restart=on-failure

[Install]
WantedBy=graphical-session.target
UNIT

# D-Bus service activation
cat > "$dbus_dir/$name.service" <<SVC
[D-BUS Service]
Name=$name
Exec=/usr/bin/env PYTHONPATH=$repo $python -m alexandria.searchprovider
SystemdService=$unit
SVC

# Desktop file
sed -e "s|@REPO@|$repo|g" -e "s|@PYTHON@|$python|g" \
    -- "$repo/data/dev.alexandria.Alexandria.desktop" > "$app_dir/$desktop_id"

# GNOME Shell Search Provider ini
sudo install -Dm644 /dev/stdin "$provider_dir/$name.ini" <<INI
[Shell Search Provider]
DesktopId=$desktop_id
BusName=$name
ObjectPath=/dev/alexandria/SearchProvider
Version=2
INI

# Configure GNOME desktop search providers
if command -v gsettings >/dev/null 2>&1; then
    # Disable Nautilus search provider to avoid redundant results
    current_disabled=$(gsettings get org.gnome.desktop.search-providers disabled 2>/dev/null || echo "@as []")
    if [[ $current_disabled != *"org.gnome.Nautilus.desktop"* ]]; then
        python3 -c "
import ast, subprocess
raw = '''$current_disabled'''
items = ast.literal_eval(raw.replace('@as ', '')) if raw.strip() else []
if 'org.gnome.Nautilus.desktop' not in items:
    items.append('org.gnome.Nautilus.desktop')
subprocess.run(['gsettings', 'set', 'org.gnome.desktop.search-providers', 'disabled', str(items)])
" 2>/dev/null || true
    fi

    # Add Alexandria to search provider sort-order
    sort_order=$(gsettings get org.gnome.desktop.search-providers sort-order 2>/dev/null || echo "@as []")
    if [[ $sort_order != *"$desktop_id"* ]]; then
        python3 -c "
import ast, subprocess
raw = '''$sort_order'''
items = ast.literal_eval(raw.replace('@as ', '')) if raw.strip() else []
if '$desktop_id' not in items:
    items.append('$desktop_id')
subprocess.run(['gsettings', 'set', 'org.gnome.desktop.search-providers', 'sort-order', str(items)])
" 2>/dev/null || true
    fi
fi

reload
rescan
systemctl --user enable "$unit" >/dev/null
systemctl --user restart "$unit"

for _ in 1 2 3 4 5 6 7 8 9 10; do
    [[ $(owner) == *alexandria.searchprovider* ]] && break
    sleep 0.2
done
current=$(owner)
if [[ $current == *alexandria.searchprovider* ]]; then
    echo "Done. Alexandria search provider is active ($name)."
else
    echo "Installed. Service registered at $name."
fi
