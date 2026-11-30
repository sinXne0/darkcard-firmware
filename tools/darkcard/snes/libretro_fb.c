/*
 * Minimal libretro frontend for the Cardputer Zero SPI framebuffer.
 *
 * It loads a libretro SNES core, renders RGB565 frames directly to
 * /dev/fb_lcd, reads the TCA8418 keyboard from evdev and pipes core audio to
 * aplay. No X server or window system is involved.
 */

#include "libretro.h"

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fb.h>
#include <linux/input.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define FB_PATH_DEFAULT "/dev/fb_lcd"
#define AUDIO_RATE_DEFAULT 32000u
#define EXIT_HOLD_NS 650000000LL

static int fb_fd = -1;
static struct fb_var_screeninfo fb_var;
static uint8_t *fb_mem;
static uint8_t *back_mem;
static size_t fb_size;
static volatile sig_atomic_t want_quit;

static int ev_fds[8];
static size_t ev_count;
static unsigned char key_down[KEY_CNT];

static int audio_fd = -1;
static pid_t audio_pid = -1;
static unsigned audio_rate = AUDIO_RATE_DEFAULT;

/* Scaling tables and the last geometry, so per-frame work is only pixel copies. */
static unsigned src_x[512];
static unsigned src_y[512];
static unsigned map_width;
static unsigned map_height;
static unsigned map_x0;
static unsigned map_y0;
static unsigned map_target_w;
static unsigned map_target_h;

static const char *system_dir = "/tmp";
static const char *save_dir = "/tmp";
static const char *core_path = "/usr/lib/aarch64-linux-gnu/libretro/snes9x_libretro.so";

static void fail(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

static void on_signal(int signo)
{
    (void)signo;
    want_quit = 1;
}

/* ── framebuffer ─────────────────────────────────────────────────────────── */

static int fb_open(const char *path)
{
    fb_fd = open(path, O_RDWR);
    if (fb_fd < 0) {
        fail("cannot open %s: %s", path, strerror(errno));
        return -1;
    }
    if (ioctl(fb_fd, FBIOGET_VSCREENINFO, &fb_var) < 0) {
        fail("cannot read framebuffer info: %s", strerror(errno));
        return -1;
    }
    if (fb_var.bits_per_pixel != 16 || fb_var.red.length != 5 ||
        fb_var.green.length != 6 || fb_var.blue.length != 5) {
        fail("framebuffer is not RGB565 (%u bpp)", fb_var.bits_per_pixel);
        return -1;
    }
    if (fb_var.xres < 320 || fb_var.yres < 170) {
        fail("framebuffer is too small: %ux%u", fb_var.xres, fb_var.yres);
        return -1;
    }
    fb_size = (size_t)fb_var.xres_virtual * fb_var.yres_virtual * 2u;
    fb_mem = mmap(NULL, fb_size, PROT_READ | PROT_WRITE, MAP_SHARED,
                  fb_fd, 0);
    if (fb_mem == MAP_FAILED) {
        fail("cannot map framebuffer: %s", strerror(errno));
        fb_mem = NULL;
        return -1;
    }
    back_mem = malloc(fb_size);
    if (!back_mem) {
        fail("cannot allocate back buffer: %s", strerror(errno));
        munmap(fb_mem, fb_size);
        fb_mem = NULL;
        return -1;
    }
    memset(back_mem, 0, fb_size);
    memset(fb_mem, 0, fb_size);
    return 0;
}

static void fb_close(void)
{
    if (fb_mem) {
        memset(fb_mem, 0, fb_size);
        munmap(fb_mem, fb_size);
        fb_mem = NULL;
    }
    free(back_mem);
    back_mem = NULL;
    if (fb_fd >= 0) {
        close(fb_fd);
        fb_fd = -1;
    }
}

static void video_refresh(const void *data, unsigned width, unsigned height,
                          size_t pitch)
{
    const uint16_t *src = data;
    unsigned x, y;
    size_t stride;

    if (!data || !back_mem || !fb_mem || width == 0 || height == 0)
        return;
    if (width > 512 || height > 512)
        return;

    /* Build the scale tables once. Per frame we only copy pixels, which keeps
       the SPI panel from catching a half-drawn image. */
    if (width != map_width || height != map_height) {
        unsigned target_w, target_h;

        /* SNES pixels are 8:7 SAR. Fit that into the panel and centre it. */
        target_h = fb_var.yres;
        target_w = (unsigned)(((uint64_t)target_h * width * 8u) /
                              ((uint64_t)height * 7u));
        if (target_w == 0)
            target_w = 1;
        if (target_w > fb_var.xres)
            target_w = fb_var.xres;
        map_x0 = (fb_var.xres - target_w) / 2u;
        map_y0 = (fb_var.yres - target_h) / 2u;
        map_target_w = target_w;
        map_target_h = target_h;
        for (x = 0; x < target_w; ++x)
            src_x[x] = (unsigned)(((uint64_t)x * width) / target_w);
        for (y = 0; y < target_h; ++y)
            src_y[y] = (unsigned)(((uint64_t)y * height) / target_h);
        map_width = width;
        map_height = height;
    }

    memset(back_mem, 0, fb_size);
    stride = pitch ? pitch / 2u : width;
    for (y = 0; y < map_target_h; ++y) {
        const uint16_t *line = src + (size_t)src_y[y] * stride;
        uint16_t *dst = (uint16_t *)(void *)(back_mem +
            ((map_y0 + y) * fb_var.xres_virtual + map_x0) * 2u);
        for (x = 0; x < map_target_w; ++x)
            dst[x] = line[src_x[x]];
    }
    memcpy(fb_mem, back_mem, fb_size);
}

/* ── TCA8418 evdev input ─────────────────────────────────────────────────── */

static int keyboard_open(void)
{
    uint8_t bits[(KEY_CNT + 7) / 8];
    char path[64];

    for (int i = 0; i < 32 && ev_count < 8; ++i) {
        int fd;
        snprintf(path, sizeof(path), "/dev/input/event%d", i);
        fd = open(path, O_RDONLY | O_NONBLOCK);
        if (fd < 0)
            continue;
        memset(bits, 0, sizeof(bits));
        if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof(bits)), bits) < 0 ||
            !(bits[KEY_F / 8] & (1u << (KEY_F % 8))) ||
            !(bits[KEY_ENTER / 8] & (1u << (KEY_ENTER % 8)))) {
            close(fd);
            continue;
        }
        ev_fds[ev_count++] = fd;
    }
    if (!ev_count) {
        fail("no TCA8418 keyboard found on evdev");
        return -1;
    }
    return 0;
}

