# The Cardputer Zero is arm64. Built-in `cc` wins over `?=`, so only replace
# the compiler when it came from make's default (not from the environment or
# the command line).
ifeq ($(origin CC),default)
CC := aarch64-linux-gnu-gcc
endif
CFLAGS ?= -O2 -std=gnu11 -Wall -Wextra -Wno-unused-parameter
LDLIBS := -ldl -lm

.PHONY: all clean

all: libretro-fb

libretro-fb: libretro_fb.c libretro.h
	$(CC) $(CFLAGS) -o $@ libretro_fb.c $(LDLIBS)

clean:
	rm -f libretro-fb
