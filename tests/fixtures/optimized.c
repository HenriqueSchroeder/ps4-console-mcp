// What only shows up in optimized code. Debugged by test_debugger.py.
#include <unistd.h>

typedef float real;
struct Point {
  real x, y;
};
struct Pair {
  int first, second;
};

volatile int g_seen;
volatile float g_scale = 2;

__attribute__((noipa)) void clobber(int value) {
  __asm__ volatile("mov $0x1111, %%edi\n\tmov $0x1111, %%esi" ::: "edi", "esi");
  g_seen = value;
  g_seen++;  // clobbered
}

__attribute__((noipa)) void tail2(int value) { clobber(value + 1); }
__attribute__((noipa)) void tail1(int value) { tail2(value + 1); }

__attribute__((noipa)) float scaled(float value) { return value * g_scale; }
__attribute__((noipa)) struct Point point(float value) {
  struct Point made = {value * g_scale, 1};
  return made;
}
__attribute__((noipa)) struct Pair pair(int value) {
  struct Pair made = {value + g_seen * 0, 7};
  return made;
}

__attribute__((noipa)) void turn(int count) {
  tail1(count);
  g_seen = scaled(4) + point(4).x + pair(3).second;
}

int main(int argc, char** argv) {
  for (int count = 0;; count++) {
    if (count == 100 && argc > 1 && argv[1][0] == '1')
      __asm__ volatile("mov $0x10, %rsp\n\tpush %rax");
    turn(count);
    usleep(2000);
  }
}
