#!/bin/sh
# Install fleet, then set up the hub or join a fleet.
#
#   curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- hub
#   curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- join http://HUB:6780 --name NAME --agent PROVIDER/MODEL [...]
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
      sed "s#%h/.local/fleet#$DIR#" "$DIR/systemd/fleet-registry.service" > "$HOME/.config/systemd/user/fleet-registry.service"
      systemctl --user daemon-reload
      systemctl --user enable --now fleet-registry
      echo "hub running on :6780 (systemctl --user status fleet-registry); data in ~/fleet"
    else
      echo "no systemd user session here; run the hub yourself: python3 $DIR/registry.py  (FLEET_PORT, FLEET_HOME, FLEET_TOKEN)"
    fi
    echo "now join every machine, this one too: fleet join http://<this host>:6780 --name <name> --agent <provider/model>"
    ;;
  join)
    shift
    exec "$DIR/fleet" join "$@"
    ;;
  *)
    echo "installed to $DIR; next: fleet join <hub> --name <name> --agent <provider/model>  (or: install.sh hub)"
    ;;
esac
