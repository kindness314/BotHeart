#!/bin/sh
set -eu

snapshot=20261126T000000Z
printf '%s\n' \
    "deb [check-valid-until=no] https://snapshot.debian.org/archive/debian/$snapshot trixie main" \
    "deb [check-valid-until=no] https://snapshot.debian.org/archive/debian-security/$snapshot trixie-security main" \
    > /etc/apt/sources.list
rm -f /etc/apt/sources.list.d/debian.sources
apt-get -o Acquire::https::Pipeline-Depth=0 update
apt-get -o Acquire::https::Pipeline-Depth=0 install -y --no-install-recommends "$@"
rm -rf /var/lib/apt/lists/*
