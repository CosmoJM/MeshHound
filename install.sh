#!/usr/bin/env bash
# MeshHound guided installer for Debian / Ubuntu / Raspberry Pi OS (amd64, arm64, armv7).
#
#   curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/main/install.sh | sudo bash
#
# Re-run it to upgrade. Options (also as env vars):
#   --version vX.Y.Z   install a release tag (default: latest release, else main)
#   --port N           web port (default 8787)
#   --root-path /P     serve under a sub-path behind a reverse proxy, e.g. /meshhound (docs/PROXY.md)
#   --bumble           add Bluetooth-direct-over-USB support (old kernels, e.g. UniFi Cloud Key Gen1)
#   --yes              don't ask questions; use defaults/flags
#   --uninstall        remove the service and program (keeps /var/lib/meshhound)
#   --uninstall --purge  also delete the data in /var/lib/meshhound and the meshhound user
#   --no-systemd       install without a service (containers, other init systems)
#   --source PATH|URL  install from a local folder or a tarball URL (for testing)
set -euo pipefail

REPO="CosmoJM/meshhound"
PREFIX=/opt/meshhound
DATA=/var/lib/meshhound
SVC=meshhound
PORT="${MESHHOUND_PORT:-8787}"
VERSION="${MESHHOUND_VERSION:-}"
BUMBLE="${MESHHOUND_BUMBLE:-0}"
YES=0; UNINSTALL=0; PURGE=0; SOURCE="${MESHHOUND_SOURCE:-}"; NOSYSTEMD=0
PORT_GIVEN=0; [ -n "${MESHHOUND_PORT:-}" ] && PORT_GIVEN=1
ROOT_PATH="${MESHHOUND_ROOT_PATH:-}"; ROOT_GIVEN=0; [ -n "${MESHHOUND_ROOT_PATH+x}" ] && ROOT_GIVEN=1

c_or=$'\e[38;5;208m'; c_gr=$'\e[32m'; c_rd=$'\e[31m'; c_b=$'\e[1m'; c_0=$'\e[0m'
say()  { printf '%s\n' "${c_or}▸${c_0} $*"; }
ok()   { printf '%s\n' "${c_gr}✓${c_0} $*"; }
die()  { printf '%s\n' "${c_rd}✗ $*${c_0}" >&2; exit 1; }
ask()  { # ask "question" default -> REPLY
  if [ "$YES" = 1 ] || [ ! -r /dev/tty ]; then REPLY="$2"; return; fi
  read -r -p "  $1 [$2]: " REPLY </dev/tty || true; REPLY="${REPLY:-$2}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="$2"; shift ;;
    --port) PORT="$2"; PORT_GIVEN=1; shift ;;
    --root-path) ROOT_PATH="$2"; ROOT_GIVEN=1; shift ;;
    --bumble) BUMBLE=1 ;;
    --yes|-y) YES=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --purge) PURGE=1 ;;
    --source) SOURCE="$2"; shift ;;
    --no-systemd) NOSYSTEMD=1 ;;
    -h|--help) sed -n '/^set -euo/q;2,$p' "$0"; exit 0 ;;
    *) die "Unknown option $1 (try --help)" ;;
  esac; shift
done

[ "$PURGE" = 0 ] || [ "$UNINSTALL" = 1 ] || die "--purge only works with --uninstall"
[ "$(id -u)" = 0 ] || die "Please run as root, e.g.  curl -fsSL …/install.sh | sudo bash"
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || NOSYSTEMD=1

if [ "$UNINSTALL" = 1 ]; then
  say "Removing MeshHound"
  if [ "$NOSYSTEMD" = 0 ]; then systemctl disable --now "$SVC" 2>/dev/null || true; fi
  rm -f /etc/systemd/system/$SVC.service /etc/udev/rules.d/70-meshhound-bt.rules /etc/sysctl.d/60-meshhound-ping.conf
  if [ "$NOSYSTEMD" = 0 ]; then systemctl daemon-reload; fi
  if [ "$(readlink /usr/local/bin/meshhound 2>/dev/null)" = "$PREFIX/venv/bin/meshhound" ]; then rm -f /usr/local/bin/meshhound; fi
  rm -rf "$PREFIX"
  if [ "$PURGE" = 1 ]; then rm -rf "$DATA"; userdel meshhound 2>/dev/null || true; ok "Removed, including data"
  else ok "Removed. Your data is still in $DATA (use --uninstall --purge to delete it)"; fi
  exit 0
