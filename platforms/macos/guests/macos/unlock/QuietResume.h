#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <notify.h>
#include <poll.h>
#include <unistd.h>

// A missing HID observation or a clock reversal never establishes quiet.
static double physicalIdleSeconds(void) {
    io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOHIDSystem"));
    if (!service) return NAN;
    id value = CFBridgingRelease(IORegistryEntryCreateCFProperty(service, CFSTR("HIDIdleTime"), kCFAllocatorDefault, 0));
    IOObjectRelease(service);
    if (![value isKindOfClass:NSNumber.class]) return NAN;
    double idle = [value doubleValue] / 1e9;
    return isfinite(idle) && idle >= 0 ? idle : NAN;
}
// Covered control needs its watchdog ten times a second. Otherwise lock,
// unlock and a client's request wake the root loop, and it only looks every
// ten seconds, which also paces recovery from a takeover or fault.
static int brokerPollMilliseconds(BOOL covered, BOOL relocking, BOOL lockChild, BOOL stopping, BOOL notified) {
    return covered || relocking || lockChild || stopping || !notified ? 100 : 10000;
}
// Lock and unlock notifications for the root loop. libnotify owns `fd`: it
// closes it when the last token is cancelled, so nothing here may close it.
typedef struct { int fd; int tokens[2]; } ConsoleEvents;
static void stopConsoleEvents(ConsoleEvents *events) {
    for (int i = 0; i < 2; i++) {
        if (events->tokens[i] != NOTIFY_TOKEN_INVALID) notify_cancel(events->tokens[i]);
        events->tokens[i] = NOTIFY_TOKEN_INVALID;
    }
    events->fd = -1;
}
static void startConsoleEvents(ConsoleEvents *events, const char *locked, const char *unlocked) {
    const char *names[] = {locked, unlocked};
    *events = (ConsoleEvents){-1, {NOTIFY_TOKEN_INVALID, NOTIFY_TOKEN_INVALID}};
    for (int i = 0; i < 2; i++) {
        int token = NOTIFY_TOKEN_INVALID;
        if (!names[i] || notify_register_file_descriptor(names[i], &events->fd, i ? NOTIFY_REUSE : 0, &token) != NOTIFY_STATUS_OK) {
            stopConsoleEvents(events); return;
        }
        events->tokens[i] = token;
    }
    if (fcntl(events->fd, F_SETFD, FD_CLOEXEC) || fcntl(events->fd, F_SETFL, O_NONBLOCK)) stopConsoleEvents(events);
}
// A broken descriptor stays readable or hung up. Drop it, so that it cannot
// wake the loop without end; the loop then checks ten times a second again.
static void readConsoleEvents(ConsoleEvents *events, short revents) {
    BOOL broken = (revents & (POLLHUP | POLLERR | POLLNVAL)) != 0;
    if (!broken && (revents & POLLIN)) {
        int token;
        ssize_t count = read(events->fd, &token, sizeof(token));
        broken = count == 0 || (count < 0 && errno != EINTR && errno != EAGAIN);
    }
    if (broken) stopConsoleEvents(events);
}
// A signal just before poll() does not interrupt it. The handler also writes
// here, so that poll() returns at once.
static int stopPipe[2] = {-1, -1};
static void openStopPipe(void) {
    if (pipe(stopPipe)) { stopPipe[0] = stopPipe[1] = -1; return; }
    for (int i = 0; i < 2; i++) {
        fcntl(stopPipe[i], F_SETFD, FD_CLOEXEC); fcntl(stopPipe[i], F_SETFL, O_NONBLOCK);
    }
}
static void wakeFromSignal(void) {
    int saved = errno;
    (void)write(stopPipe[1], "", 1);
    errno = saved;
}
// Returns whether a client is waiting on `server`.
static BOOL brokerWait(int server, ConsoleEvents *events, int milliseconds) {
    struct pollfd p[] = {{server, POLLIN, 0}, {events->fd, POLLIN, 0}, {stopPipe[0], POLLIN, 0}};
    if (poll(p, 3, milliseconds) <= 0) return NO;
    readConsoleEvents(events, p[1].revents);
    char bytes[16];
    if (p[2].revents & POLLIN) while (read(stopPipe[0], bytes, sizeof(bytes)) > 0);
    return (p[0].revents & POLLIN) != 0;
}
static BOOL resumablePause(NSString *reason) {
    return [reason isEqual:@"physical_presence"] || [reason isEqual:@"local_use_episode"];
}
static BOOL quietResumeEligible(BOOL same, BOOL locked, double pausedAt, double now, double idle) {
    return same && locked && isfinite(pausedAt) && pausedAt > 0 && isfinite(now) &&
        isfinite(idle) && now >= pausedAt + 30 && idle >= 30;
}

// A fault cannot grant authority or clear an operator pause. It can finish
// protected cleanup after root independently observes the original console
// locked, verifies its installation and waits for physical quiet. Every next
// covered task still creates fresh covers, input guards and finite authority.
static BOOL faultRecoveryEligible(BOOL same, BOOL locked, BOOL healthy,
                                  double pausedAt, double now, double idle, double delay) {
    return healthy && isfinite(delay) && delay >= 30 && delay <= 300 &&
        quietResumeEligible(same, locked, pausedAt, now, idle) && now >= pausedAt + delay;
}
static double faultRecoveryDelay(NSUInteger failures) {
    return MIN(300, 30 * pow(2, MIN(failures > 0 ? failures - 1 : 0, 4)));
}
