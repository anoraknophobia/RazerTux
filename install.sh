#!/usr/bin/env bash
# RazerTux installer – not an official Razer product; not affiliated with Razer Inc.
#
#   ./install.sh               install or update
#   ./install.sh --uninstall   remove RazerTux (your settings in ~/.config/razertux stay)
#   ./install.sh --preview     only show what the installer looks like, change nothing
#   ./install.sh --help
#
#   Without a download first (newest release; add "-s -- --uninstall" to bash to remove):
#   curl -fsSL https://raw.githubusercontent.com/anoraknophobia/RazerTux/main/install.sh | bash
#
# Run it as your normal user from the unpacked source folder; it asks for your password
# (sudo) for the system-wide steps.
#
# Arch Linux and derivatives (CachyOS, EndeavourOS, Manjaro …): builds and installs the
# pacman package from packaging/PKGBUILD.
# Other distributions (Debian, Ubuntu, Linux Mint, Fedora, openSUSE …): installs the
# dependencies with the distribution's package manager, RazerTux itself into /opt/razertux
# and the same system files the Arch package has. Files outside /opt/razertux are listed in
# /opt/razertux/installed-files, which --uninstall uses.
#
# What the commands print goes to a log file in $TMPDIR; it is shown and kept when a step fails.
set -euo pipefail