fi

printf '\n%s\n%s\n\n' "${c_b}  Mesh${c_or}Hound${c_0}${c_b} installer${c_0}" "  off-grid monitoring & alerts over MeshCore"

# --- checks ------------------------------------------------------------------
# shellcheck source=/dev/null
OS_NAME=$( (. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-Linux}") || echo Linux)
command -v apt-get >/dev/null || die "This installer needs a Debian-based system (apt). See docs/INSTALL.md for Docker."
ARCH=$(uname -m)
case "$ARCH" in x86_64|aarch64|armv7l) ;; *) die "Unsupported CPU: $ARCH (need x86_64, aarch64 or armv7l)";; esac
ok "System: $OS_NAME on $ARCH"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
[ "$MEM_MB" -ge 400 ] || say "Only ${MEM_MB} MB RAM: MeshHound needs about 100 MB; it should still run."
SWAP_MB=$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 1024 ] && [ "${SWAP_MB:-0}" -lt 256 ]; then   # e.g. Pi Zero 2 W with the default 100 MB swap
  say "${MEM_MB} MB RAM and ${SWAP_MB:-0} MB swap: the install may run out of memory. Add 512 MB of swap first (docs/PLATFORMS.md#raspberry-pi)."
fi

# --- upgrade: keep earlier choices ----------------------------------------------
if [ -f /etc/systemd/system/$SVC.service ] && [ "$PORT_GIVEN" = 0 ]; then
  OLDPORT=$(sed -n 's/^Environment=MESHHOUND_PORT=//p' /etc/systemd/system/$SVC.service | head -1)
  if [ -n "$OLDPORT" ]; then PORT="$OLDPORT"; PORT_GIVEN=1; fi
fi
if [ -f /etc/systemd/system/$SVC.service ] && [ "$ROOT_GIVEN" = 0 ]; then
  ROOT_PATH=$(sed -n 's/^Environment=MESHHOUND_ROOT_PATH=//p' /etc/systemd/system/$SVC.service | head -1)
fi
[[ -z "$ROOT_PATH" || "$ROOT_PATH" =~ ^(/[A-Za-z0-9._~-]+)+$ ]] || die "--root-path looks like /meshhound (no trailing /)"
ROOT_ENV=""; [ -n "$ROOT_PATH" ] && ROOT_ENV="Environment=MESHHOUND_ROOT_PATH=$ROOT_PATH"
if [ -x "$PREFIX/venv/bin/python" ] && "$PREFIX/venv/bin/python" -c "import bumble" 2>/dev/null; then
  BUMBLE=1; ok "Keeping Bluetooth-direct (Bumble) support from the earlier install"
fi

