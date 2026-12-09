#!/usr/bin/env bash
# Install or update Unscrambler and its SharePoint watcher service on a
# Debian-based machine (e.g. a Raspberry Pi), from the checkout this script is
# in. Safe to re-run:
#
#   git clone https://github.com/pdavisonreiber/Unscrambler.git
#   cd Unscrambler
#   sudo deploy/install.sh
#
# To update: git pull && sudo deploy/install.sh
#
# Result:
#   /opt/unscrambler/venv            the package, root-owned (pip copies it out
#                                    of the checkout)
#   /usr/local/bin/unscrambler       link to the venv's command
#   /etc/unscrambler/graph.key.pem   private key, root only (600); generated on
#                                    first install unless one is already there
#   /etc/unscrambler/graph.cert.pem  its certificate, to upload to Entra
#   /etc/unscrambler/config.toml     settings; a template on first install
#   unscrambler.service              runs `unscrambler watch` as a throwaway
#                                    systemd user that is handed the key at start
#
# The key, certificate and config are never overwritten.
set -euo pipefail

SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PREFIX=/opt/unscrambler
VENV=$PREFIX/venv
CONF=/etc/unscrambler
UNIT=unscrambler.service

# Everything runs inside main so bash has read the whole script before any of
# it executes, in case the checkout changes while it runs.
main() {
    if [[ $EUID -ne 0 ]]; then
        echo "install.sh must run as root" >&2
        exit 1
    fi

    echo "==> Packages"
    missing=()
    for pkg in git openssl python3-venv tesseract-ocr tesseract-ocr-eng; do
        dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
    done
    if ((${#missing[@]})); then
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"
    fi

    echo "==> Source"
    # Install the committed HEAD from a scratch copy: local edits are ignored,
    # and pip's build files never land, root-owned, in the user's checkout.
    git=(git -c safe.directory="$SRC" -C "$SRC")
    "${git[@]}" log -1 --format="    $SRC @ %h %s"
    build=$(mktemp -d)
    trap 'rm -rf "$build"' EXIT
    "${git[@]}" archive HEAD | tar -x -C "$build"

    echo "==> Package"
    install -d -o root -g root -m 755 "$PREFIX"
    [[ -x $VENV/bin/python ]] || python3 -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    "$VENV/bin/pip" install -q --upgrade "$build[watch]"
    # A rebuild with an unchanged version number would otherwise be skipped.
    "$VENV/bin/pip" install -q --force-reinstall --no-deps "$build"
    chown -R root:root "$PREFIX"
    chmod -R go-w "$PREFIX"
    ln -sf "$VENV/bin/unscrambler" /usr/local/bin/unscrambler

    echo "==> Certificate"
    install -d -o root -g root -m 755 "$CONF"
    if [[ ! -f $CONF/graph.key.pem && ! -f $CONF/graph.cert.pem ]]; then
        openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 730 \
            -subj "/CN=Unscrambler on $(hostname)" \
            -keyout "$CONF/graph.key.pem" -out "$CONF/graph.cert.pem" 2>/dev/null
        echo "    generated a new key; upload $CONF/graph.cert.pem to the Entra app"
    fi
    chown root:root "$CONF"/graph.*.pem
    chmod 600 "$CONF/graph.key.pem"
    chmod 644 "$CONF/graph.cert.pem"
    echo "    thumbprint $(openssl x509 -in "$CONF/graph.cert.pem" -noout -fingerprint -sha1 \
        | cut -d= -f2 | tr -d :)"
    echo "    expires    $(openssl x509 -in "$CONF/graph.cert.pem" -noout -enddate | cut -d= -f2)"

    echo "==> Config"
    if [[ ! -f $CONF/config.toml ]]; then
        install -o root -g root -m 644 "$SRC/deploy/config.example.toml" "$CONF/config.toml"
        echo "    wrote a template to $CONF/config.toml; fill it in"
    else
        echo "    $CONF/config.toml (unchanged)"
    fi

    echo "==> Service"
    install -o root -g root -m 644 "$SRC/deploy/$UNIT" "/etc/systemd/system/$UNIT"
    systemctl daemon-reload
    systemctl enable -q "$UNIT"
    systemctl restart "$UNIT"

    echo "==> Installed unscrambler $("$VENV/bin/python" -c 'import unscrambler; print(unscrambler.__version__)')"
    cat <<EOF

Check the settings:  sudo unscrambler watch --check
Follow the service:  journalctl -u $UNIT -f
EOF
}

main "$@"