static void keyboard_close(void)
{
    for (size_t i = 0; i < ev_count; ++i)
        close(ev_fds[i]);
    ev_count = 0;
}

static void input_poll(void)
{
    struct input_event ev;
    for (size_t i = 0; i < ev_count; ++i) {
        while (read(ev_fds[i], &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
            if (ev.type == EV_KEY && ev.code < KEY_CNT)
                key_down[ev.code] = ev.value ? 1u : 0u;
        }
    }
}

static int16_t input_state(unsigned port, unsigned device, unsigned index,
                           unsigned id)
{
    if (port != 0 || index != 0)
        return 0;
    if (device != RETRO_DEVICE_JOYPAD)
        return 0;
    switch (id) {
        case RETRO_DEVICE_ID_JOYPAD_UP:    return key_down[KEY_F];
        case RETRO_DEVICE_ID_JOYPAD_DOWN:  return key_down[KEY_X];
        case RETRO_DEVICE_ID_JOYPAD_LEFT:  return key_down[KEY_Z];
        case RETRO_DEVICE_ID_JOYPAD_RIGHT: return key_down[KEY_C];
        case RETRO_DEVICE_ID_JOYPAD_A:     return key_down[KEY_ENTER];
        /* DKC jumps with B. OK doubles as jump so the main action key works
           for platformers too; Shift remains the canonical B button. */
        case RETRO_DEVICE_ID_JOYPAD_B:     return key_down[KEY_LEFTSHIFT] ||
                                          key_down[KEY_RIGHTSHIFT] ||
                                          key_down[KEY_ENTER];
        case RETRO_DEVICE_ID_JOYPAD_X:     return key_down[KEY_LEFTCTRL];
        case RETRO_DEVICE_ID_JOYPAD_Y:     return key_down[KEY_LEFTALT];
        case RETRO_DEVICE_ID_JOYPAD_START: return key_down[KEY_ESC];
        case RETRO_DEVICE_ID_JOYPAD_SELECT:return key_down[KEY_TAB];
        case RETRO_DEVICE_ID_JOYPAD_L:     return key_down[KEY_Q];
        case RETRO_DEVICE_ID_JOYPAD_R:     return key_down[KEY_P];
        default: return 0;
    }
}

/* ── audio ───────────────────────────────────────────────────────────────── */

static void audio_start(void)
{
    int p[2];
    char rate[32];

    if (pipe(p) < 0) {
        fail("cannot create audio pipe: %s", strerror(errno));
        return;
    }
    audio_pid = fork();
    if (audio_pid < 0) {
        fail("cannot start aplay: %s", strerror(errno));
        close(p[0]);
        close(p[1]);
        audio_pid = -1;
        return;
    }
    if (audio_pid == 0) {
        dup2(p[0], STDIN_FILENO);
        close(p[0]);
        close(p[1]);
        snprintf(rate, sizeof(rate), "%u", audio_rate);
        execlp("aplay", "aplay", "-q", "-f", "S16_LE", "-c", "2",
               "-r", rate, NULL);
        _exit(127);
    }
    close(p[0]);
    audio_fd = p[1];
    fcntl(audio_fd, F_SETFL, O_NONBLOCK);
}

static void audio_stop(void)
{
    if (audio_fd >= 0) {
        close(audio_fd);
        audio_fd = -1;
    }
    if (audio_pid > 0) {
        int status;
        kill(audio_pid, SIGTERM);
        waitpid(audio_pid, &status, 0);
        audio_pid = -1;
    }
}

static void audio_sample(int16_t left, int16_t right)
{
    int16_t frame[2] = {left, right};
    if (audio_fd >= 0) {
        ssize_t n = write(audio_fd, frame, sizeof(frame));
        (void)n;
    }
}

static size_t audio_batch(const int16_t *data, size_t frames)
{
    size_t bytes = frames * 4u;
    if (audio_fd >= 0) {
        ssize_t n = write(audio_fd, data, bytes);
        if (n > 0)
            return (size_t)n / 4u;
    }
    return frames;
}

/* ── libretro environment ────────────────────────────────────────────────── */

static bool environ_cb(unsigned cmd, void *data)
{
    switch (cmd) {
        case RETRO_ENVIRONMENT_GET_OVERSCAN: {
            bool *value = data;
            *value = false;
            return true;
        }
        case RETRO_ENVIRONMENT_GET_CAN_DUPE: {
            bool *value = data;
            *value = true;
            return true;
        }
        case RETRO_ENVIRONMENT_SET_PIXEL_FORMAT: {
            const enum retro_pixel_format *format = data;
            return format && *format == RETRO_PIXEL_FORMAT_RGB565;
        }
        case RETRO_ENVIRONMENT_SET_MESSAGE:
        case RETRO_ENVIRONMENT_SET_PERFORMANCE_LEVEL:
        case RETRO_ENVIRONMENT_SET_VARIABLES:
        case RETRO_ENVIRONMENT_SET_GEOMETRY:
            return true;
        case RETRO_ENVIRONMENT_SHUTDOWN:
            want_quit = 1;
            return true;
        case RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY:
        case RETRO_ENVIRONMENT_GET_SAVE_DIRECTORY:
            *(const char **)data = save_dir;
            return true;
        case RETRO_ENVIRONMENT_GET_LIBRETRO_PATH:
            *(const char **)data = core_path;
            return true;
        case RETRO_ENVIRONMENT_GET_VARIABLE: {
            struct retro_variable *var = data;
            if (var)
                var->value = NULL;
            return false;
        }
        case RETRO_ENVIRONMENT_GET_VARIABLE_UPDATE: {
            bool *value = data;
            *value = false;
            return true;
        }
        case RETRO_ENVIRONMENT_GET_INPUT_DEVICE_CAPABILITIES: {
            uint64_t *caps = data;
            *caps = 1ull << RETRO_DEVICE_JOYPAD;
            return true;
        }
        case RETRO_ENVIRONMENT_SET_INPUT_DESCRIPTORS:
        case RETRO_ENVIRONMENT_SET_CONTROLLER_INFO:
            return false;
        default:
            return false;
    }
}

/* ── core loading ────────────────────────────────────────────────────────── */

static void *core_handle;
static void (*fn_retro_set_environment)(retro_environment_t);
static void (*fn_retro_set_video_refresh)(retro_video_refresh_t);
static void (*fn_retro_set_audio_sample)(retro_audio_sample_t);
static void (*fn_retro_set_audio_sample_batch)(retro_audio_sample_batch_t);
static void (*fn_retro_set_input_poll)(retro_input_poll_t);
static void (*fn_retro_set_input_state)(retro_input_state_t);
static void (*fn_retro_init)(void);
static void (*fn_retro_deinit)(void);
static void (*fn_retro_run)(void);
static bool (*fn_retro_load_game)(const struct retro_game_info *);
static void (*fn_retro_unload_game)(void);
static void (*fn_retro_get_system_av_info)(struct retro_system_av_info *);

#define LOAD_CORE_SYM(name) do {                                           \
    void *sym = dlsym(core_handle, #name);                                 \
    memcpy(&fn_##name, &sym, sizeof(sym));                                 \
    if (!fn_##name) {                                                      \
        fail("core is missing " #name);                                    \
        return -1;                                                         \
    }                                                                      \
} while (0)

static int core_open(const char *path)
{
    core_handle = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!core_handle) {
        fail("cannot load core %s: %s", path, dlerror());
        return -1;
    }
    LOAD_CORE_SYM(retro_set_environment);
    LOAD_CORE_SYM(retro_set_video_refresh);
    LOAD_CORE_SYM(retro_set_audio_sample);
    LOAD_CORE_SYM(retro_set_audio_sample_batch);
    LOAD_CORE_SYM(retro_set_input_poll);
    LOAD_CORE_SYM(retro_set_input_state);
    LOAD_CORE_SYM(retro_init);
    LOAD_CORE_SYM(retro_deinit);
    LOAD_CORE_SYM(retro_run);
    LOAD_CORE_SYM(retro_load_game);
    LOAD_CORE_SYM(retro_unload_game);
    LOAD_CORE_SYM(retro_get_system_av_info);

    fn_retro_set_environment(environ_cb);
    fn_retro_set_video_refresh(video_refresh);
    fn_retro_set_audio_sample(audio_sample);
    fn_retro_set_audio_sample_batch(audio_batch);
    fn_retro_set_input_poll(input_poll);
    fn_retro_set_input_state(input_state);
    return 0;
}

#undef LOAD_CORE_SYM

static int run_game(const char *rom)
{
    struct retro_system_av_info av;
    struct retro_game_info info;
    struct timespec next;
    struct timespec combo;
    int64_t frame_ns;

    memset(&av, 0, sizeof(av));
    memset(&combo, 0, sizeof(combo));
    memset(&info, 0, sizeof(info));
    info.path = rom;
    info.data = NULL;
    info.size = 0;

    fn_retro_init();
    if (!fn_retro_load_game(&info)) {
        fail("core could not load %s", rom);
        fn_retro_deinit();
        return 1;
    }
    fn_retro_get_system_av_info(&av);
    if (av.timing.sample_rate > 0)
        audio_rate = (unsigned)av.timing.sample_rate;
    audio_start();
    frame_ns = av.timing.fps > 0 ?
        (int64_t)(1000000000.0 / av.timing.fps) : 16666667LL;
    if (frame_ns < 8000000LL)
        frame_ns = 8000000LL;
    clock_gettime(CLOCK_MONOTONIC, &next);

    while (!want_quit) {
        input_poll();
        if (key_down[KEY_ESC] && key_down[KEY_ENTER]) {
            struct timespec now;
            clock_gettime(CLOCK_MONOTONIC, &now);
            if (combo.tv_sec == 0) {
                combo = now;
            } else if (((int64_t)(now.tv_sec - combo.tv_sec) * 1000000000LL +
                        now.tv_nsec - combo.tv_nsec) > EXIT_HOLD_NS) {
                break;
            }
        } else {
            memset(&combo, 0, sizeof(combo));
        }
        fn_retro_run();
        next.tv_nsec += frame_ns;
        while (next.tv_nsec >= 1000000000LL) {
            next.tv_sec++;
            next.tv_nsec -= 1000000000LL;
        }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
    }

    audio_stop();
    fn_retro_unload_game();
    fn_retro_deinit();
    return 0;
}

static void make_dirs(const char *rom)
{
    static char sys[512];
    static char sav[520];
    const char *slash = strrchr(rom, '/');
    size_t len = slash ? (size_t)(slash - rom) : 1u;

    if (len >= sizeof(sys) - 7u)
        len = sizeof(sys) - 7u;
    memcpy(sys, rom, len);
    sys[len] = '\0';
    snprintf(sav, sizeof(sav), "%s/saves", sys);
    mkdir(sys, 0755);
    mkdir(sav, 0755);
    system_dir = sys;
    save_dir = sav;
}

int main(int argc, char **argv)
{
    const char *fb = getenv("DARKCARD_FB");
    const char *core = getenv("DARKCARD_LIBRETRO_CORE");
    const char *rom;

    if (argc != 2) {
        fail("usage: %s <rom>", argv[0]);
        return 2;
    }
    rom = argv[1];
    core_path = core ? core : core_path;
    make_dirs(rom);

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

    if (fb_open(fb ? fb : FB_PATH_DEFAULT) < 0)
        return 1;
    if (keyboard_open() < 0) {
        fb_close();
        return 1;
    }
    if (core_open(core_path) < 0) {
        keyboard_close();
        fb_close();
        return 1;
    }
    int status = run_game(rom);
    keyboard_close();
    fb_close();
    if (core_handle)
        dlclose(core_handle);
    return status;
}
