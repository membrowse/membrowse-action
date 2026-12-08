#!/bin/sh
# Rebuild fw.elf: two source files named init.c, with debug info.
set -e
cd "$(dirname "$0")"
"${CROSS:-arm-none-eabi-}gcc" -mcpu=cortex-m4 -mthumb -Os -g -nostdlib -ffreestanding \
    -ffile-prefix-map="$PWD"=/work/fw -Wl,-z,max-page-size=0x200 \
    -T fw.ld -o fw.elf main.c uart/init.c spi/init.c
