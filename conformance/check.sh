#!/bin/sh
# check.sh: test usf.py and oriole-sensors against Google's USF server from libusf.so, on a PC (needs qemu-aarch64, clang).
#
# USF_ROOT: a directory with the Android runtime parts from the Pixel 6 stock image, at least
#   system/bin/linker64, system/lib64/libc.so, system/lib64/libusf.so and their dependencies.
# USF_STOCK_REGISTRY (optional): Google's registry scripts (/vendor/etc/sensors/registry from the stock image).
# Both are proprietary; extract them yourself from the official factory image. They are not part of this repository.
set -e
H=$(cd "$(dirname "$0")" && pwd)
W=${USF_ROOT:?set USF_ROOT, see the top of this file}
B=${TMPDIR:-/tmp}/usf-server
clang --target=aarch64-linux-android35 -O1 -Wall -fPIE -fno-stack-protector -mno-outline-atomics -nostdlib -fuse-ld=lld -pie \
  -Wl,-dynamic-linker,/system/bin/linker64 -Wl,--allow-shlib-undefined -Wl,-z,max-page-size=4096 \
  -Wl,--export-dynamic-symbol=__android_log_print -Wl,--export-dynamic-symbol=_ZNSt3__15mutex4lockEv \
  -o "$B" "$H/usf-server.c" "$W/system/lib64/libusf.so" "$W/system/lib64/libc.so"
export USF_SERVER="qemu-aarch64 -L $W -E LD_LIBRARY_PATH=$W/system/lib64 $B"
for t in test_usf.py test_service.py; do python3 -W ignore "$H/../tests/$t" "$@"; done
