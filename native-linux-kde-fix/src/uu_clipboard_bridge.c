/* 在 UU 的 X display 与桌面剪贴板之间双向桥接 CLIPBOARD。
 *
 * 当前原生 Linux 版 UU GUI 运行在 XWayland，桌面应用使用原生 Wayland 剪贴板。
 * KDE 下直接监听 ext-data-control-v1：KWin 仅在 X11 窗口获得焦点时把原生复制
 * 暴露给 Xwayland；XFixes 是其他合成器的兜底，也是发往桌面的方向。任一侧换
 * owner 时取回本桥认识的格式（UTF-8 文本、文件列表、PNG）供给另一侧。较新的
 * 变化优先，对方已持有的内容不再供给，两侧不会回声。显式双 display 模式用于
 * 测试；--auto/--native-x11 在当前用户 Xwayland 上共用同一个 display。断开后
 * 由监督循环重连。日志只记格式大小与摘要，不记剪贴板内容。 */
#define _GNU_SOURCE

#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/extensions/Xfixes.h>
#include <wayland-client.h>
#include "ext-data-control-v1-client.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* 一个格式必须由单个 X 请求承载；Xwayland 与 Xvfb 都接受 16 MB。 */
#define MAX_FORMAT_BYTES (12u << 20)
#define TRANSFER_TIMEOUT_MS 5000
#define RETRY_SECONDS 2
#define MAX_WAYLAND_MIMES 256

/* 在 display 之间复制的目标名；atom 按 X 服务器分别解析。 */
static const char *const copied_targets[] = {
    "UTF8_STRING", "text/uri-list", "x-special/gnome-copied-files", "image/png",
};
#define MAX_FORMATS 4

/* 原生文本服务会短暂占用桌面剪贴板来粘贴手机文本，并用此目标标记这次
 * selection；它不是一次复制。 */
#define TRANSIENT_TARGET "application/x-uurb-transient"
#define BRIDGE_TARGET "application/x-uurb-clipboard-bridge"

struct format {
    char name[48];
    unsigned char *data;
    size_t size;
};

struct wayland_offer {
    struct ext_data_control_offer_v1 *proxy;
    char mime_types[MAX_WAYLAND_MIMES][96];
    int mime_count;
};

struct wayland_clipboard {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_seat *seat;
    struct ext_data_control_manager_v1 *manager;
    struct ext_data_control_device_v1 *device;
    struct wayland_offer *offer;
    struct side *desktop;
    uint64_t generation;
    uint32_t seat_name, manager_name;
    int ready, failed;
};

struct side {
    const char *label;
    char display_name[64];
    char authority[4096];
    Display *display;
    Window window;
    int xfixes_event;
    struct side *other;
    Atom clipboard, targets, incr, timestamp, transfer;
    /* 本侧当前作为 CLIPBOARD owner 供给的格式。 */
    struct format formats[MAX_FORMATS];
    int format_count;
    Time owned_since;
    int64_t offered_ms;
    /* 本侧已知持有内容的摘要；0 表示未知。 */
    uint64_t holds;
    /* 尚未复制的最新 owner 变化；更新的一次会取代它。 */
    int pending;
    int pending_native;
    Window pending_owner;
    Time pending_time;
    int64_t pending_ms;
};

static struct wayland_clipboard wayland_clipboard;
static int native_x11_only;
static int64_t now_ms(void);

static void wayland_offer_mime(void *data, struct ext_data_control_offer_v1 *offer,
                               const char *mime_type)
{
    struct wayland_offer *record = data;

    (void)offer;
    if (record->mime_count < MAX_WAYLAND_MIMES && strlen(mime_type) < sizeof(record->mime_types[0]))
        snprintf(record->mime_types[record->mime_count++], sizeof(record->mime_types[0]), "%s", mime_type);
}

static const struct ext_data_control_offer_v1_listener wayland_offer_listener = {
    .offer = wayland_offer_mime,
};

static void wayland_data_offer(void *data, struct ext_data_control_device_v1 *device,
                               struct ext_data_control_offer_v1 *offer)
{
    struct wayland_clipboard *clipboard = data;
    struct wayland_offer *record = calloc(1, sizeof(*record));

    (void)device;
    if (record == NULL) {
        clipboard->failed = 1;
        ext_data_control_offer_v1_destroy(offer);
        return;
    }
    record->proxy = offer;
    ext_data_control_offer_v1_add_listener(offer, &wayland_offer_listener, record);
}

static void destroy_wayland_offer(struct wayland_offer *offer)
{
    if (offer != NULL) {
        ext_data_control_offer_v1_destroy(offer->proxy);
        free(offer);
    }
}

static void wayland_selection(void *data, struct ext_data_control_device_v1 *device,
                              struct ext_data_control_offer_v1 *offer)
{
    struct wayland_clipboard *clipboard = data;
    struct side *desktop = clipboard->desktop;

