#!/bin/sh
# Install fleet, then set up the hub or join a fleet.
#
#   curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- hub
#   curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- join http://HUB:6780 --name NAME --agent [BACKEND:]PROVIDER/MODEL [...]
#
# FLEET_DIR (default ~/.local/fleet) and FLEET_REPO override where the code goes and comes from.
set -e

DIR="${FLEET_DIR:-$HOME/.local/fleet}"
REPO="${FLEET_REPO:-https://github.com/mjscjj/fleet.git}"

for tool in git python3; do
  command -v "$tool" >/dev/null 2>&1 || { echo "fleet: needs $tool" >&2; exit 1; }
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "fleet: needs Python 3.9+" >&2; exit 1; }

if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull --ff-only
else
  git clone "$REPO" "$DIR"
fi
mkdir -p "$HOME/.local/bin"
ln -sf "$DIR/fleet" "$HOME/.local/bin/fleet"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "fleet: add ~/.local/bin to PATH" >&2 ;; esac

case "$1" in
  hub)
    if systemctl --user show-environment >/dev/null 2>&1; then
      mkdir -p "$HOME/.config/systemd/user"
      python3 -c 'import sys; print(open(sys.argv[1]).read().replace("%h/.local/fleet", sys.argv[2]), end="")' \
        "$DIR/systemd/fleet-registry.service" "$DIR" > "$HOME/.config/systemd/user/fleet-registry.service"
      systemctl --user daemon-reload
      systemctl --user enable --now fleet-registry
      # Without linger a user service stops when its user logs out.
      loginctl enable-linger "$USER" 2>/dev/null || echo "fleet: run 'loginctl enable-linger $USER' (may need sudo) so the hub keeps running after you log out" >&2
      echo "hub running on :6780 (systemctl --user status fleet-registry); data in ~/fleet"
    else
      echo "no systemd user session here; run the hub yourself: python3 $DIR/registry.py  (FLEET_PORT, FLEET_HOME, FLEET_TOKEN)"
    fi
    echo "now join every machine, this one too: fleet join http://<this host>:6780 --name <name> --agent <[backend:]provider/model>"
    ;;
  join)
    shift
    exec "$DIR/fleet" join "$@"
    ;;
  *)
    echo "installed to $DIR; next: fleet join <hub> --name <name> --agent <[backend:]provider/model>  (or: install.sh hub)"
    ;;
esac