# -- curl | bash ----------------------------------------------------------------------------
# Without a source folder next to the script (piped from curl), download the newest release
# (or RAZERTUX_VERSION, e.g. 0.8.1) into a temporary folder and run its install.sh there,
# reading answers from the terminal instead of the pipe. This if-block is one command: bash
# has read all of it before it runs, so nothing after it is read from the pipe.
if [ ! -f "$(dirname -- "${BASH_SOURCE[0]:-/nonexistent/x}")/packaging/PKGBUILD" ]; then
  # Take the rest of the script off the pipe, or curl complains at the end ("(23) Failure
  # writing output") when the pipe was too small for all of it.
  case "$-" in *s*) [ -t 0 ] || cat >/dev/null ;; esac
  RAZERTUX_REPO="${RAZERTUX_REPO:-https://github.com/anoraknophobia/RazerTux}"
  command -v curl >/dev/null && command -v tar >/dev/null \
    || { echo ":: error: curl and tar are needed to download RazerTux" >&2; exit 1; }
  ver="${RAZERTUX_VERSION:-}"
  if [ -z "$ver" ]; then
    ver="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$RAZERTUX_REPO/releases/latest")" \
      || { echo ":: error: could not look up the newest RazerTux release" >&2; exit 1; }
    ver="${ver##*/tag/}"
  fi
  ver="${ver#v}"
  [[ "$ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || { echo ":: error: unexpected RazerTux version '$ver'" >&2; exit 1; }
  tmp="$(mktemp -d)"
  trap 'rm -rf -- "$tmp"' EXIT
  printf '\033[1;32m::\033[0m Downloading RazerTux %s\n' "$ver"
  curl -fsSL "$RAZERTUX_REPO/archive/refs/tags/v$ver.tar.gz" | tar -xz -C "$tmp" --strip-components=1 \
    || { echo ":: error: could not download RazerTux $ver" >&2; exit 1; }
  rc=0
  if (: </dev/tty) 2>/dev/null; then
    bash "$tmp/install.sh" "$@" </dev/tty || rc=$?
  else
    bash "$tmp/install.sh" "$@" || rc=$?
  fi
  exit "$rc"
fi

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$SRC/packaging"
OPT=/opt/razertux
MANIFEST="$OPT/installed-files"
COMMANDS=(razertux razertuxd razertux-gui razertux-record)
WORK=""      # temporary folder of the generic install (removed on exit)
LOG=""       # output of the hidden commands (removed on exit unless KEEP_LOG is set)
KEEP_LOG=""
HIDE=1       # empty: show the output of the commands (sudo has to ask for the password there)
SPINNER=""   # process ids of the background helpers
KEEPALIVE=""

cleanup() {
  spin_stop
  if [ -n "$KEEPALIVE" ]; then kill "$KEEPALIVE" 2>/dev/null || true; fi
  if [ -n "$WORK" ]; then sudo rm -rf -- "$WORK"; fi
  if [ -n "$LOG" ] && [ -z "$KEEP_LOG" ]; then rm -f -- "$LOG"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# -- look -----------------------------------------------------------------------------------
# Colors, box characters and the spinner only in a terminal that can show them; otherwise
# (pipe, NO_COLOR, TERM=dumb, no UTF-8) plain ASCII text.
COLS=80
FANCY=""
GREEN="" DIM="" BOLD="" YELLOW="" RED="" RESET=""
OK="ok" DOT="-" BANG="!" CROSS="error:" ARROW="->" FRAMES=()
BOX=(+ - + '|' + +)  # top left, horizontal, top right, vertical, bottom left, bottom right

setup_look() {
  local probe='─' size
  [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-dumb}" != dumb ] && [ "${#probe}" -eq 1 ] || return 0
  FANCY=1
  size="$( (stty size </dev/tty) 2>/dev/null || true)"
  size="${size#* }"
  if [[ "$size" =~ ^[0-9]+$ ]] && [ "$size" -gt 0 ]; then COLS="$size"; fi
  if [ "$COLS" -lt 40 ]; then COLS=40; fi
  case "${COLORTERM:-}:$TERM" in  # the accent color of the GUI, #44D62C
    truecolor:*|24bit:*) GREEN=$'\033[38;2;68;214;44m' ;;
    *256color*)          GREEN=$'\033[38;5;76m' ;;
    *)                   GREEN=$'\033[1;32m' ;;
  esac
  DIM=$'\033[2m' BOLD=$'\033[1m' YELLOW=$'\033[33m' RED=$'\033[1;31m' RESET=$'\033[0m'
  BOX=(┌ ─ ┐ │ └ ┘)
  ARROW="→" DOT="·"
  if [ "$TERM" = linux ]; then  # the text console's font has no check mark or braille
    FRAMES=('|' / - '\')
  else
    OK="✓" CROSS="✗" FRAMES=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏)
  fi
}

# Width of the boxes between their borders.
inner_width() { if [ "$COLS" -ge 70 ]; then echo 64; else echo $((COLS - 4)); fi; }

repeat() { local out="" i; for ((i = 0; i < $2; i++)); do out+="$1"; done; printf '%s' "$out"; }

# Text cut or filled to a width (printf would count bytes, not characters).
pad() { local t="${1:0:$2}"; printf '%s%s' "$t" "$(repeat ' ' $(($2 - ${#t})))"; }

# SYMBOL COLOR WIDTH TEXT: a line with a symbol in front, wrapped at the terminal width.
line() {
  local lead line="" word words
  local max=$((COLS - 7 - $3))
  lead="      $2$(pad "$1" "$3")$RESET"
  read -ra words <<<"$4"
  for word in "${words[@]}"; do
    if [ -n "$line" ] && [ $((${#line} + 1 + ${#word})) -gt "$max" ]; then
      printf '%s%s\n' "$lead" "$line"
      lead="      $(repeat ' ' "$3")"
      line="$word"
    else
      line="${line:+$line }$word"
    fi
  done
  printf '%s%s\n' "$lead" "$line"
}

ok()   { line "$OK" "$GREEN" $((${#OK} + 1)) "$*"; }
info() { line "$DOT" "$DIM" 2 "$*"; }
warn() { line "$BANG" "$YELLOW" 2 "$*" >&2; }
die()  { spin_stop; printf '\n' >&2; line "$CROSS" "$RED" $((${#CROSS} + 1)) "$*" >&2; printf '\n' >&2; exit 1; }

STEP=0 STEPS=0
step() { STEP=$((STEP + 1)); printf '\n  %s[%s/%s]%s %s%s%s\n' "$GREEN" "$STEP" "$STEPS" "$RESET" "$BOLD" "$*" "$RESET"; }

banner() {
  local sub="$1 $DOT unofficial, not affiliated with Razer Inc." row
  printf '\n'
  if [ -n "$FANCY" ] && [ "$COLS" -ge 70 ]; then
    while IFS= read -r row; do printf '  %s%s%s\n' "$GREEN" "$row" "$RESET"; done <<'EOF'
██████╗  █████╗ ███████╗███████╗██████╗ ████████╗██╗   ██╗██╗  ██╗
██╔══██╗██╔══██╗╚══███╔╝██╔════╝██╔══██╗╚══██╔══╝██║   ██║╚██╗██╔╝
██████╔╝███████║  ███╔╝ █████╗  ██████╔╝   ██║   ██║   ██║ ╚███╔╝
██╔══██╗██╔══██║ ███╔╝  ██╔══╝  ██╔══██╗   ██║   ██║   ██║ ██╔██╗
██║  ██║██║  ██║███████╗███████╗██║  ██║   ██║   ╚██████╔╝██╔╝ ██╗
╚═╝  ╚═╝╚═╝  ╚═╝╚══════╝╚══════╝╚═╝  ╚═╝   ╚═╝    ╚═════╝ ╚═╝  ╚═╝
EOF
    printf '  %s%s%s\n' "$DIM" "$sub" "$RESET"
  else
    printf '  %s%sRazerTux%s %s%s%s\n' "$GREEN" "$BOLD" "$RESET" "$DIM" "$1" "$RESET"
    printf '  %snot affiliated with Razer Inc.%s\n' "$DIM" "$RESET"
  fi
  printf '\n'
}

# LABEL VALUE LABEL VALUE …: a box with two entries per row (one in a narrow terminal).
card() {
  local title="$1" inner half v
  shift
  inner="$(inner_width)"
  v="$DIM${BOX[3]}$RESET"
  printf '  %s%s%s %s %s%s%s\n' "$DIM" "${BOX[0]}" "${BOX[1]}" "$title" \
    "$(repeat "${BOX[1]}" $((inner - ${#title} - 3)))" "${BOX[2]}" "$RESET"
  if [ "$inner" -ge 60 ]; then
    half=$(((inner - 2) / 2))
    while [ $# -ge 4 ]; do
      printf '  %s  %s%s%s%s%s%s%s%s\n' "$v" "$DIM" "$(pad "$1" 9)" "$RESET" "$(pad "$2" $((half - 10))) " \
        "$DIM" "$(pad "$3" 9)" "$RESET" "$(pad "$4" $((inner - 2 - half - 9)))$v"
      shift 4
    done
  fi
  while [ $# -ge 2 ]; do
    printf '  %s  %s%s%s%s%s\n' "$v" "$DIM" "$(pad "$1" 9)" "$RESET" "$(pad "$2" $((inner - 11)))" "$v"
    shift 2
  done
  printf '  %s%s%s%s%s\n' "$DIM" "${BOX[4]}" "$(repeat "${BOX[1]}" "$inner")" "${BOX[5]}" "$RESET"
}

# The closing box: a headline and one more line.
final_box() {
  local inner v
  inner="$(inner_width)"
  v="$GREEN${BOX[3]}$RESET"
  printf '\n  %s%s%s%s%s\n' "$GREEN" "${BOX[0]}" "$(repeat "${BOX[1]}" "$inner")" "${BOX[2]}" "$RESET"
  printf '  %s  %s%s%s%s\n' "$v" "$GREEN$BOLD" "$(pad "$OK $1" $((inner - 2)))" "$RESET" "$v"
  printf '  %s  %s%s\n' "$v" "$(pad "$2" $((inner - 2)))" "$v"
  printf '  %s%s%s%s%s\n\n' "$GREEN" "${BOX[4]}" "$(repeat "${BOX[1]}" "$inner")" "${BOX[5]}" "$RESET"
}

# The spinner runs in the background and the command in the foreground, so Ctrl+C reaches
# the command and not only this script.
spin_start() {
  [ -n "$FANCY" ] && [ -n "$HIDE" ] || return 0
  printf '\033[?25l'
  (
    trap - EXIT INT TERM
    text="$1" i=0 start=$SECONDS
    while kill -0 $$ 2>/dev/null; do
      time=" $((SECONDS - start))s"
      printf '\r      %s%s%s %s%s%s%s\033[K' "$GREEN" "${FRAMES[i++ % ${#FRAMES[@]}]}" "$RESET" \
        "${text:0:$((COLS - 9 - ${#time}))}" "$DIM" "$time" "$RESET"
      sleep 0.1
    done
  ) &
  SPINNER=$!
}

spin_stop() {
  [ -n "$SPINNER" ] || return 0
  kill "$SPINNER" 2>/dev/null || true
  wait "$SPINNER" 2>/dev/null || true
  SPINNER=""
  printf '\r\033[K\033[?25h'
}

# RUNNING-TEXT DONE-TEXT COMMAND…: run a command with its output in the log. Do not call it
# in a condition (if, ||): that would switch off "set -e" inside the command.
run() {
  local running="$1" finished="$2" rc=0
  shift 2
  if [ -z "$HIDE" ]; then
    info "$running"
    set +e; ( set -e; "$@" ); rc=$?; set -e
    [ "$rc" -eq 0 ] || die "$running: failed (see the messages above)"
  else
    printf '\n$ %s\n' "$*" >>"$LOG"
    spin_start "$running"
    set +e; ( set -e; "$@" ) >>"$LOG" 2>&1 </dev/null; rc=$?; set -e
    spin_stop
    [ "$rc" -eq 0 ] || show_failure "$running"
  fi
  ok "$finished"
}

show_failure() {
  local row
  KEEP_LOG=1
  {
    line "$CROSS" "$RED" $((${#CROSS} + 1)) "$1: failed. The last messages were:"
    printf '\n'
    tr '\r' '\n' <"$LOG" | sed 's/\x1b\[[0-9;?]*[A-Za-z]//g' | grep -v '^[[:space:]]*$' | tail -n 15 \
      | while IFS= read -r row; do printf '      %s%s%s\n' "$DIM" "${row:0:$((COLS - 7))}" "$RESET"; done
    printf '\n      Full log: %s\n\n' "$LOG"
  } >&2
  exit 1
}

# Ask for the password once, before the spinner hides the prompt, and keep it valid.
prepare_sudo() {
  LOG="$(mktemp "${TMPDIR:-/tmp}/razertux-install-XXXXXX.log")"
  if ! command -v sudo >/dev/null; then HIDE=""; return 0; fi
  if ! sudo -n true 2>/dev/null; then
    printf '\n'
    info "sudo asks for your password once, for the system-wide steps."
    sudo -v || die "sudo did not work – RazerTux cannot be installed or removed without it"
    # a sudo that does not remember the password has to be able to ask again
    if ! sudo -n true 2>/dev/null; then HIDE=""; return 0; fi
  fi
  (
    trap - EXIT INT TERM
    while kill -0 $$ 2>/dev/null; do sudo -n -v; sleep 50; done
  ) >/dev/null 2>&1 </dev/null &
  KEEPALIVE=$!
}

usage() { sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# -- system files (generic install) ---------------------------------------------------------
# source file in packaging/ | destination | mode. Keep in sync with package() in PKGBUILD
# (tests/test_packaging.py checks that).
generic_files() {
  cat <<EOF
70-razertux.rules|/etc/udev/rules.d/70-razertux.rules|644
razertuxd.service|/etc/systemd/user/razertuxd.service|644
io.github.razertux.service|/usr/local/share/dbus-1/services/io.github.razertux.service|644
razertux-record-helper|/usr/lib/razertux/razertux-record-helper|755
io.github.razertux.record.policy|/usr/share/polkit-1/actions/io.github.razertux.record.policy|644
razertux.desktop|/usr/local/share/applications/razertux.desktop|644
razertux-tray.desktop|/etc/xdg/autostart/razertux-tray.desktop|644
razertux.svg|/usr/local/share/icons/hicolor/scalable/apps/razertux.svg|644
EOF
}

# The packaging files name /usr/bin/...; the generic install runs everything from /opt.
adapt() {
  case "$1" in
    razertux-record-helper)
      printf '#!/bin/sh\n# Root-owned wrapper for pkexec: isolated mode (-I) keeps cwd and PYTHON* variables off sys.path.\nexec %s/bin/python3 -I -m razertux.recorder.helper "$@"\n' "$OPT" ;;
    *.service)
      sed "s#/usr/bin/razertuxd#$OPT/bin/razertuxd#" "$PKG/$1" ;;
    *.desktop)
      sed "s#^Exec=razertux-gui#Exec=$OPT/bin/razertux-gui#" "$PKG/$1" ;;
    *)
      cat "$PKG/$1" ;;
  esac
}

# -- distribution ---------------------------------------------------------------------------
distro_family() {
  if [ -n "${RAZERTUX_FAMILY:-}" ]; then echo "$RAZERTUX_FAMILY"; return; fi  # for tests
  local ids=""
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    ids="$(. /etc/os-release; echo "${ID:-} ${ID_LIKE:-}")"
  fi
  case " $ids " in
    *" arch "*|*" archlinux "*) echo arch ;;
    *" debian "*|*" ubuntu "*) echo apt ;;
    *" fedora "*|*" rhel "*|*" centos "*) echo dnf ;;
    *suse*) echo zypper ;;
    *) echo other ;;
  esac
}

distro_name() {
  # shellcheck disable=SC1091
  if [ -r /etc/os-release ]; then (. /etc/os-release; echo "${PRETTY_NAME:-${NAME:-Linux}}"); else uname -sr; fi
}

new_version() { sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$SRC/razertux/__init__.py"; }

# The installed version, or nothing.
old_version() {
  local v="" d
  if [ "$1" = arch ]; then
    v="$(pacman -Q razertux 2>/dev/null || true)"
    v="${v#* }"
    v="${v%-*}"
  else
    for d in "$OPT"/lib/python3*/site-packages/razertux-*.dist-info; do
      if [ -d "$d" ]; then v="${d##*/razertux-}"; v="${v%.dist-info}"; fi
    done
  fi
  echo "$v"
}

system_card() {  # FAMILY VERSION-TEXT
  local session="${XDG_SESSION_TYPE:-unknown}" method
  case "$1" in arch) method="pacman package" ;; other) method="/opt/razertux" ;; *) method="$1 + /opt" ;; esac
  card System Distro "$(distro_name)" Session "$session${XDG_CURRENT_DESKTOP:+ / $XDG_CURRENT_DESKTOP}" \
    Version "$2" Method "$method"
}

# One package at a time, so a name missing on this release does not stop the others;
# what is missing comes from PyPI later (Python modules) or is reported.
install_each() {
  local family="$1" p n=0 total rc missing=()
  shift
  total=$#
  for p in "$@"; do
    n=$((n + 1))
    printf '\n$ install %s\n' "$p" >>"$LOG"
    rc=0
    spin_start "$p ($n/$total)"
    case "$family" in
      apt)    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$p" ;;
      dnf)    sudo dnf install -y -q "$p" ;;
      zypper) sudo zypper --non-interactive --quiet install "$p" ;;
    esac >>"$LOG" 2>&1 </dev/null || rc=$?
    spin_stop
    [ "$rc" -eq 0 ] || missing+=("$p")
  done
  ok "$((total - ${#missing[@]})) of $total packages ready"
  if [ "${#missing[@]}" -gt 0 ]; then info "not available here, skipped: ${missing[*]}"; fi
}

install_dependencies() {
  local family="$1"
  case "$family" in
    apt)
      run "Updating the package lists" "Package lists updated" sudo apt-get update -q
      install_each apt python3 python3-venv python3-pip python3-evdev python3-pyudev \
        python3-dbus-fast python3-pyside6.qtwidgets python3-pyside6.qtsvg python3-pyside6.qtnetwork \
        polkitd pkexec policykit-1 \
        libxcb-cursor0 libegl1 libgl1 libxkbcommon-x11-0 libfontconfig1 libdbus-1-3 libgssapi-krb5-2 ;;
    dnf)
      install_each dnf python3 python3-pip python3-evdev python3-pyudev python3-dbus-fast \
        python3-pyside6 polkit xcb-util-cursor ;;
    zypper)
      install_each zypper python3 python3-pip python3-evdev python3-pyudev python3-dbus-fast \
        python3-pyside6 polkit libxcb-cursor0 ;;
    other)
      warn "Unknown distribution: please install Python >= 3.11, python3-venv, polkit and (if available as packages) python-evdev, pyudev, dbus-fast and PySide6 yourself." ;;
  esac
}

check_python() {
  command -v python3 >/dev/null || die "python3 not found – please install Python 3.11 or newer"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || die "Python $(python3 -c 'import platform; print(platform.python_version())') is too old; RazerTux needs 3.11 or newer"
  python3 -c 'import venv, ensurepip' 2>/dev/null \
    || die "python3 cannot create virtual environments (install python3-venv / python3-pip)"
}

# -- generic install -----------------------------------------------------------------------
make_venv() {
  # system site packages: use the distribution's evdev/PySide6 where they exist
  [ -x "$OPT/bin/python3" ] || sudo python3 -m venv --system-site-packages "$OPT"
}

pip_install() {
  # build from a clean copy: pip must not write build/ or *.egg-info into the source folder
  mkdir "$WORK/src"
  cp -R "$SRC/razertux" "$SRC/pyproject.toml" "$SRC/README.md" "$SRC/LICENSE" "$WORK/src/"
  find "$WORK/src" -name __pycache__ -prune -exec rm -rf {} +
  sudo "$OPT/bin/python3" -m pip install --quiet --disable-pip-version-check --no-cache-dir \
    --upgrade "$WORK/src"
}

check_import() {
  sudo "$OPT/bin/python3" -c \
    "import evdev, pyudev, dbus_fast, PySide6.QtWidgets, PySide6.QtSvg, PySide6.QtNetwork, razertux"
}

install_files() {
  local src dest mode cmd
  sudo install -d "$OPT/share"
  sudo install -m644 "$SRC/README.md" "$SRC/LICENSE" "$PKG/OPENRAZER-NOTICE" "$OPT/share/"
  : | sudo tee "$MANIFEST" >/dev/null
  while IFS='|' read -r src dest mode; do
    adapt "$src" > "$WORK/file"
    sudo install -D -m"$mode" "$WORK/file" "$dest"
    echo "$dest" | sudo tee -a "$MANIFEST" >/dev/null
  done < <(generic_files)
  for cmd in "${COMMANDS[@]}"; do
    sudo ln -sfn "$OPT/bin/$cmd" "/usr/local/bin/$cmd"
    echo "/usr/local/bin/$cmd" | sudo tee -a "$MANIFEST" >/dev/null
  done
  if command -v udevadm >/dev/null; then
    sudo udevadm control --reload-rules || true
    sudo udevadm trigger --action=change --subsystem-match=hidraw --subsystem-match=input \
      --subsystem-match=misc || true
  fi
}

install_generic() {
  step "Installing the dependencies"
  install_dependencies "$1"
  check_python
  step "Installing RazerTux into $OPT"
  WORK="$(mktemp -d)"
  run "Creating the Python environment" "Python environment ready" make_venv
  run "Installing RazerTux and missing Python modules" "RazerTux installed" pip_install
  run "Checking the installation" "All Python modules load" check_import
  step "Installing the system files"
  run "udev rule, service, menu entry" "udev rule, service and menu entry installed" install_files
}

uninstall_generic() {
  local f
  while read -r f; do
    case "$f" in
      /etc/*|/usr/local/*|/usr/lib/razertux/*|/usr/share/polkit-1/actions/io.github.razertux.*)
        sudo rm -f -- "$f" ;;
      *) echo "skipping unexpected manifest entry: $f" ;;
    esac
  done < "$MANIFEST"
  sudo rmdir /usr/lib/razertux 2>/dev/null || true
  sudo rm -rf -- "$OPT"
  if command -v udevadm >/dev/null; then sudo udevadm control --reload-rules || true; fi
}

# -- Arch ---------------------------------------------------------------------------------
# Not "makepkg -si": it calls "sudo -k", which asks for the password again at every step.
install_arch() {
  local wanted missing files file
  step "Building the package"
  if [ -z "$HIDE" ]; then  # no sudo, or one that always asks: makepkg knows what to do
    run "makepkg" "Package built and installed" build_package -si
    step "Installing the package"
    ok "Already done by makepkg"
    return
  fi
  # shellcheck disable=SC1091,SC2154
  mapfile -t wanted < <(. "$PKG/PKGBUILD"; printf '%s\n' "${depends[@]}" "${makedepends[@]}")
  mapfile -t missing < <(pacman -T "${wanted[@]}" || true)
  if [ "${#missing[@]}" -gt 0 ]; then
    run "Installing ${#missing[@]} missing dependencies" "Dependencies installed" \
      sudo pacman -S --needed --asdeps --noconfirm "${missing[@]}"
  else
    ok "All dependencies are installed"
  fi
  run "Building the pacman package" "Package built" build_package
  step "Installing the package"
  # the list also names a debug package that is not always built
  mapfile -t files < <(cd "$PKG" && makepkg --packagelist)
  for file in "${files[@]}"; do
    case "${file##*/}" in razertux-debug-*) ;; *) break ;; esac
  done
  run "Installing ${file##*/}" "Installed ${file##*/}" sudo pacman -U --noconfirm "$file"
}