    (void)device;
    destroy_wayland_offer(clipboard->offer);
    clipboard->offer = offer != NULL ? ext_data_control_offer_v1_get_user_data(offer) : NULL;
    clipboard->generation++;
    desktop->pending_native = 1;
    desktop->pending = offer != NULL;
    desktop->pending_owner = None;
    desktop->pending_time = CurrentTime;
    desktop->pending_ms = now_ms();
    if (offer == NULL)
        desktop->holds = 0;
}

static void wayland_finished(void *data, struct ext_data_control_device_v1 *device)
{
    struct wayland_clipboard *clipboard = data;

    clipboard->failed = 1;
    (void)device;
}

static void wayland_primary_selection(void *data, struct ext_data_control_device_v1 *device,
                                     struct ext_data_control_offer_v1 *offer)
{
    (void)data;
    (void)device;
    if (offer != NULL)
        destroy_wayland_offer(ext_data_control_offer_v1_get_user_data(offer));
}

static const struct ext_data_control_device_v1_listener wayland_device_listener = {
    .data_offer = wayland_data_offer,
    .selection = wayland_selection,
    .finished = wayland_finished,
    .primary_selection = wayland_primary_selection,
};

static void wayland_global(void *data, struct wl_registry *registry, uint32_t name,
                           const char *interface, uint32_t version)
{
    struct wayland_clipboard *clipboard = data;

    (void)version;
    if (strcmp(interface, wl_seat_interface.name) == 0 && clipboard->seat == NULL) {
        clipboard->seat_name = name;
        clipboard->seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
    } else if (strcmp(interface, ext_data_control_manager_v1_interface.name) == 0 &&
             clipboard->manager == NULL) {
        clipboard->manager_name = name;
        clipboard->manager = wl_registry_bind(registry, name,
            &ext_data_control_manager_v1_interface, 1);
    }
}

static void wayland_global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    struct wayland_clipboard *clipboard = data;

    (void)registry;
    if (name == clipboard->seat_name || name == clipboard->manager_name)
        clipboard->failed = 1;
}

static const struct wl_registry_listener wayland_registry_listener = {
    .global = wayland_global,
    .global_remove = wayland_global_remove,
};

static int open_wayland_clipboard(struct side *desktop)
{
    struct wayland_clipboard *clipboard = &wayland_clipboard;

    if (getenv("UURB_CLIPBOARD_WAYLAND") != NULL &&
        strcmp(getenv("UURB_CLIPBOARD_WAYLAND"), "0") == 0)
        return 0;
    clipboard->display = wl_display_connect(NULL);
    if (clipboard->display == NULL)
        return 0;
    clipboard->registry = wl_display_get_registry(clipboard->display);
    clipboard->desktop = desktop;
    wl_registry_add_listener(clipboard->registry, &wayland_registry_listener, clipboard);
    if (wl_display_roundtrip(clipboard->display) < 0 || clipboard->manager == NULL ||
        clipboard->seat == NULL)
        goto unavailable;
    clipboard->device = ext_data_control_manager_v1_get_data_device(clipboard->manager,
                                                                    clipboard->seat);
    ext_data_control_device_v1_add_listener(clipboard->device, &wayland_device_listener, clipboard);
    if (wl_display_roundtrip(clipboard->display) < 0 || clipboard->failed)
        goto unavailable;
    clipboard->ready = 1;
    return 1;

unavailable:
    /* roundtrip 期间可能已收到 data_offer；丢弃 wl_display 前先释放，
     * 避免反复重连时泄漏。 */
    destroy_wayland_offer(clipboard->offer);
    wl_display_disconnect(clipboard->display);
    memset(clipboard, 0, sizeof(*clipboard));
    return 0;
}

static volatile sig_atomic_t stop_requested;

static void handle_stop(int signal_number)
{
    (void)signal_number;
    stop_requested = 1;
}

