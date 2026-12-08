static volatile int state = 3;
static __attribute__((noinline)) void setup(void) { state *= 5; state -= 7; }
void spi_init(void) { setup(); }