build_package() { cd "$PKG" && makepkg -f "$@"; }  # -f: rebuild a package of the same version too

# -- user service ---------------------------------------------------------------------------
# RAZERTUX_NO_SERVICE=1 skips the user service (containers and tests without a session).
enable_service() {
  systemctl --user daemon-reload
  systemctl --user disable --now naga-configd.service >/dev/null 2>&1 || true
  systemctl --user enable razertuxd.service
}

# SERVICE_RUNS is empty when the service is installed but does not run yet.
SERVICE_RUNS=1
start_service() {
  [ -z "${RAZERTUX_NO_SERVICE:-}" ] || return 0
  step "Starting the service"
  run "Enabling razertuxd" "Starts with every login" enable_service
  if systemctl --user restart razertuxd.service >>"$LOG" 2>&1; then
    ok "Service is running"
  else
    SERVICE_RUNS=""
    warn "the service did not start yet – log out and back in, then check: systemctl --user status razertuxd"
  fi
  if [ -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ] && command -v razertux-gui >/dev/null; then
    pkill -u "$(id -u)" -f 'razertux-gui --tray' >/dev/null 2>&1 || true  # an older version
    sleep 1
    nohup razertux-gui --tray >/dev/null 2>&1 &
    ok "Tray icon started"
  fi
}