static int64_t now_ms(void)
{
    struct timespec now;

    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static void log_line(const char *format, ...)
{
    struct timeval now;
    char stamp[32];
    va_list arguments;

    gettimeofday(&now, NULL);
    strftime(stamp, sizeof(stamp), "%F %T", localtime(&now.tv_sec));
    fprintf(stderr, "%s.%03ld clipboard ", stamp, (long)(now.tv_usec / 1000));
    va_start(arguments, format);
    vfprintf(stderr, format, arguments);
    va_end(arguments);
    fputc('\n', stderr);
    fflush(stderr);
}

static size_t read_cmdline(pid_t pid, char *buffer, size_t size)
{
    char path[64];
    FILE *file;
    size_t length;

    snprintf(path, sizeof(path), "/proc/%d/cmdline", (int)pid);
    file = fopen(path, "re");
    if (file == NULL)
        return 0;
    length = fread(buffer, 1, size - 1, file);
    fclose(file);
    buffer[length] = '\0';
    return length;
}

static int parse_xwayland_cmdline(const char *cmdline, size_t length, struct side *desktop)
{
    char *argument = (char *)cmdline + strlen(cmdline) + 1;
    char *previous = NULL;

    desktop->display_name[0] = desktop->authority[0] = '\0';
    while (argument < cmdline + length) {
        if (argument[0] == ':' && desktop->display_name[0] == '\0' &&
            strlen(argument) < sizeof(desktop->display_name))
            strcpy(desktop->display_name, argument);
        if (previous != NULL && strcmp(previous, "-auth") == 0 &&
            strlen(argument) < sizeof(desktop->authority))
            strcpy(desktop->authority, argument);
        previous = argument;
        argument += strlen(argument) + 1;
    }
    return desktop->display_name[0] != '\0';
}

/* 不依赖 UU 进程：从 /proc 查找当前用户的 Xwayland 显示与 -auth 路径。 */
static int discover_desktop_display(struct side *desktop)
{
    DIR *processes = opendir("/proc");
    struct dirent *entry;
    int found = 0;

    if (processes == NULL)
        return 0;
    while ((entry = readdir(processes)) != NULL && !found) {
        char cmdline[8192], proc_path[64];
        struct stat info;
        pid_t pid = (pid_t)strtol(entry->d_name, NULL, 10);
        size_t length;
        const char *basename;

        if (pid <= 0)
            continue;
        snprintf(proc_path, sizeof(proc_path), "/proc/%d", (int)pid);
        if (stat(proc_path, &info) != 0 || info.st_uid != getuid())
            continue;
        length = read_cmdline(pid, cmdline, sizeof(cmdline));
        if (length == 0)
            continue;
        basename = strrchr(cmdline, '/') ? strrchr(cmdline, '/') + 1 : cmdline;
        if (strcmp(basename, "Xwayland") == 0)
            found = parse_xwayland_cmdline(cmdline, length, desktop);
    }
    closedir(processes);
    return found;
}

static int open_side(struct side *side)
{
    int error_base;

    if (side->authority[0] != '\0')
        setenv("XAUTHORITY", side->authority, 1);
    side->display = XOpenDisplay(side->display_name);
    if (side->display == NULL)
        return 0;
    if (!XFixesQueryExtension(side->display, &side->xfixes_event, &error_base)) {
        XCloseDisplay(side->display);
        side->display = NULL;
        return 0;
    }
    side->clipboard = XInternAtom(side->display, "CLIPBOARD", False);
    side->targets = XInternAtom(side->display, "TARGETS", False);
    side->incr = XInternAtom(side->display, "INCR", False);
    side->timestamp = XInternAtom(side->display, "TIMESTAMP", False);
    side->transfer = XInternAtom(side->display, "UURB_CLIPBOARD", False);
    side->window = XCreateSimpleWindow(side->display, DefaultRootWindow(side->display),
                                       -10, -10, 1, 1, 0, 0, 0);
    if (side->window == None) {
        XCloseDisplay(side->display);
        side->display = NULL;
        return 0;
    }
    XSelectInput(side->display, side->window, PropertyChangeMask);
    XFixesSelectSelectionInput(side->display, side->window, side->clipboard,
                               XFixesSetSelectionOwnerNotifyMask);
    XFlush(side->display);
    return 1;
}

static void clear_formats(struct side *side)
{
    for (int index = 0; index < side->format_count; index++)
        free(side->formats[index].data);
    side->format_count = 0;
}

static const struct format *find_format_in(const struct format *formats, int count,
                                           const char *name)
{
    for (int index = 0; index < count; index++)
        if (strcmp(formats[index].name, name) == 0)
            return &formats[index];
    return NULL;
}

static void answer_request(struct side *side, XSelectionRequestEvent *request)
{
    Display *display = side->display;
    XSelectionEvent reply;
    Atom property = request->property != None ? request->property : request->target;
    char *name;

    memset(&reply, 0, sizeof(reply));
    reply.type = SelectionNotify;
    reply.requestor = request->requestor;
    reply.selection = request->selection;
    reply.target = request->target;
    reply.time = request->time;
    reply.property = None;
    if (request->selection == side->clipboard && side->format_count > 0) {
        if (request->target == side->targets) {
            Atom offered[MAX_FORMATS + 4];
            int count = 0;

            offered[count++] = side->targets;
            offered[count++] = side->timestamp;
            for (int index = 0; index < side->format_count; index++)
                offered[count++] = XInternAtom(display, side->formats[index].name, False);
            if (find_format_in(side->formats, side->format_count, "UTF8_STRING"))
                offered[count++] = XInternAtom(display, "text/plain;charset=utf-8", False);
            if (wayland_clipboard.ready && (native_x11_only || side == wayland_clipboard.desktop))
                offered[count++] = XInternAtom(display, BRIDGE_TARGET, False);
            XChangeProperty(display, request->requestor, property, XA_ATOM, 32,
                            PropModeReplace, (unsigned char *)offered, count);
            reply.property = property;
        } else if (request->target == side->timestamp) {
            long owned_since = (long)side->owned_since;

            XChangeProperty(display, request->requestor, property, XA_INTEGER, 32,
                            PropModeReplace, (unsigned char *)&owned_since, 1);
            reply.property = property;
        } else if ((name = XGetAtomName(display, request->target)) != NULL) {
            const struct format *format = find_format_in(
                side->formats, side->format_count,
                strcmp(name, "text/plain;charset=utf-8") == 0 ? "UTF8_STRING" : name);

            if (strcmp(name, BRIDGE_TARGET) == 0 && wayland_clipboard.ready &&
                (native_x11_only || side == wayland_clipboard.desktop)) {
                XChangeProperty(display, request->requestor, property, request->target, 8,
                                PropModeReplace, (unsigned char *)"", 0);
                reply.property = property;
            } else if (format != NULL) {
                XChangeProperty(display, request->requestor, property, request->target, 8,
                                PropModeReplace, format->data, (int)format->size);
                reply.property = property;
            }
            XFree(name);
        }
    }
    XSendEvent(display, request->requestor, False, NoEventMask, (XEvent *)&reply);
    XFlush(display);
}

/* 在没有传输等待时处理 `side` 的一个事件：应答请求，并记下最新的
 * 外部 owner 供主循环使用。 */
static void service_event(struct side *side, XEvent *event)
{
    if (event->type == side->xfixes_event + XFixesSelectionNotify) {
        /* 原生 UU 与桌面共用同一个 X 服务器：只复制原生 Wayland 的 owner
         * 变化，X11 复制已直接到达 UU。 */
        if (native_x11_only) {
            XFixesSelectionNotifyEvent *notify = (XFixesSelectionNotifyEvent *)event;
            if (notify->owner == side->window)
                side->owned_since = notify->selection_timestamp;
            return;
        }
        XFixesSelectionNotifyEvent *notify = (XFixesSelectionNotifyEvent *)event;

        if (notify->owner == side->window) {
            side->owned_since = notify->selection_timestamp;
        } else if (notify->owner != None &&
                   !(wayland_clipboard.ready && side == wayland_clipboard.desktop)) {
            side->pending = 1;
            side->pending_native = 0;
            side->pending_owner = notify->owner;
            side->pending_time = notify->selection_timestamp;
            side->pending_ms = now_ms();
        }
    } else if (event->type == SelectionRequest) {
        answer_request(side, &event->xselectionrequest);
    } else if (event->type == SelectionClear) {
        clear_formats(side);
        side->holds = 0;
    }
}

/* 每次 poll 都配对一次 Wayland prepare/read，等待 X selection 或原生
 * 数据管道时也一样；两个 X display 始终得到服务。 */
static int poll_sides(struct side *side, int extra_fd, int timeout)
{
    struct wayland_clipboard *clipboard = &wayland_clipboard;
    struct pollfd descriptors[4] = {
        {.fd = ConnectionNumber(side->display), .events = POLLIN},
        {.fd = ConnectionNumber(side->other->display), .events = POLLIN},
        {.fd = extra_fd, .events = POLLIN},
        {.fd = -1, .events = POLLIN},
    };
    int result;
    uint64_t generation = clipboard->generation;

    if (clipboard->ready) {
        /* 限制分发循环：合成器持续排队事件时不能空转，必须回到 poll()。 */
        for (int guard = 0; wl_display_prepare_read(clipboard->display) != 0; guard++) {
            if (wl_display_dispatch_pending(clipboard->display) < 0 || guard >= 64)
                return -1;
        }
        descriptors[3].fd = wl_display_get_fd(clipboard->display);
        if (wl_display_flush(clipboard->display) < 0 && errno == EAGAIN)
            descriptors[3].events |= POLLOUT;
        if (generation != clipboard->generation)
            timeout = 0;
    }
    result = poll(descriptors, 4, timeout);
    if (clipboard->ready) {
        if (result > 0 && (descriptors[3].revents & POLLIN)) {
            if (wl_display_read_events(clipboard->display) < 0)
                return -1;
        } else {
            wl_display_cancel_read(clipboard->display);
        }
        /* 套接字排空后重试因 EAGAIN 延后的写入，否则要再等一整轮 poll。 */
        if (result > 0 && (descriptors[3].revents & POLLOUT))
            wl_display_flush(clipboard->display);
    }
    for (int index = 0; index < 4; index++)
        if (index != 2 && descriptors[index].revents & (POLLERR | POLLHUP | POLLNVAL))
            return -1;
    return result < 0 && errno != EINTR ? -1 : 0;
}

/* 同时服务两个 display，直到 `side` 的窗口收到 `type` 事件。 */
static int wait_event(struct side *side, int type, XEvent *event, int64_t deadline)
{
    struct side *sides[2] = {side, side->other};

    while (!stop_requested) {
        int64_t remaining;

        if (wayland_clipboard.ready &&
            wl_display_dispatch_pending(wayland_clipboard.display) < 0)
            return 0;

        for (int index = 0; index < 2; index++) {
            while (XPending(sides[index]->display)) {
                XNextEvent(sides[index]->display, event);
                if (index == 0 && event->type == type && event->xany.window == side->window)
                    return 1;
                service_event(sides[index], event);
            }
        }
        remaining = deadline - now_ms();
        if (remaining <= 0)
            return 0;
        if (poll_sides(side, -1, (int)remaining) < 0)
            return 0;
    }
    return 0;
}

/* Xlib 为 `items` 个 `format` 数据返回的字节数：32 位项以 long 返回。 */
static size_t property_bytes(unsigned long items, int format)
{
    return items * (format == 32 ? sizeof(long) : (size_t)(format / 8));
}

/* 从 `side` 以 `target` 取回 CLIPBOARD。 */
static unsigned char *fetch_target(struct side *side, Time when, Atom target, size_t *size)
{
    Display *display = side->display;
    int64_t deadline = now_ms() + TRANSFER_TIMEOUT_MS;
    unsigned char *result = NULL;
    XEvent event;
    Atom type;
    int format;
    unsigned long items, remaining;
    unsigned char *data = NULL;

    *size = 0;
    XDeleteProperty(display, side->window, side->transfer);
    XConvertSelection(display, side->clipboard, target, side->transfer, side->window, when);
    XFlush(display);
    /* 早先超时请求的回复仍可能到达。 */
    do {
        if (!wait_event(side, SelectionNotify, &event, deadline))
            return NULL;
    } while (event.xselection.selection != side->clipboard || event.xselection.target != target);
    if (event.xselection.property == None)
        return NULL;
    if (XGetWindowProperty(display, side->window, side->transfer, 0, MAX_FORMAT_BYTES / 4 + 1,
                           True, AnyPropertyType, &type, &format, &items, &remaining,
                           &data) != Success)
        return NULL;
    if (type == side->incr) {
        /* 分块传输：每个 PropertyNewValue 携带下一块。 */
        XFree(data);
        XFlush(display);
        for (;;) {
            size_t chunk;
            /* 每块 INCR 单独计时，分多块的大传输不会被最初的 5 秒期限打断。 */
            deadline = now_ms() + TRANSFER_TIMEOUT_MS;

            do {
                if (!wait_event(side, PropertyNotify, &event, deadline)) {
                    free(result);
                    return NULL;
                }
            } while (event.xproperty.atom != side->transfer ||
                     event.xproperty.state != PropertyNewValue);
            if (XGetWindowProperty(display, side->window, side->transfer, 0,
                                   MAX_FORMAT_BYTES / 4 + 1, True, AnyPropertyType, &type,
                                   &format, &items, &remaining, &data) != Success) {
                free(result);
                return NULL;
            }
            XFlush(display);
            chunk = property_bytes(items, format);
            if (chunk == 0) {
                XFree(data);
                return result;
            }
            if (*size + chunk > MAX_FORMAT_BYTES) {
                XFree(data);
                free(result);
                return NULL;
            }
            unsigned char *grown = realloc(result, *size + chunk + 1);
            if (grown == NULL) {
                XFree(data);
                free(result);
                return NULL;
            }
            result = grown;
            memcpy(result + *size, data, chunk);
            *size += chunk;
            result[*size] = '\0';
            XFree(data);
        }
    }
    if (remaining == 0 && property_bytes(items, format) <= MAX_FORMAT_BYTES) {
        items = property_bytes(items, format);
        result = malloc(items + 1);
        if (result == NULL) {
            XFree(data);
            return NULL;
        }
        memcpy(result, data, items);
        result[items] = '\0';
        *size = items;
    }
    XFree(data);
    return result;
}

/* 按名字列出 `side` 上 CLIPBOARD 的目标。 */
static int fetch_target_names(struct side *side, Time when, char names[][48], int max)
{
    size_t size;
    unsigned char *atoms = fetch_target(side, when, side->targets, &size);
    int count = 0;

    if (atoms == NULL)
        return 0;
    for (size_t index = 0; index < size / sizeof(long) && count < max; index++) {
        char *name = XGetAtomName(side->display, (Atom)((unsigned long *)(void *)atoms)[index]);

        if (name != NULL && strlen(name) < 48)
            strcpy(names[count++], name);
        if (name != NULL)
            XFree(name);
    }
    free(atoms);
    return count;
}

/* 由 text/uri-list（"URI\r\n"、'#' 注释）生成 "copy\nURI\nURI"。 */
static struct format copied_files_from_uris(const struct format *uris)
{
    struct format result = {.name = "x-special/gnome-copied-files"};
    const unsigned char *line = uris->data, *end = uris->data + uris->size;

    result.data = malloc(uris->size + 5);
    if (result.data == NULL)
        return result;
    memcpy(result.data, "copy", 4);
    result.size = 4;
    while (line < end) {
        const unsigned char *next = memchr(line, '\n', (size_t)(end - line));
        const unsigned char *stop = next != NULL ? next : end;

        if (stop > line && stop[-1] == '\r')
            stop--;
        if (stop > line && line[0] != '#') {
            result.data[result.size++] = '\n';
            memcpy(result.data + result.size, line, (size_t)(stop - line));
            result.size += (size_t)(stop - line);
        }
        line = next != NULL ? next + 1 : end;
    }
    return result;
}

/* 由 "copy\nURI\nURI"（或 "cut"）生成 "URI\r\nURI\r\n"。 */
static struct format uris_from_copied_files(const struct format *files)
{
    struct format result = {.name = "text/uri-list"};
    const unsigned char *end = files->data + files->size;
    const unsigned char *line = memchr(files->data, '\n', files->size);

    result.data = malloc(files->size * 2 + 1);
    if (result.data == NULL)
        return result;
    result.size = 0;
    line = line != NULL ? line + 1 : end;
    while (line < end) {
        const unsigned char *next = memchr(line, '\n', (size_t)(end - line));
        const unsigned char *stop = next != NULL ? next : end;

        if (stop > line && stop[-1] == '\r')
            stop--;
        if (stop > line) {
            memcpy(result.data + result.size, line, (size_t)(stop - line));
            result.size += (size_t)(stop - line);
            memcpy(result.data + result.size, "\r\n", 2);
            result.size += 2;
        }
        line = next != NULL ? next + 1 : end;
    }
    return result;
}

/* 对名字与字节做 FNV-1a；0 保留表示“未知”。 */
static uint64_t formats_digest(const struct format *formats, int count)
{
    uint64_t hash = 0xcbf29ce484222325ull;

    for (int index = 0; index < count; index++) {
        const unsigned char *parts[2] = {(const unsigned char *)formats[index].name,
                                         formats[index].data};
        size_t sizes[2] = {strlen(formats[index].name) + 1, formats[index].size};

        for (int part = 0; part < 2; part++)
            for (size_t byte = 0; byte < sizes[part]; byte++)
                hash = (hash ^ parts[part][byte]) * 0x100000001b3ull;
    }
    return hash != 0 ? hash : 1;
}

static void describe_formats(const struct format *formats, int count, char *text, size_t size)
{
    size_t used = 0;

    text[0] = '\0';
    for (int index = 0; index < count && used < size; index++)
        used += (size_t)snprintf(text + used, size - used, " %s=%zu", formats[index].name,
                                 formats[index].size);
}

static void free_formats(struct format *formats, int count)
{
    for (int index = 0; index < count; index++)
        free(formats[index].data);
}

static void offer_formats(struct side *side, struct format *formats, int count, uint64_t digest)
{
    clear_formats(side);
    memcpy(side->formats, formats, sizeof(*formats) * (size_t)count);
    side->format_count = count;
    side->holds = digest;
    side->offered_ms = now_ms();
    XSetSelectionOwner(side->display, side->clipboard, side->window, CurrentTime);
    XFlush(side->display);
}

static int wayland_target_names(char names[][48], int maximum);
static const char *wayland_mime_for_target(const char *target);
static unsigned char *receive_wayland_data(struct side *source, const char *target,
                                           uint64_t generation, size_t *size);

/* 把 `source` 最新的 owner 变化复制到另一侧。 */
static void copy_change(struct side *source)
{
    struct side *target = source->other;
    Time when = source->pending_time;
    Window owner = source->pending_owner;
    int64_t changed_ms = source->pending_ms;
    char names[256][48], sizes[256];
    struct format formats[MAX_FORMATS];
    int available, count = 0;
    uint64_t digest;
    int native = source->pending_native;
    uint64_t generation = wayland_clipboard.generation;

    source->pending = 0;
    if (native && wayland_mime_for_target(BRIDGE_TARGET) != NULL)
        return;
    /* 此变化比其他侧排队的变化都新。 */
    if (target->pending && target->pending_ms <= changed_ms)
        target->pending = 0;
    available = native ? wayland_target_names(names, 256) : fetch_target_names(source, when, names, 256);
    for (int index = 0; index < available; index++) {
        if (strcmp(names[index], TRANSIENT_TARGET) == 0) {
            log_line("transient on %s owner=0x%lx", source->label, owner);
            return;
        }
    }
    for (size_t wanted = 0; wanted < sizeof(copied_targets) / sizeof(copied_targets[0]); wanted++) {
        const char *name = copied_targets[wanted];
        int present = 0;

        for (int index = 0; index < available; index++)
            present |= strcmp(names[index], name) == 0;
        /* 有些 owner 不应答 TARGETS；文本仍值得尝试。 */
        if (!present && !(available == 0 && wanted == 0))
            continue;
        formats[count].data = native ? receive_wayland_data(source, name, generation, &formats[count].size)
            : fetch_target(source, when, XInternAtom(source->display, name, False), &formats[count].size);
        if (formats[count].data == NULL)
            continue;
        strcpy(formats[count].name, name);
        count++;
    }
    /* Nautilus 只从自己的文件列表粘贴文件；由 URI 派生该列表。 */
    if (count < MAX_FORMATS && find_format_in(formats, count, "text/uri-list") &&
        !find_format_in(formats, count, "x-special/gnome-copied-files")) {
        struct format derived = copied_files_from_uris(find_format_in(formats, count, "text/uri-list"));
        if (derived.data != NULL)
            formats[count++] = derived;
    }
    /* 桌面图标只提供 GNOME 列表；补充 UTF-8 URI 列表。 */
    if (count < MAX_FORMATS && find_format_in(formats, count, "x-special/gnome-copied-files") &&
        !find_format_in(formats, count, "text/uri-list")) {
        struct format derived = uris_from_copied_files(
            find_format_in(formats, count, "x-special/gnome-copied-files"));
        if (derived.data != NULL)
            formats[count++] = derived;
    }
    if (native && generation != wayland_clipboard.generation) {
        free_formats(formats, count);
        return;
    }
    if (count == 0) {
        source->holds = 0;
        log_line("unsupported on %s owner=0x%lx targets=%d", source->label, owner, available);
        return;
    }
    digest = formats_digest(formats, count);
    source->holds = digest;
    describe_formats(formats, count, sizes, sizeof(sizes));
    if (source->pending || (target->pending && target->pending_ms > changed_ms)) {
        /* 取回期间任一侧又发生变化；以新变化为准。 */
        free_formats(formats, count);
        log_line("superseded %s->%s owner=0x%lx digest=%08" PRIx32 "%s", source->label,
                 target->label, owner, (uint32_t)digest, sizes);
        return;
    }
    if (!target->pending && target->holds == digest) {
        free_formats(formats, count);
        log_line("unchanged %s->%s owner=0x%lx digest=%08" PRIx32 "%s", source->label,
                 target->label, owner, (uint32_t)digest, sizes);
        return;
    }
    target->pending = 0;
    offer_formats(target, formats, count, digest);
    /* since-offer：本桥供给后源侧多久发生变化；几毫秒说明是反应而非
     * 用户复制。 */
    log_line("copied %s->%s owner=0x%lx digest=%08" PRIx32 "%s after=%" PRId64
             "ms since-offer=%" PRId64 "ms",
             source->label, target->label, owner, (uint32_t)digest, sizes, now_ms() - changed_ms,
             source->offered_ms ? changed_ms - source->offered_ms : -1);
}

static const char *wayland_mime_for_target(const char *target)
{
    struct wayland_offer *offer = wayland_clipboard.offer;
    static const char *const text_mimes[] = {
        "text/plain;charset=utf-8", "text/plain;charset=UTF-8", "UTF8_STRING", "text/plain",
    };

    if (offer == NULL)
        return NULL;
    if (strcmp(target, "UTF8_STRING") == 0) {
        for (size_t wanted = 0; wanted < sizeof(text_mimes) / sizeof(text_mimes[0]); wanted++)
            for (int index = 0; index < offer->mime_count; index++)
                if (strcmp(offer->mime_types[index], text_mimes[wanted]) == 0)
                    return text_mimes[wanted];
    } else {
        for (int index = 0; index < offer->mime_count; index++)
            if (strcmp(offer->mime_types[index], target) == 0)
                return offer->mime_types[index];
    }
    return NULL;
}

static int wayland_target_names(char names[][48], int maximum)
{
    int count = 0;

    if (maximum > 0 && wayland_mime_for_target(TRANSIENT_TARGET) != NULL) {
        strcpy(names[count++], TRANSIENT_TARGET);
        return count;
    }
    for (size_t index = 0; index < sizeof(copied_targets) / sizeof(copied_targets[0]); index++)
        if (count < maximum && wayland_mime_for_target(copied_targets[index]) != NULL)
            strcpy(names[count++], copied_targets[index]);
    return count;
}

static unsigned char *receive_wayland_data(struct side *source, const char *target,
                                           uint64_t generation, size_t *size)
{
    struct wayland_clipboard *clipboard = &wayland_clipboard;
    const char *mime = wayland_mime_for_target(target);
    int descriptors[2];
    unsigned char *data = NULL;
    size_t used = 0, capacity = 0;
    int64_t deadline = now_ms() + TRANSFER_TIMEOUT_MS;

    if (mime == NULL || generation != clipboard->generation || pipe2(descriptors, O_CLOEXEC) != 0)
        return NULL;
    fcntl(descriptors[0], F_SETFL, O_NONBLOCK);
    ext_data_control_offer_v1_receive(clipboard->offer->proxy, mime, descriptors[1]);
    close(descriptors[1]);
    wl_display_flush(clipboard->display);
    while (!stop_requested) {
        struct side *sides[2] = {source, source->other};
        unsigned char chunk[16384];
        int64_t remaining;
        ssize_t count;

        if (wl_display_dispatch_pending(clipboard->display) < 0 || clipboard->failed ||
            generation != clipboard->generation)
            break;
        for (int index = 0; index < 2; index++) {
            XEvent event;
            while (XPending(sides[index]->display)) {
                XNextEvent(sides[index]->display, &event);
                service_event(sides[index], &event);
            }
        }
        count = read(descriptors[0], chunk, sizeof(chunk));
        if (count == 0) {
            *size = used;
            close(descriptors[0]);
            return data != NULL ? data : calloc(1, 1);
        }
        if (count < 0 && errno == EINTR)
            continue;
        if (count < 0 && errno == EAGAIN) {
            remaining = deadline - now_ms();
            if (remaining <= 0 || poll_sides(source, descriptors[0], (int)remaining) < 0)
                break;
            continue;
        }
        if (count < 0)
            break;
        if (used + (size_t)count > MAX_FORMAT_BYTES)
            break;
        if (used + (size_t)count > capacity) {
            size_t grown = capacity == 0 ? sizeof(chunk) : capacity * 2;
            unsigned char *next;
            while (grown < used + (size_t)count)
                grown *= 2;
            next = realloc(data, grown);
            if (next == NULL)
                break;
            data = next;
            capacity = grown;
        }
        memcpy(data + used, chunk, (size_t)count);
        used += (size_t)count;
    }
    close(descriptors[0]);
    free(data);
    return NULL;
}

/* 应答请求时 requestor 可能已消失，Xlib 默认处理会因 BadWindow
 * 退出；只有连接断开（I/O 错误处理）才应结束本 worker。 */
static int log_x_error(Display *display, XErrorEvent *error)
{
    (void)display;
    log_line("X error %d on request %d.%d resource 0x%lx ignored", error->error_code,
             error->request_code, error->minor_code, error->resourceid);
    return 0;
}

static int run_bridge(const char *uu_display, const char *desktop_display)
{
    struct side uu = {.label = "uu"}, desktop = {.label = "desktop"};

    if (uu_display != NULL && uu_display[0] != '\0') {
        snprintf(uu.display_name, sizeof(uu.display_name), "%s", uu_display);
        snprintf(desktop.display_name, sizeof(desktop.display_name), "%s", desktop_display);
    } else if (native_x11_only) {
        const char *configured = getenv("DISPLAY");

        if (configured != NULL && configured[0] != '\0') {
            snprintf(desktop.display_name, sizeof(desktop.display_name), "%s", configured);
        } else if (!discover_desktop_display(&desktop)) {
            log_line("bridge could not find desktop Xwayland display");
            return 3;
        }
        snprintf(uu.display_name, sizeof(uu.display_name), "%s", desktop.display_name);
        snprintf(uu.authority, sizeof(uu.authority), "%s", desktop.authority);
    } else {
        log_line("bridge requires --auto, --native-x11 or two explicit displays");
        return 3;
    }
    uu.other = &desktop;
    desktop.other = &uu;
    XSetErrorHandler(log_x_error);
    if (!open_side(&uu) || !open_side(&desktop)) {
        log_line("bridge could not open uu=%s desktop=%s", uu.display_name, desktop.display_name);
        return 4;
    }
    log_line("bridge connected uu=%s desktop=%s", uu.display_name, desktop.display_name);
    if (open_wayland_clipboard(&desktop))
        log_line("native Wayland clipboard connected");
    else
        log_line("native Wayland clipboard unavailable; using Xwayland only");
    if (native_x11_only && !wayland_clipboard.ready)
        return 6;
    while (!stop_requested) {
        struct side *newest;
        XEvent event;

        while (XPending(uu.display)) {
            XNextEvent(uu.display, &event);
            service_event(&uu, &event);
        }
        while (XPending(desktop.display)) {
            XNextEvent(desktop.display, &event);
            service_event(&desktop, &event);
        }
        if (wayland_clipboard.ready && (wayland_clipboard.failed ||
            wl_display_dispatch_pending(wayland_clipboard.display) < 0))
            return 6;
        newest = uu.pending && (!desktop.pending || uu.pending_ms >= desktop.pending_ms) ? &uu
                 : desktop.pending ? &desktop : NULL;
        if (newest != NULL) {
            copy_change(newest);
            continue;
        }
        /* roundtrip 可能已排队 poll 看不到的事件。 */
        if (XEventsQueued(uu.display, QueuedAlready) || XEventsQueued(desktop.display, QueuedAlready))
            continue;
        if (poll_sides(&uu, -1, 250) < 0)
            return 5;
    }
    return 0;
}

/* Xlib 在连接断开时退出进程，由监督循环重连。测试可指定两个
 * display：uu-clipboard-bridge UU_DISPLAY DESKTOP_DISPLAY；
 * --native-x11 [DISPLAY] 或 --auto 会在 DISPLAY 缺失时发现 Xwayland。 */
int main(int argc, char **argv)
{
    struct sigaction action;
    pid_t worker = 0;
    int auto_display = 0;

    if (argc == 2 && strcmp(argv[1], "--auto") == 0) {
        auto_display = 1;
        native_x11_only = 1;
    } else if (strcmp(argv[1], "--native-x11") == 0 && (argc == 2 || argc == 3)) {
        native_x11_only = 1;
        if (argc == 2 || argv[2][0] == '\0')
            auto_display = 1;
    } else if (argc != 3) {
        return 2;
    }
    memset(&action, 0, sizeof(action));
    action.sa_handler = handle_stop;
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGINT, &action, NULL);
    while (!stop_requested) {
        int status;

        worker = fork();
        if (worker == 0) {
            signal(SIGTERM, SIG_DFL);
            _exit(run_bridge(argc == 3 && !auto_display ? (native_x11_only ? argv[2] : argv[1]) : NULL,
                             argc == 3 && !auto_display ? argv[2] : NULL));
        }
        while (worker > 0 && waitpid(worker, &status, 0) < 0) {
            if (errno == EINTR && stop_requested)
                kill(worker, SIGTERM);
            else if (errno != EINTR)
                break;
        }
        if (!stop_requested)
            sleep(RETRY_SECONDS);
    }
    return 0;
}
