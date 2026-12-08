__thread int tls_zero[16];
__thread int tls_init = 5;
int data_var = 1;
int bss_var;
void _start(void) { tls_zero[0] = tls_init + data_var + bss_var; for (;;) { } }
void *__aeabi_read_tp(void) { return 0; }