stop_service() {
  [ -z "${RAZERTUX_NO_SERVICE:-}" ] || return 0
  systemctl --user disable --now razertuxd.service >/dev/null 2>&1 || true
  pkill -u "$(id -u)" -f 'razertux-gui' >/dev/null 2>&1 || true
}

offer_restore() {
  command -v razertux >/dev/null || return 0
  [ -f "$HOME/.config/razertux/mouse-backup.json" ] || return 0
  local answer
  read -r -p "  Restore the mouse's original settings (from the backup) before removing? [Y/n] " answer || answer=n
  case "$answer" in
    n|N|no|No) ;;
    *) razertux restore || warn "restore failed – the mouse keeps its current settings" ;;
  esac
}

# -- preview --------------------------------------------------------------------------------
# Shows the installer with pretend steps. Changes nothing and needs no password.
preview() {
  local version="$1" pause="${RAZERTUX_PREVIEW_DELAY:-1.5}"
  pretend() { spin_start "$1"; sleep "$pause"; spin_stop; ok "$2"; }
  STEPS=3
  step "Building the package"
  pretend "Installing the dependencies" "Dependencies installed"
  pretend "Building the package" "Package built"
  step "Installing the package"
  pretend "Installing RazerTux $version" "RazerTux $version installed"
  step "Starting the service"
  pretend "Enabling razertuxd" "Service is running"
  final_box "RazerTux $version is ready" "Preview only: nothing was changed."
}

