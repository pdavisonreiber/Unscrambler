#!/usr/bin/env bash
# Pull the latest pushed commit on an installed machine and reinstall.
#
#   deploy/deploy.sh [HOST] [CHECKOUT]   # defaults: banoffeepi, ~/Unscrambler
#
# Needs SSH access to HOST as the user who owns the checkout, with sudo.
# Push first: the machine pulls from GitHub, not from this checkout.
set -euo pipefail

HOST=${1:-banoffeepi}
CHECKOUT=${2:-Unscrambler}

ssh -t "$HOST" "set -e; cd $CHECKOUT && git pull --ff-only && sudo deploy/install.sh"
