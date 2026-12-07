#!/usr/bin/env bash
# User-local install of OpenExile (no root). Installs the desktop entry, icon, a launcher in
# ~/.local/bin and the game-session systemd user unit. User data in ~/.config, ~/.local/share and
# ~/.cache/poe2-multitool is never touched, not even by --uninstall.
#
#   packaging/install.sh                 run from this checkout in place (updates = git pull)
#   packaging/install.sh --copy          copy the app to ~/.local/opt/poe2-multitool first
#   packaging/install.sh --enable-service   also enable + start the game-session companion
#   packaging/install.sh --uninstall     remove what this script installed
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
app_id="local.poe2.Multitool"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
bin_dir="$HOME/.local/bin"
opt_dir="$HOME/.local/opt/poe2-multitool"
desktop_file="$data_home/applications/$app_id.desktop"
icon_file="$data_home/icons/hicolor/scalable/apps/$app_id.svg"
unit_file="$config_home/systemd/user/poe2-multitool.service"
launcher="$bin_dir/poe2-multitool"

copy=0; enable_service=0; uninstall=0
for arg in "$@"; do
  case "$arg" in
    --copy) copy=1 ;;
    --enable-service) enable_service=1 ;;
    --uninstall) uninstall=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

refresh_caches() {
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q "$data_home/applications" || true
  command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "$data_home/icons/hicolor" || true
}

if [ "$uninstall" -eq 1 ]; then
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now poe2-multitool.service 2>/dev/null || true
  fi
  rm -f "$desktop_file" "$icon_file" "$unit_file" "$launcher"
  command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload 2>/dev/null || true
  refresh_caches
  echo "Removed the desktop entry, icon, launcher and service. Your settings and data were kept."
  [ -d "$opt_dir" ] && echo "The copied app is still in $opt_dir; delete it by hand if you no longer need it."
  exit 0
fi

echo "Checking dependencies…"
if ! "$here/packaging/check-deps.sh"; then
  echo "Install the missing packages first (see above)." >&2
  exit 1
fi

python_bin="$(python3 -c 'import sys; print(sys.executable)')"
install_dir="$here"
if [ "$copy" -eq 1 ]; then
  mkdir -p "$opt_dir"
  # keep previous copy until the new one is complete (rollback on failure)
  staging="$(mktemp -d "$opt_dir.staging.XXXX")"
  python3 "$here/packaging/release.py" "$staging"
  if [ -d "$opt_dir" ]; then mv "$opt_dir" "$opt_dir.previous"; fi
  mv "$staging" "$opt_dir"
  rm -rf "$opt_dir.previous"
  install_dir="$opt_dir"
fi
chmod +x "$install_dir/multitool.py" "$install_dir/game-session.py" 2>/dev/null || true

mkdir -p "$(dirname "$desktop_file")" "$(dirname "$icon_file")" "$(dirname "$unit_file")" "$bin_dir"
sed -e "s|@INSTALL_DIR@|$install_dir|g" -e "s|@PYTHON@|$python_bin|g" "$install_dir/packaging/$app_id.desktop" > "$desktop_file"
cp "$install_dir/packaging/$app_id.svg" "$icon_file"
sed -e "s|@INSTALL_DIR@|$install_dir|g" -e "s|@PYTHON@|$python_bin|g" "$install_dir/packaging/poe2-multitool.service" > "$unit_file"
cat > "$launcher" <<LAUNCH
#!/usr/bin/env bash
exec "$python_bin" "$install_dir/multitool.py" "\$@"
LAUNCH
chmod +x "$launcher"
refresh_caches

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload 2>/dev/null || true
  if [ "$enable_service" -eq 1 ]; then
    systemctl --user enable --now poe2-multitool.service
    echo "Game-session companion enabled."
  fi
fi

echo
echo "Installed OpenExile from $install_dir"
echo "  menu entry : $desktop_file"
echo "  launcher   : $launcher"
echo "  service    : $unit_file (enable with: systemctl --user enable --now poe2-multitool.service)"
case ":$PATH:" in *":$bin_dir:"*) ;; *) echo "  note: $bin_dir is not on PATH" ;; esac