# --- questions -----------------------------------------------------------------
if [ "$PORT_GIVEN" = 0 ]; then ask "Web port" "$PORT"; PORT="$REPLY"; fi
[[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "Port must be a number 1-65535"
if [ "$BUMBLE" = 0 ]; then
  KVER=$(uname -r | cut -d. -f1-2)
  DEF=n; if [ "$(printf '%s\n' "$KVER" 4.9 | sort -V | head -1)" = "$KVER" ] && [ "$KVER" != 4.9 ]; then DEF=y; fi
  ask "Old kernel ($KVER) or Bluetooth that BlueZ can't drive? Add Bluetooth-direct-over-USB (Bumble) support? y/n" "$DEF"
  case "$REPLY" in y|Y|yes) BUMBLE=1 ;; esac
fi

# --- packages --------------------------------------------------------------------
say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
PKGS="ca-certificates curl iputils-ping"
[ "$BUMBLE" = 1 ] && PKGS="$PKGS libusb-1.0-0"
[ "$ARCH" = armv7l ] && PKGS="$PKGS build-essential libffi-dev pkg-config"   # some armv7 wheels build from source
if [ "$BUMBLE" = 0 ] && [ "$NOSYSTEMD" = 0 ]; then PKGS="$PKGS bluez"; fi
apt-get update -qq >/dev/null
# shellcheck disable=SC2086
apt-get install -y -qq --no-install-recommends $PKGS >/dev/null
ok "Packages ready"

# --- user + folders --------------------------------------------------------------
id meshhound >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin meshhound
for g in bluetooth dialout; do
  if getent group "$g" >/dev/null; then usermod -aG "$g" meshhound; fi
done
install -d -m 0755 "$PREFIX" "$PREFIX/bin"
install -d -m 0700 -o meshhound "$DATA"

# --- uv + Python -----------------------------------------------------------------
if [ ! -x "$PREFIX/bin/uv" ]; then
  say "Downloading uv (it fetches its own Python 3.12; your system Python isn't touched)"
  curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$PREFIX/bin" UV_NO_MODIFY_PATH=1 sh >/dev/null
fi
export UV_PYTHON_INSTALL_DIR="$PREFIX/python" UV_CACHE_DIR="$PREFIX/cache"
"$PREFIX/bin/uv" venv -q --allow-existing --python 3.12 "$PREFIX/venv"
ok "Python $("$PREFIX/venv/bin/python" -c 'import platform;print(platform.python_version())')"

# --- MeshHound itself ------------------------------------------------------------
if [ -z "$SOURCE" ]; then
  if [ -z "$VERSION" ]; then
    VERSION=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
              | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -1) || true
  fi
  if [ -n "$VERSION" ]; then SOURCE="https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz"
  else SOURCE="https://github.com/$REPO/archive/refs/heads/main.tar.gz"; VERSION=main; fi
fi
EXTRA=""; [ "$BUMBLE" = 1 ] && EXTRA="[bumble]"
UPGRADE=0; [ -f "$DATA/meshhound.db" ] && UPGRADE=1
say "Installing MeshHound (${VERSION:-from $SOURCE})"
TMPSRC=$(mktemp -d); trap 'rm -rf "$TMPSRC"' EXIT
if [ -d "$SOURCE" ]; then
  tar -C "$SOURCE" --exclude=.git --exclude=.venv --exclude=data --exclude="*.egg-info" -cf - . | tar -C "$TMPSRC" -xf -
  SPEC="meshhound$EXTRA @ file://$TMPSRC"
else
  case "$SOURCE" in
    *.tar.gz|*.tgz|http://*|https://*) # a tarball, also one whose address has no .tar.gz (codeload.github.com):
      # unpack it here, so its constraints.txt can be used too
      curl -fsSL "$SOURCE" | tar -C "$TMPSRC" -xzf - --strip-components=1 \
        || die "Couldn't download $SOURCE, or it isn't a .tar.gz of the MeshHound source"
      SPEC="meshhound$EXTRA @ file://$TMPSRC" ;;
    *) SPEC="meshhound$EXTRA @ $SOURCE" ;;
  esac
fi
# constraints.txt pins every library to the versions this release was tested with
PIN=()
if [ -f "$TMPSRC/constraints.txt" ]; then PIN=(-c "$TMPSRC/constraints.txt")
else say "No constraints.txt in this source: using the newest library versions pyproject.toml allows"; fi
"$PREFIX/bin/uv" pip install -q --python "$PREFIX/venv/bin/python" "${PIN[@]}" --reinstall-package meshhound "$SPEC"
ln -sf "$PREFIX/venv/bin/meshhound" /usr/local/bin/meshhound
"$PREFIX/bin/uv" cache clean -q 2>/dev/null || rm -rf "$PREFIX/cache"
ok "$("$PREFIX/venv/bin/meshhound" --version) installed"

