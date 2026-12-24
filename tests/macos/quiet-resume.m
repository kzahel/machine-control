#import "../../platforms/macos/guests/macos/unlock/QuietResume.h"
#import "../../platforms/macos/guests/macos/unlock/CoveredInbox.h"
#import "../../platforms/macos/guests/macos/unlock/ConsoleLock.h"
#include <assert.h>
#include <signal.h>
#include <unistd.h>
static void inboxTests(void) {
    int pair[2]; assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    CoveredInbox inbox = {0};
    const char *frames = "{\"operation\":\"heartbeat\"}\n{\"operation\":\"complete\",\"reason\":\"completed\"}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    shutdown(pair[0], SHUT_WR);
    CoveredInput input = readCoveredInbox(pair[1], &inbox);
    assert(input == CoveredInputCompleted);
    assert([coveredInboxEnding(input, NO, YES, NO, YES, NO) isEqual:@"completed"]);
    assert([coveredInboxEnding(input, NO, YES, NO, YES, YES) isEqual:@"watchdog_interrupted"]);
    close(pair[0]); close(pair[1]);
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair)); inbox = (CoveredInbox){0};
    frames = "{\"operation\":\"renew\",\"controlDeadlineUptime\":123.5}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputRenewal);
    assert(inbox.renewalUptime == 123.5);
    assert([coveredInboxEnding(CoveredInputRenewal, NO, NO, YES, NO, NO) isEqual:@"duration_expired"]);
    assert([coveredInboxEnding(CoveredInputRenewal, NO, NO, NO, YES, NO) isEqual:@"watchdog_interrupted"]);
    frames = "{\"operation\":\"renew\",\"controlDeadlineUptime\":true}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputDisconnected);
    close(pair[0]); close(pair[1]);
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair)); inbox = (CoveredInbox){0};
    frames = "{\"operation\":\"renew\",\"controlDeadlineUptime\":123.5}\n{\"operation\":\"heartbeat\"}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputRenewal);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputHeartbeat);
    frames = "{\"operation\":\"renew\",\"controlDeadlineUptime\":124.5}\n{\"operation\":\"complete\"}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    shutdown(pair[0], SHUT_WR);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputRenewal);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputCompleted);
    close(pair[0]); close(pair[1]);
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair)); inbox = (CoveredInbox){0};
    assert(write(pair[0], "{\"oper", 6) == 6);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputNone); // Never wait for the rest.
    frames = "ation\":\"heartbeat\"}\n";
    assert(write(pair[0], frames, strlen(frames)) == (ssize_t)strlen(frames));
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputHeartbeat);
    assert([coveredInboxEnding(CoveredInputHeartbeat, NO, NO, NO, YES, NO) isEqual:@"watchdog_interrupted"]);
    assert(coveredInboxEnding(CoveredInputHeartbeat, NO, NO, NO, NO, NO) == nil);
    shutdown(pair[0], SHUT_WR);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputDisconnected);
    close(pair[0]); close(pair[1]);
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair)); inbox = (CoveredInbox){0};
    char oversized[4096]; memset(oversized, 'x', sizeof(oversized));
    assert(write(pair[0], oversized, sizeof(oversized)) == sizeof(oversized));
    (void)readCoveredInbox(pair[1], &inbox);
    assert(readCoveredInbox(pair[1], &inbox) == CoveredInputDisconnected);
    close(pair[0]); close(pair[1]);
}
static double secondsWaiting(int server, ConsoleEvents *events, int milliseconds, BOOL *client) {
    NSTimeInterval start = NSProcessInfo.processInfo.systemUptime;
    *client = brokerWait(server, events, milliseconds);
    return NSProcessInfo.processInfo.systemUptime - start;
}
static BOOL openDescriptor(int fd) { return fcntl(fd, F_GETFD) >= 0; }
static void onSignal(int value) { (void)value; wakeFromSignal(); }
static void wakeTests(void) {
    BOOL client;
    const int idle = 10000;
    ConsoleEvents events;
    // Private names: never post the real lock notifications from a test.
    char locked[64], unlocked[64];
    snprintf(locked, sizeof(locked), "org.machine-control.test.%d.locked", getpid());
    snprintf(unlocked, sizeof(unlocked), "org.machine-control.test.%d.unlocked", getpid());
    startConsoleEvents(&events, locked, unlocked);
    int fd = events.fd;
    assert(fd >= 0 && fcntl(fd, F_GETFD) == FD_CLOEXEC && (fcntl(fd, F_GETFL) & O_NONBLOCK));
    for (int i = 0; i < 2; i++) {
        notify_post(i ? unlocked : locked);
        assert(secondsWaiting(-1, &events, idle, &client) < 5 && !client && events.fd == fd);
    }
    // Both are read, so the loop sleeps again.
    assert(secondsWaiting(-1, &events, 50, &client) >= 0.045);
    readConsoleEvents(&events, POLLIN); // Nothing to read is not a fault.
    assert(events.fd == fd);
    stopConsoleEvents(&events);
    assert(events.fd == -1 && !openDescriptor(fd));
    stopConsoleEvents(&events);
    // A failed second registration releases the first.
    startConsoleEvents(&events, locked, NULL);
    assert(events.fd == -1 && events.tokens[0] == NOTIFY_TOKEN_INVALID && !openDescriptor(fd));

    // End of file and hang-up drop the descriptor instead of spinning.
    for (int unread = 0; unread < 2; unread++) {
        int ends[2]; assert(!pipe(ends));
        if (unread) assert(write(ends[1], "data", 4) == 4);
        close(ends[1]);
        events = (ConsoleEvents){ends[0], {NOTIFY_TOKEN_INVALID, NOTIFY_TOKEN_INVALID}};
        assert(secondsWaiting(-1, &events, idle, &client) < 5 && events.fd == -1);
        assert(secondsWaiting(-1, &events, 50, &client) >= 0.045);
        events = (ConsoleEvents){ends[0], {NOTIFY_TOKEN_INVALID, NOTIFY_TOKEN_INVALID}};
        if (unread) { char data[4]; assert(read(ends[0], data, 4) == 4); }
        readConsoleEvents(&events, POLLIN); // End of file without a hang-up flag.
        assert(events.fd == -1);
        close(ends[0]);
    }
    events = (ConsoleEvents){9999, {NOTIFY_TOKEN_INVALID, NOTIFY_TOKEN_INVALID}};
    assert(secondsWaiting(-1, &events, idle, &client) < 5 && events.fd == -1);

    // A signal that lands before the wait begins still ends it, once.
    openStopPipe();
    assert(stopPipe[0] >= 0 && fcntl(stopPipe[1], F_GETFD) == FD_CLOEXEC);
    signal(SIGTERM, onSignal);
    for (int i = 0; i < 100000; i++) raise(SIGTERM); // A full pipe must not block.
    assert(secondsWaiting(-1, &events, idle, &client) < 5 && !client);
    assert(secondsWaiting(-1, &events, 50, &client) >= 0.045);
    signal(SIGTERM, SIG_DFL);

    int server[2]; assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, server));
    assert(write(server[1], "x", 1) == 1);
    assert(secondsWaiting(server[0], &events, idle, &client) < 5 && client);
    close(server[0]); close(server[1]);
}
int main(void) { @autoreleasepool {
    inboxTests();
    wakeTests();
    NSDictionary *console = @{@"uuid":@"console", @"uid":@501, @"boot":@123};
    assert(consoleLockIdentity(console, @"console", @"123", @"501"));
    assert(!consoleLockIdentity(console, @"other", @"123", @"501"));
    // An NTP sync shifts kern.boottime within the same login.
    assert(consoleLockIdentity(console, @"console", @"124", @"501"));
    assert(!consoleLockIdentity(console, @"console", @"0", @"501"));
    assert(sameConsoleIdentity(console, @{@"uuid":@"console", @"uid":@501, @"boot":@124}));
    assert(!sameConsoleIdentity(console, @{@"uuid":@"other", @"uid":@501, @"boot":@123}));
    assert(!sameConsoleIdentity(console, @{@"uuid":@"console", @"uid":@502, @"boot":@123}));
    assert(!sameConsoleIdentity(@{@"uuid":@"", @"uid":@501}, @{@"uuid":@"", @"uid":@501}));
    assert(!sameConsoleIdentity(nil, console));
    assert(!consoleLockIdentity(console, @"console", @"123", @"502"));
    assert(!consoleLockIdentity(@{@"uuid":@"console", @"uid":@0, @"boot":@123}, @"console", @"123", @"0"));
    assert(!consoleLockIdentity(nil, @"console", @"123", @"501"));
    assert(brokerPollMilliseconds(NO, NO, NO, NO, YES) == 10000);
    assert(brokerPollMilliseconds(YES, NO, NO, NO, YES) == 100);
    assert(brokerPollMilliseconds(NO, YES, NO, NO, YES) == 100);
    assert(brokerPollMilliseconds(NO, NO, YES, NO, YES) == 100);
    assert(brokerPollMilliseconds(NO, NO, NO, YES, YES) == 100);
    assert(brokerPollMilliseconds(NO, NO, NO, NO, NO) == 100);
    assert(resumablePause(@"physical_presence"));
    assert(resumablePause(@"local_use_episode"));
    assert(!resumablePause(@"watchdog_interrupted"));
    assert(!resumablePause(nil));
    assert(quietResumeEligible(YES, YES, 100, 130, 30));
    assert(!quietResumeEligible(YES, YES, 100, 129.999, 30));
    assert(!quietResumeEligible(YES, YES, 100, 131, 29.999));
    assert(!quietResumeEligible(YES, NO, 100, 160, 60));
    assert(!quietResumeEligible(NO, YES, 100, 160, 60));
    assert(!quietResumeEligible(YES, YES, NAN, 160, 60));
    assert(!quietResumeEligible(YES, YES, 100, 160, NAN));
    assert(!quietResumeEligible(YES, YES, 0, 160, 60));
    assert(!quietResumeEligible(YES, YES, 200, 160, 60));
    assert(faultRecoveryEligible(YES, YES, YES, 100, 130, 30, 30));
    assert(!faultRecoveryEligible(YES, YES, NO, 100, 160, 60, 30));
    assert(!faultRecoveryEligible(YES, NO, YES, 100, 160, 60, 30));
    assert(!faultRecoveryEligible(NO, YES, YES, 100, 160, 60, 30));
    assert(!faultRecoveryEligible(YES, YES, YES, 100, 129, 60, 30));
    assert(!faultRecoveryEligible(YES, YES, YES, 100, 159, 60, 60));
    assert(faultRecoveryDelay(1) == 30 && faultRecoveryDelay(2) == 60 && faultRecoveryDelay(100) == 300);
    puts("Root quiet-resume policy passed");
} }
