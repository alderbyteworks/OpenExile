#!/usr/bin/env bash
# Check what OpenExile needs on this machine. Prints one line per dependency and the apt package that
# provides it (Ubuntu/Debian names; other distributions use similar ones). Exit status 1 when a required
# dependency is missing, 0 otherwise. Optional ones only reduce features.
#   packaging/check-deps.sh
set -u
missing_required=0

ok()   { printf '  \033[32mOK\033[0m       %-30s %s\n' "$1" "$2"; }
miss() { printf '  \033[31mMISSING\033[0m  %-30s apt: %s\n' "$1" "$2"; }
warn() { printf '  \033[33moptional\033[0m %-30s apt: %s  (%s)\n' "$1" "$2" "$3"; }

py() { python3 -c "$1" >/dev/null 2>&1; }

need_py() { if py "$2"; then ok "$1" "python"; else miss "$1" "$3"; missing_required=1; fi; }
want_py() { if py "$2"; then ok "$1" "python"; else warn "$1" "$3" "$4"; fi; }
want_cmd() { if command -v "$1" >/dev/null 2>&1; then ok "$1" "$(command -v "$1")"; else warn "$1" "$2" "$3"; fi; }

echo "Required"
if command -v python3 >/dev/null 2>&1 && py 'import sys; assert sys.version_info >= (3, 10)'; then
  ok "python3 >= 3.10" "$(python3 --version 2>&1)"
else
  miss "python3 >= 3.10" "python3"; missing_required=1
fi
need_py "PyGObject + GTK 4" "import gi; gi.require_version('Gtk','4.0'); from gi.repository import Gtk" "python3-gi gir1.2-gtk-4.0"
need_py "pycairo" "import cairo" "python3-cairo"
need_py "GI cairo bridge" "import gi; gi.require_foreign('cairo')" "python3-gi-cairo"
need_py "NumPy" "import numpy" "python3-numpy"
need_py "Pillow" "import PIL" "python3-pil"
need_py "sqlite3" "import sqlite3" "libpython3-stdlib"

echo "Game integration (optional)"
want_py "GTK 3 + GtkLayerShell" "import gi; gi.require_version('Gtk','3.0'); gi.require_version('GtkLayerShell','0.1'); from gi.repository import GtkLayerShell" "gir1.2-gtklayershell-0.1 gir1.2-gtk-3.0" "wheel above the game on Wayland"
want_py "python-xlib" "import Xlib" "python3-xlib" "global shortcuts on X11 / Gamescope"
want_cmd xdotool xdotool "focus return and key sending on X11"
want_cmd gapplication libglib2.0-bin "game-session.py and desktop shortcut commands"

echo "Clipboard, capture and OCR (optional)"
if command -v wl-copy >/dev/null 2>&1 || command -v xclip >/dev/null 2>&1 || command -v xsel >/dev/null 2>&1; then
  ok "clipboard tool" "$(command -v wl-copy || command -v xclip || command -v xsel)"
else
  warn "clipboard tool" "wl-clipboard xclip" "item copy bridge to the game session"
fi
want_cmd tesseract "tesseract-ocr tesseract-ocr-eng" "screen scans (Ritual, Well of Souls, Revealed Mods)"
want_py "OpenCV" "import cv2" "python3-opencv" "template matching in scans"

echo "Extras (optional)"
want_cmd git git "Path of Building engine download"
want_cmd luajit luajit "Path of Building calculations"
want_cmd secret-tool libsecret-tools "store tokens in the desktop keyring instead of a 0600 file"

if [ "$missing_required" -ne 0 ]; then
  echo
  . /etc/os-release
  case " ${ID:-} ${ID_LIKE:-} " in
    *" debian "*|*" ubuntu "*) echo "sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-4.0 python3-cairo python3-numpy python3-pil" ;;
    *" fedora "*|*" rhel "*) echo "sudo dnf install python3 python3-gobject gtk4 python3-cairo python3-numpy python3-pillow" ;;
    *" arch "*) echo "sudo pacman -S --needed python python-gobject gtk4 python-cairo python-numpy python-pillow" ;;
    *" suse "*|*" opensuse-"*) echo "sudo zypper install python3 python3-gobject python3-gobject-cairo typelib-1_0-Gtk-4_0 python3-cairo python3-numpy python3-Pillow" ;;
  esac
  echo "Install required dependencies, then run this script again."
  exit 1
fi
echo; echo "All required dependencies are present."
