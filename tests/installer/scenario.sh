#!/usr/bin/env bash
# Runs inside a systemd container (tests/installer/Dockerfile) as root, with the repo mounted at /src.
#
#   scenario.sh fresh     fresh install -> re-run keeps port and Bumble -> --uninstall -> --uninstall --purge
#   scenario.sh upgrade   install v0.1.1 with its own installer -> upgrade to this tree -> --uninstall --purge
set -euo pipefail

MODE="${1:?usage: scenario.sh fresh|upgrade}"
PORT=8899
UNIT=/etc/systemd/system/meshhound.service
DATA=/var/lib/meshhound

step() { printf '\n=== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; journalctl -u meshhound -n 40 --no-pager >&2 || true; exit 1; }

healthy() { # wait for /healthz on the port
  for _ in $(seq 60); do
    if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  fail "no answer on /healthz at port $PORT"
}

running() {
  systemctl is-active -q meshhound || fail "service not active"
  systemctl is-enabled -q meshhound || fail "service not enabled"
  grep -q "^Environment=MESHHOUND_PORT=$PORT\$" "$UNIT" || fail "unit lost the port"
  healthy
}

bumble_kept() {
  /opt/meshhound/venv/bin/python -c "import bumble" || fail "Bumble support was dropped"
  grep -q 'ATTR{idVendor}=="0bda", ATTR{idProduct}=="8771", GROUP="meshhound"' /etc/udev/rules.d/70-meshhound-bt.rules ||
    fail "udev rule lacks the known adapters"
}

install_size() { # MB on disk under /opt/meshhound; the work plan's limit is 250 MB without Bumble
  du -sm /opt/meshhound | cut -f1
}

make_admin() { # first-run setup, so we can tell later that the data survived
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/setup" \
    --data-urlencode username=admin --data-urlencode password=installer-test-pw \
    --data-urlencode password2=installer-test-pw)
  [ "$code" = 303 ] || [ "$code" = 200 ] || fail "setup answered $code"
}

data_kept() { # with an admin, / redirects to /login, not /setup
  where=$(curl -s -o /dev/null -w '%{redirect_url}' "http://127.0.0.1:$PORT/")
  case "$where" in *"/login"*) ;; *) fail "data lost: / redirects to '$where'" ;; esac
}

current_version() { python3 -c "import re;print(re.search(r'__version__ = \"(.+)\"', open('/src/meshhound/__init__.py').read())[1])"; }

removed() {
  ! systemctl cat meshhound >/dev/null 2>&1 || fail "unit still known to systemd"
  [ ! -e "$UNIT" ] || fail "unit file left behind"
  [ ! -e /opt/meshhound ] || fail "/opt/meshhound left behind"
  [ ! -L /usr/local/bin/meshhound ] || fail "/usr/local/bin/meshhound link left behind"
  ! curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 || fail "still answering after uninstall"
}

uninstall_and_purge() {
  step "--uninstall keeps the data"
  bash /src/install.sh --uninstall
  removed
  [ -f "$DATA/meshhound.db" ] || fail "data deleted without --purge"
  id meshhound >/dev/null || fail "user deleted without --purge"

  step "--purge on its own is refused"
  if bash /src/install.sh --purge --yes >/dev/null 2>&1; then fail "--purge without --uninstall ran"; fi

  step "--uninstall --purge deletes everything"
  bash /src/install.sh --uninstall --purge
  removed
  [ ! -e "$DATA" ] || fail "$DATA left behind"
  ! id meshhound >/dev/null 2>&1 || fail "user left behind"
}

case "$MODE" in
  fresh)
    step "fresh install"
    bash /src/install.sh --source /src --yes --port "$PORT" --bumble | tee /tmp/fresh.log
    grep -q "to finish setup" /tmp/fresh.log || fail "a fresh install should point to the setup page"
    running
    bumble_kept
    echo "install size with Bumble: $(install_size) MB"
    [ "$(stat -c '%U %a' "$DATA")" = "meshhound 700" ] || fail "$DATA should be meshhound, 0700"
    [ "$(systemctl show meshhound -p User --value)" = meshhound ] || fail "service not running as meshhound"
    make_admin

    step "re-run with no options keeps the port, Bumble and the data"
    bash /src/install.sh --source /src --yes
    running
    bumble_kept
    data_kept

    step "--port on a re-run changes the port"
    PORT=8900 && bash /src/install.sh --source /src --yes --port "$PORT"
    running
    data_kept
    uninstall_and_purge
    ;;
  upgrade)
    step "install v0.1.1 with its own installer"
    curl -fsSL https://raw.githubusercontent.com/CosmoJM/meshhound/v0.1.1/install.sh -o /tmp/install-0.1.1.sh
    bash /tmp/install-0.1.1.sh --version v0.1.1 --yes --port "$PORT"
    running
    case "$(meshhound --version)" in *0.1.1*) ;; *) fail "expected 0.1.1, got $(meshhound --version)" ;; esac
    make_admin

    step "upgrade to this tree, from a tarball whose address has no .tar.gz (like codeload.github.com)"
    mkdir -p /tmp/srv && tar -C / --exclude=.git -czf /tmp/srv/meshhound-src src
    python3 -m http.server 8765 --bind 127.0.0.1 --directory /tmp/srv >/dev/null 2>&1 & SRV=$!
    sleep 1
    bash /src/install.sh --source http://127.0.0.1:8765/meshhound-src --yes | tee /tmp/upgrade.log
    kill "$SRV" 2>/dev/null || true
    grep -q "Updated; your monitors" /tmp/upgrade.log || fail "an upgrade should say the data was kept"
    ! grep -q "finish setup" /tmp/upgrade.log || fail "an upgrade shouldn't ask to finish setup"
    running
    data_kept
    case "$(meshhound --version)" in *"$(current_version)"*) ;; *) fail "upgrade didn't take: $(meshhound --version)" ;; esac
    size=$(install_size)
    echo "install size: $size MB"
    [ "$size" -lt 250 ] || fail "install is $size MB, over the 250 MB limit"
    uninstall_and_purge
    ;;
  *) fail "unknown mode $MODE" ;;
esac
step "all good"
