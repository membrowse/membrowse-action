MEMORY
{
  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 64K
  RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 16K
}
ENTRY(_start)
SECTIONS
{
  .text : { *(.text*) } > FLASH
  .tdata : { *(.tdata*) } > FLASH
  .tbss : { *(.tbss*) } > FLASH
  .rodata : { LONG(0x12345678) } > FLASH
  .data : { *(.data*) } > RAM AT > FLASH
  .bss : { *(.bss*) } > RAM
  /DISCARD/ : { *(.ARM.exidx*) *(.ARM.attributes) }
}
