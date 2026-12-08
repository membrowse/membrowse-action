void uart_init(void);
void spi_init(void);
void _start(void) { uart_init(); spi_init(); for (;;) { } }
