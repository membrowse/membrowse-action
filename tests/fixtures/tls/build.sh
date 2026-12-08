#!/bin/sh
# Rebuild the fixtures: the same object linked with GNU ld (tls.elf) and with
# ld.lld (tls-lld.elf). CROSS and LLD override the tools.
set -e
cd "$(dirname "$0")"
CROSS=${CROSS:-arm-none-eabi-}
"${CROSS}gcc" -mcpu=cortex-m4 -mthumb -Os -ffreestanding -c -o tls.o tls.c
"${CROSS}ld" -z max-page-size=0x200 -T tls.ld --print-memory-usage -o tls.elf tls.o
"${LLD:-ld.lld}" -z max-page-size=0x200 -T tls.ld --print-memory-usage -o tls-lld.elf tls.o
rm tls.o