# --- Bumble: let the service user drive USB Bluetooth adapters --------------------
if [ "$BUMBLE" = 1 ]; then
  mkdir -p /etc/udev/rules.d
  RULES=/etc/udev/rules.d/70-meshhound-bt.rules
  {
    echo '# MeshHound (Bumble): let the meshhound user open USB Bluetooth adapters'
    echo 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{bDeviceClass}=="e0", GROUP="meshhound", MODE="0660"'
    # the adapters in MeshHound's list (docs/HARDWARE.md), so one plugged in later works too
    "$PREFIX/venv/bin/python" -m meshhound.radio.adapters udev || say "Couldn't add the known adapters to the udev rule" >&2
    # adapters that report class e0 only on an interface (common): add each one found by vendor:product
    for intf in /sys/bus/usb/devices/*:*; do
      [ -r "$intf/bInterfaceClass" ] && [ "$(cat "$intf/bInterfaceClass")" = e0 ] || continue
      dev=${intf%%:*}
      [ -r "$dev/idVendor" ] || continue
      printf 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="%s", ATTR{idProduct}=="%s", GROUP="meshhound", MODE="0660"\n' \
        "$(cat "$dev/idVendor")" "$(cat "$dev/idProduct")"
    done | sort -u
  } > "$RULES"
  udevadm control --reload 2>/dev/null && udevadm trigger --subsystem-match=usb 2>/dev/null || true
  ok "USB Bluetooth access for MeshHound"
fi

# --- service -----------------------------------------------------------------------
if [ "$NOSYSTEMD" = 0 ]; then
  # ambient capabilities need kernel 4.3+; on older kernels (Cloud Key Gen1: 3.10) systemd refuses to start the
  # service with status 218/CAPABILITIES, so the line is left out and ping relies on unprivileged ICMP instead
  CAPS="AmbientCapabilities=CAP_NET_RAW"
  KV=$(uname -r | cut -d. -f1-2)
  if [ "$(printf '%s\n' "$KV" 4.3 | sort -V | head -1)" != 4.3 ]; then
    CAPS="# AmbientCapabilities left out: kernel $KV is older than 4.3"
    # NoNewPrivileges also stops the ping command's file capability, so unprivileged ICMP is the only way to ping:
    # allow it for the meshhound group unless the system already does
    GID=$(getent group meshhound | cut -d: -f3)
    read -r LO HI < /proc/sys/net/ipv4/ping_group_range 2>/dev/null || { LO=1; HI=0; }
    if [ -n "$GID" ] && ! { [ "$LO" -le "$GID" ] && [ "$GID" -le "$HI" ]; }; then
      echo "net.ipv4.ping_group_range = $GID $GID" > /etc/sysctl.d/60-meshhound-ping.conf
      sysctl -q -p /etc/sysctl.d/60-meshhound-ping.conf 2>/dev/null || true
      ok "Ping allowed for MeshHound (unprivileged ICMP, /etc/sysctl.d/60-meshhound-ping.conf)"
    fi
    say "Kernel $KV is older than 4.3: the service runs without CAP_NET_RAW (ping uses unprivileged ICMP)"
  fi
  cat > /etc/systemd/system/$SVC.service <<UNIT
[Unit]
Description=MeshHound - off-grid monitoring & alerts over MeshCore
After=network-online.target bluetooth.target
Wants=network-online.target

[Service]
User=meshhound
Environment=MESHHOUND_DATA=$DATA
Environment=MESHHOUND_PORT=$PORT
$ROOT_ENV
ExecStart=$PREFIX/venv/bin/meshhound serve
ExecReload=/bin/kill -HUP \$MAINPID
Restart=always
RestartSec=5
$CAPS
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable -q $SVC
  systemctl restart $SVC
  sleep 3
  systemctl is-active -q $SVC || { journalctl -u $SVC -n 30 --no-pager; die "MeshHound didn't start (log above)"; }
  ok "Service running (systemctl status $SVC · journalctl -u $SVC -f)"
else
  say "No systemd here: start it yourself with  MESHHOUND_DATA=$DATA meshhound serve --port $PORT"
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
URL="${c_or}http://${IP:-<this-box>}:$PORT$ROOT_PATH/${c_0}${c_b}"
if [ "$UPGRADE" = 1 ]; then
  printf '\n%s\n\n' "  ${c_b}Updated; your monitors, alerts and settings were kept. Open $URL as before.${c_0}"
else
  printf '\n%s\n\n' "  ${c_b}Open $URL on your phone or computer to finish setup.${c_0}"
fi
