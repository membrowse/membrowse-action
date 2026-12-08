ENTRY(_start)
SECTIONS
{
  .text 0x8000 : { *(.text*) }
  .data 0x20000000 : { *(.data*) }
  /DISCARD/ : { *(.ARM.exidx*) }
}
