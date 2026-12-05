#!/bin/sh
# Builds gipsl-modloader.exe on Linux with clang + lld (no MinGW, no C runtime).
set -e
cd "$(dirname "$0")"
llvm-dlltool -m i386:x86-64 -d kernel32.def -l libkernel32.a
clang -target x86_64-pc-windows-gnu -O2 -fno-stack-protector -ffreestanding -nostdlib \
      -fuse-ld=lld -Wl,--subsystem,console -Wl,--entry,mainCRTStartup \
      -o gipsl-modloader.exe helper.c libkernel32.a
rm -f libkernel32.a
sha256sum gipsl-modloader.exe
