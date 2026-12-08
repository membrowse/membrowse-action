static volatile int state = 1;
static __attribute__((noinline)) void setup(void) { state += 2; }
void uart_init(void) { setup(); }
