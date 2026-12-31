// Debugged by test_gdbstub.py, which finds the lines by their marks.
#include <fcntl.h>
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

// What the mode asks for comes 20 turns after a byte in stdin, sent once the debugger is ready.
static int due(void) {
  static int start = -1;
  char byte;
  if (start < 0 && read(0, &byte, 1) == 1) start = g_counter.turns;
  return start >= 0 ? g_counter.turns - start - 20 : -1;
}

int main(int argc, char** argv) {
  pthread_t thread;
  signal(SIGUSR1, SIG_IGN);
  fcntl(0, F_SETFL, O_NONBLOCK);
  if (argc > 1) g_mode = atoi(argv[1]);
  pthread_create(&thread, NULL, other, NULL);
  for (;;) {
    turn(&g_counter);
    usleep(2000);
    int turns = due();
    if (g_mode == 1 && turns > 0) crash(g_nowhere);
    if (g_mode == 2 && turns > 0) exit(3);
    if (g_mode == 4 && turns == 0) {
      pthread_create(&thread, NULL, late, NULL);
      late_started();
    }
    if (g_mode == 3 && turns > 0) raise(SIGUSR1);
    if (g_mode == 5 && turns > 0) raise(SIGURG);
  }
}
