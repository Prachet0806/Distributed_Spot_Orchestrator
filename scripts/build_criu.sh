#!/usr/bin/env bash
# Build the pinned MVP runtime. Does not install or replace a system binary.
# Prerequisites on Ubuntu 22.04: gcc make pkg-config libprotobuf-c-dev
# protobuf-c-compiler libprotobuf-dev protobuf-compiler libnl-3-dev
# libnl-route-3-dev libcap-dev libnet1-dev libaio-dev libbsd-dev uuid-dev.
set -euo pipefail
destination="${1:?Usage: build_criu.sh NEW_BUILD_DIRECTORY}"
test ! -e "$destination" || { echo "Build directory must not exist" >&2; exit 1; }
mkdir -p "$destination"
cd "$destination"
curl --fail --location --retry 2 https://github.com/checkpoint-restore/criu/archive/refs/tags/v4.2.tar.gz -o criu.tar.gz
echo '0c6e51af878e63df7391e6dffbbe5f0ced429bc9f1e5a603020bfd2503065c39  criu.tar.gz' | sha256sum --check -
tar -xzf criu.tar.gz
make -C criu-4.2 -j4 criu >build.log 2>&1
criu-4.2/criu/criu --version
sha256sum criu-4.2/criu/criu >binary.sha256
