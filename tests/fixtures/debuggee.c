// Debugged by test_gdbstub.py, which finds the lines by their marks.
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <unistd.h>

struct counter {
  int turns;
  long total;
};

struct counter g_counter = {0, 0};
volatile int g_other;
volatile int g_late;
volatile int g_mode;
int* volatile g_nowhere;  // volatile: gcc drops a crash it can foresee

__attribute__((noinline)) int twice(int value) {
  int result = value * 2;  // in twice
  return result;
}

__attribute__((noinline)) void turn(struct counter* counter) {
  counter->turns++;  // first in turn
  int doubled = twice(counter->turns);
  counter->total += doubled;  // after twice
}

__attribute__((noinline)) void crash(volatile int* nowhere) {
  *nowhere = 1;  // crash
}

__attribute__((noinline)) void tick(void) {
  g_other++;
}

static void* other(void* unused) {
  for (;;) {
    tick();
    usleep(1000);
  }
  return unused;
}

static void* late(void* unused) {
  for (;;) {
    g_late++;
    usleep(1000);
  }
  return unused;
}

__attribute__((noinline)) void late_started(void) {
  g_other++;
}

int main(int argc, char** argv) {
  pthread_t thread;
  signal(SIGUSR1, SIG_IGN);
  if (argc > 1) g_mode = atoi(argv[1]);
  pthread_create(&thread, NULL, other, NULL);
  for (;;) {
    turn(&g_counter);
    usleep(2000);
    if (g_mode == 1 && g_counter.turns > 200) crash(g_nowhere);
    if (g_mode == 2 && g_counter.turns > 200) exit(3);
    if (g_mode == 4 && g_counter.turns == 200) {
      pthread_create(&thread, NULL, late, NULL);
      late_started();
    }
    if (g_mode == 3 && g_counter.turns > 200) raise(SIGUSR1);
  }
}
