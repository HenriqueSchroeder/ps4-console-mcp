// Values that are easy to show wrong. Debugged by test_debugger.py.
#include <unistd.h>

struct Flags {
  short other;
  unsigned low : 3;
  unsigned high : 5;
};

struct Base {
  unsigned inherited : 4;
};

template <typename First, typename Second>
struct Other {
  First plain_of_other;
};

struct Child : Base, private Other<int, long> {
  explicit Child(int& number) : reference(number) {}
  short beside = 0;
  unsigned own : 5 = 0;
  unsigned hidden : 5 = 0;
  int count = 0;
  int& reference;
  struct {
    unsigned count : 3;
  } inner = {0};
  union {
    int whole;
    unsigned part : 6;
  };

  __attribute__((noinline)) void method() {
    int whole_turns = 1;
    int hidden = 0;  // not the field
    beside += whole_turns + hidden;  // method
    count++;
  }
};

namespace {
struct Nameless {
  int far = 0;
};
}  // namespace

struct Again : Nameless, Base {
  int plain = 0;
};

struct Covers : Base {
  int inherited = 0;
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
Child g_child(g_array[1]);
Covers g_covers;
Again Base;  // called like a class
Flags g_zeros;

struct Real {
  float real;
};
struct Empty : Real {};
struct Longer : Real {
  int whole;
};
typedef long long Wide __attribute__((vector_size(16)));

__attribute__((noinline)) Empty empty() { return {}; }
__attribute__((noinline)) Longer longer() { return {}; }
__attribute__((noinline)) Wide wide() { return Wide{1, 2}; }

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

__attribute__((always_inline)) inline void inlined(int amount) {
  g_unused[0] = amount;
  g_unused[1] = amount;  // inlined
}

__attribute__((noinline)) void turn(int count) {
  inlined(count);
  through(g_array[1]);
  bump(&g_records[count % 2]);
  shadow(1);
  g_child.method();
  Base.plain++;
  g_mode = count % 2 ? BUSY : IDLE;
  twin(count);
  twin(static_cast<long>(count));
  empty();
  longer();
  wide();
}

int main() {
  for (int count = 0;; count++) {
    turn(count);
    usleep(2000);
  }
}