# -- main -----------------------------------------------------------------------------------
uninstall() {
  local family="$1" version arch_package=""
  version="$(old_version "$family")"
  if [ "$family" = arch ] && pacman -Q razertux >/dev/null 2>&1; then
    arch_package=1
  elif [ ! -f "$MANIFEST" ]; then
    die "No RazerTux installation found in $OPT"
  fi
  banner "Uninstaller"
  system_card "$family" "${version:-unknown}"
  printf '\n'
  offer_restore
  prepare_sudo
  STEPS=2
  step "Stopping the service"
  stop_service
  ok "Service and tray icon stopped"
  step "Removing RazerTux"
  if [ -n "$arch_package" ]; then
    sudo pacman -Rns razertux  # visible: pacman lists the packages it removes and asks
    ok "Package removed"
  else
    run "Removing the files" "Files removed" uninstall_generic
  fi
  [ -n "${RAZERTUX_NO_SERVICE:-}" ] || systemctl --user daemon-reload || true
  final_box "RazerTux is removed" "Your profiles are still in ~/.config/razertux"
  info "The mouse backup is there too. Delete that folder to remove both."
  printf '\n'
}

main() {
  local action=install
  case "${1:-}" in
    ""|--install) ;;
    --uninstall) action=uninstall ;;
    --preview) action=preview ;;
    --print-files) generic_files | cut -d'|' -f2; printf '/usr/local/bin/%s\n' "${COMMANDS[@]}"; exit 0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
  setup_look
  [ "$action" = preview ] || [ "$(id -u)" -ne 0 ] \
    || die "please run this as your normal user, not as root (it uses sudo itself)"
  local family version old text
  family="$(distro_family)"
  if [ "$action" = uninstall ]; then uninstall "$family"; exit 0; fi

  [ -f "$SRC/pyproject.toml" ] && [ -d "$PKG" ] || die "run this script from the RazerTux source folder"
  version="$(new_version)"
  old="$(old_version "$family")"
  case "$old" in
    "")         text="$version (new)" ;;
    "$version") text="$version (again)" ;;
    *)          text="$old $ARROW $version" ;;
  esac
  banner "Installer $version"
  system_card "$family" "$text"
  if [ "$action" = preview ]; then preview "$version"; exit 0; fi

  if [ -z "${RAZERTUX_NO_SERVICE:-}" ] && ! command -v systemctl >/dev/null; then
    die "systemd is required: the service runs as a systemd user service"
  fi
  STEPS=2
  if [ "$family" = arch ]; then
    command -v makepkg >/dev/null || die "makepkg not found (install base-devel)"
  else
    STEPS=3
    command -v sudo >/dev/null || die "sudo not found – please install it first"
    printf '\n'
    warn "RazerTux has not been used with a real mouse on this distribution yet (work in progress). Please report problems or success: https://github.com/anoraknophobia/RazerTux/issues"
  fi
  [ -n "${RAZERTUX_NO_SERVICE:-}" ] || STEPS=$((STEPS + 1))
  prepare_sudo
  if [ "$family" = arch ]; then install_arch; else install_generic "$family"; fi
  start_service
  if [ -n "$SERVICE_RUNS" ]; then text="is ready"; else text="is installed, the service is not running yet"; fi
  final_box "RazerTux $version $text" "Open it from the application menu or run: razertux-gui"
  info "The tray icon starts automatically from your next login on."
  info "Mouse not found? Unplug it and plug it in again (or log out and back in)."
  printf '\n'
}

main "$@"
