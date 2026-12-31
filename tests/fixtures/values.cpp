// Values that are easy to show wrong. Debugged by test_debugger.py.
#include <unistd.h>

struct Flags {
  short other;
  unsigned low : 3;
  unsigned high : 5;
};

struct Record {
  long hits;
};

namespace {
enum Mode { IDLE, BUSY };
Mode g_mode;
}  // namespace

Flags g_flags;
Record g_records[2];
int g_array[2];
int g_unused[2];
Flags g_zeros;

template <typename T>
__attribute__((noinline)) T twin(T value) {
  return value + 1;  // twin
}

__attribute__((noinline)) void through(int& reference) {
  g_array[0]++;
  reference++;  // through
}

__attribute__((noinline)) void bump(Record* record) {
  record->hits++;
}

__attribute__((noinline)) int shadow(int start) {
  int value = start;
  {
    int value = 222;
    g_flags.other += value;  // shadow
  }
  return value;
}

__attribute__((noinline)) void turn(int count) {
  through(g_array[1]);
  bump(&g_records[count % 2]);
  shadow(1);
  g_mode = count % 2 ? BUSY : IDLE;
  twin(count);
  twin(static_cast<long>(count));
}

int main() {
  for (int count = 0;; count++) {
    turn(count);
    usleep(2000);
  }
}
