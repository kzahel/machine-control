#import <Security/Security.h>
#import "Session.h"
#import "Relock.h"
#import "QuietResume.h"
#import "CoveredInbox.h"
#import "ConsoleLock.h"
#import "ScreenUnlockRule.h"
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/poll.h>
#include <sys/file.h>
#include <signal.h>
#include <math.h>
#include <libproc.h>
#include <spawn.h>
#include <sys/wait.h>

#define SOCKET_PATH "/var/run/machine-control-unlock/control.sock"
#define RECEIPT_PATH STATE_DIR "/receipt.plist"
static NSString *epoch;
static NSString *desktopEpoch;
static NSDictionary *lastState;
static NSMutableSet *requests;
static const char *rightName = "org.machine-control.screen-unlock";
static int coveredFD = -1;
static pid_t coveredPID;
static NSDictionary *coveredState;
static double coveredDeadline, heartbeatDeadline;
static NSUInteger coveredRenewals;
static CoveredInbox coveredInbox;
static BOOL relocking;
static NSString *endReason;
static BOOL paused;
static BOOL pausedSawLock;
static volatile sig_atomic_t stopping;
static BOOL serviceManaged;
static NSString *managedApp;
static NSData *managedAppHash, *managedResidentHash;
static NSDictionary<NSString *, NSData *> *managedPayloadHashes;
static pid_t consoleLockPID = -1;
static double consoleLockStarted, consoleLockNext;
static double relockStarted;
static BOOL consoleLockTerminating;
static NSData *consoleLockHash;
static dev_t consoleLockDevice;
static ino_t consoleLockInode;
#define WATCH_PATH STATE_DIR "/covered-session.plist"
#define PAUSE_PATH STATE_DIR "/locked-use-paused.plist"
#define FAULT_PATH STATE_DIR "/locked-use-faults.plist"

static void stopSignal(int value) { (void)value; stopping = 1; wakeFromSignal(); }
static BOOL sameSession(NSDictionary *a, NSDictionary *b) { return sameConsoleIdentity(a, b); }

static NSDictionary *readPlist(NSString *path) {
    return [NSDictionary dictionaryWithContentsOfURL:[NSURL fileURLWithPath:path] error:NULL];
}
static BOOL persistState(NSString *path, NSDictionary *state) {
    NSData *data = [NSPropertyListSerialization dataWithPropertyList:state
        format:NSPropertyListBinaryFormat_v1_0 options:0 error:NULL];
    NSString *temporary = [path stringByAppendingFormat:@".%@", NSUUID.UUID.UUIDString];
    int fd = open(temporary.fileSystemRepresentation, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (!data || fd < 0) return NO;
    BOOL written = write(fd, data.bytes, data.length) == (ssize_t)data.length && !fsync(fd);
    close(fd);
    if (!written || rename(temporary.fileSystemRepresentation, path.fileSystemRepresentation)) {
        unlink(temporary.fileSystemRepresentation); return NO;
    }
    int directory = open(STATE_DIR, O_RDONLY | O_DIRECTORY);
    BOOL synced = directory >= 0 && !fsync(directory);
    if (directory >= 0) close(directory);
    return synced;
}
static NSDictionary *normalized(NSDictionary *value) {
    NSMutableDictionary *copy = [value mutableCopy];
    [copy removeObjectsForKeys:@[@"created", @"modified"]];
    return copy;
}
static NSDictionary *right(const char *name) {
    CFDictionaryRef value = NULL;
    if (AuthorizationRightGet(name, &value)) return nil;
    return normalized(CFBridgingRelease(value));
}
static BOOL sendJSON(int fd, NSDictionary *value) {
    NSMutableData *data = [[NSJSONSerialization dataWithJSONObject:value options:0 error:NULL] mutableCopy];
    [data appendBytes:"\n" length:1];
    const char *bytes = data.bytes;
    NSUInteger left = data.length;
    while (left) { ssize_t n = write(fd, bytes, left); if (n <= 0) return NO; bytes += n; left -= n; }
    return YES;
}
static NSDictionary *receiveJSON(int fd) {
    NSMutableData *data = [NSMutableData data];
    char byte;
    double deadline = monotonicNow() + 2;
    while (data.length < 4096 && monotonicNow() < deadline) {
        struct pollfd p = {fd, POLLIN, 0};
        if (poll(&p, 1, 100) <= 0) continue;
        if (read(fd, &byte, 1) != 1) return nil;
        if (byte == '\n') {
            id value = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
            return [value isKindOfClass:NSDictionary.class] ? value : nil;
        }
        [data appendBytes:&byte length:1];
    }
    return nil;
}
static NSDictionary *observe(void) {
    NSDictionary *state = sessionState() ?: @{@"desktopState": @"unknown"};
    if (![state isEqual:lastState] || [state[@"desktopState"] isEqual:@"unknown"]) {
        desktopEpoch = NSUUID.UUID.UUIDString;
        lastState = state;
        unlink(GRANT_PATH);
    }
    return state;
}
static BOOL peerAllowed(int fd, NSDictionary *receipt, pid_t *pid) {
    uid_t uid; gid_t gid;
    socklen_t size = sizeof(*pid);
    if (getpeereid(fd, &uid, &gid) ||
        getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, pid, &size) ||
        uid != [receipt[@"allowedUID"] unsignedIntValue] || *pid <= 0) return NO;
    SecCodeRef code = NULL;
    NSDictionary *attributes = @{(__bridge NSString *)kSecGuestAttributePid: @(*pid)};
    if (SecCodeCopyGuestWithAttributes(NULL, (__bridge CFDictionaryRef)attributes,
                                     kSecCSDefaultFlags, &code)) return NO;
    CFDictionaryRef info = NULL;
    OSStatus result = SecCodeCheckValidity(code, kSecCSStrictValidate, NULL);
    if (!result) result = SecCodeCopySigningInformation(code, kSecCSSigningInformation, &info);
    CFRelease(code);
    NSDictionary *signing = CFBridgingRelease(info);
    NSData *digest = signing[(__bridge NSString *)kSecCodeInfoUnique];
    return !result && digest && [digest isEqual:receipt[@"residentCDHash"]];
}
static BOOL artifactMatches(NSString *path, NSData *expected) {
    SecStaticCodeRef code = NULL;
    if (!expected || SecStaticCodeCreateWithPath((__bridge CFURLRef)[NSURL fileURLWithPath:path], kSecCSDefaultFlags, &code)) return NO;
    CFDictionaryRef info = NULL;
    OSStatus result = SecStaticCodeCheckValidity(code, kSecCSStrictValidate, NULL);
    if (!result) result = SecCodeCopySigningInformation(code, kSecCSSigningInformation, &info);
    CFRelease(code);
    NSDictionary *signing = CFBridgingRelease(info);
    return !result && [signing[(__bridge NSString *)kSecCodeInfoUnique] isEqual:expected];
}
static NSData *codeHash(NSString *path) {
    SecStaticCodeRef code = NULL;
    if (SecStaticCodeCreateWithPath((__bridge CFURLRef)[NSURL fileURLWithPath:path], 0, &code)) return nil;
    CFDictionaryRef info = NULL;
    OSStatus result = SecStaticCodeCheckValidity(code, kSecCSStrictValidate | kSecCSCheckNestedCode, NULL);
    if (!result) result = SecCodeCopySigningInformation(code, kSecCSSigningInformation, &info);
    CFRelease(code);
    NSDictionary *signing = CFBridgingRelease(info);
    return result ? nil : signing[(__bridge NSString *)kSecCodeInfoUnique];
}

static void resetConsoleLockPin(void) { consoleLockHash = nil; }
static BOOL consoleLockRunnerValid(NSDictionary *receipt, BOOL signature) {
    NSData *expected = receipt[@"relockCDHash"]; struct stat info, parent;
    if (![expected isKindOfClass:NSData.class] ||
        lstat("/Library/PrivilegedHelperTools", &parent) || !S_ISDIR(parent.st_mode) || parent.st_uid || (parent.st_mode & 0022) ||
        lstat(CONSOLE_LOCK_PATH, &info) || !S_ISREG(info.st_mode) || info.st_uid || info.st_nlink != 1 ||
        (info.st_mode & 07777) != 0755 || ![receipt[@"relockPath"] isEqual:@CONSOLE_LOCK_PATH] ||
        ![receipt[@"relockOwner"] isEqual:@0] || ![receipt[@"relockMode"] isEqual:@0755]) return NO;
    if (!signature && consoleLockHash && [consoleLockHash isEqual:expected] &&
        (consoleLockDevice != info.st_dev || consoleLockInode != info.st_ino)) return NO;
    if (signature || ![consoleLockHash isEqual:expected]) {
        if (!artifactMatches(@CONSOLE_LOCK_PATH, expected)) return NO;
        consoleLockHash = expected; consoleLockDevice = info.st_dev; consoleLockInode = info.st_ino;
    }
    return YES;
}
static void stopConsoleLockChild(void) {
    if (consoleLockPID > 1) {
        kill(-consoleLockPID, SIGKILL);
        consoleLockTerminating = YES;
    }
}
static void reapConsoleLockChild(void) {
    if (consoleLockPID > 1) {
        int status = 0;
        pid_t ended = waitpid(consoleLockPID, &status, WNOHANG);
        if (ended == consoleLockPID || (ended < 0 && errno == ECHILD)) {
            NSLog(@"Console lock runner ended (status=%d latencyMs=%.1f); OS readback remains authoritative", status,
                (monotonicNow() - consoleLockStarted) * 1000);
            consoleLockPID = -1; consoleLockTerminating = NO;
        } else if (!consoleLockTerminating && monotonicNow() - consoleLockStarted >= 5) {
            NSLog(@"Console lock runner timed out"); stopConsoleLockChild();
        }
    }
}
static void driveConsoleLock(NSDictionary *session) {
    reapConsoleLockChild();
    if (consoleLockPID > 1) return;
    double now = monotonicNow();
    if (now < consoleLockNext || !sameSession(sessionState(), session)) return;
    consoleLockNext = now + 1;
    NSDictionary *receipt = readPlist(@RECEIPT_PATH);
    if (!consoleLockRunnerValid(receipt, NO)) {
        NSLog(@"Console relock route unavailable: pinned runner invalid"); return;
    }
    NSString *uid = [session[@"uid"] stringValue], *boot = [session[@"boot"] stringValue];
    NSString *uuid = session[@"uuid"];
    if (!uid || !boot || ![uuid isKindOfClass:NSString.class]) return;
    char *args[] = {"/bin/launchctl", "asuser", (char *)uid.UTF8String, CONSOLE_LOCK_PATH,
        "--lock-console", (char *)uuid.UTF8String, (char *)boot.UTF8String, (char *)uid.UTF8String, NULL};
    char *environment[] = {"PATH=/usr/bin:/bin:/usr/sbin:/sbin", "LANG=C", NULL};
    posix_spawnattr_t attributes; posix_spawn_file_actions_t actions;
    int result = posix_spawnattr_init(&attributes);
    if (result) return;
    result = posix_spawn_file_actions_init(&actions);
    if (result) { posix_spawnattr_destroy(&attributes); return; }
    result = posix_spawnattr_setflags(&attributes, POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_CLOEXEC_DEFAULT);
    if (!result) result = posix_spawnattr_setpgroup(&attributes, 0);
    if (!result) result = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    if (!result) result = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    if (!result) result = posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    pid_t child = -1;
    if (!result) result = posix_spawn(&child, "/bin/launchctl", &actions, &attributes, args, environment);
    posix_spawn_file_actions_destroy(&actions); posix_spawnattr_destroy(&attributes);
    if (!result) {
        consoleLockPID = child; consoleLockStarted = now;
        NSLog(@"Console relock dispatched through user_bootstrap_runner");
    } else { NSLog(@"Console lock runner could not start (error=%d)", result); }
}
static NSString *managedApplication(void) {
    char executable[PROC_PIDPATHINFO_MAXSIZE];
    if (proc_pidpath(getpid(), executable, sizeof(executable)) <= 0) return nil;
    NSString *path = [@(executable) stringByResolvingSymlinksInPath];
    NSString *suffix = @"/Contents/Resources/unlock/mc-unlock-broker";
    if (![path hasSuffix:suffix]) return nil;
    NSString *app = [path substringToIndex:path.length - suffix.length];
    // Resolve placement here; main validates the complete sealed app once
    // before publishing a socket or accepting any request.
    return [app hasSuffix:@".app"] ? app : nil;
}
// Closed setup/removal API for the signed operator in the OS-approved bundle.
// UID and every executable/argument are derived here, never supplied by JSON.
static BOOL managePermission(int fd, NSDictionary *request, NSDictionary *receipt) {
    NSString *operation = request[@"operation"];
    if (![operation isEqual:@"permission.prepare"] && ![operation isEqual:@"permission.remove"]) return NO;
    uid_t uid; gid_t gid; pid_t pid = 0;
    NSDictionary *console = sessionState();
    NSString *resident = [managedApp stringByAppendingPathComponent:@"Contents/MacOS/macui"];
    NSData *hash = managedResidentHash;
    BOOL allowed = serviceManaged && hash && request.count == 1 &&
        !getpeereid(fd, &uid, &gid) && uid > 0 &&
        [console[@"desktopState"] isEqual:@"unlocked"] && [console[@"uid"] unsignedIntValue] == uid &&
        peerAllowed(fd, @{@"allowedUID":@(uid), @"residentCDHash":hash}, &pid);
    if (!allowed || coveredState || (receipt && ![receipt[@"management"] isEqual:@"service_managed"])) {
        sendJSON(fd, @{@"errorCode":coveredState ? @"covered_session_busy" : @"helper_permission_denied"}); return YES;
    }
    NSString *installer = [managedApp stringByAppendingPathComponent:@"Contents/Resources/unlock/mc-unlock-install"];
    if (![codeHash(managedApp) isEqual:managedAppHash] || ![codeHash(installer) isEqual:managedPayloadHashes[@"mc-unlock-install"]]) {
        sendJSON(fd, @{@"errorCode":@"helper_bundle_invalid"}); return YES;
    }
    // Execute only a verified copy in root-private storage. The approved app
    // can live in a user-writable directory; a check followed by exec there
    // would permit replacement between validation and process launch.
    NSString *stage = [@STATE_DIR stringByAppendingPathComponent:[@"permission-" stringByAppendingString:NSUUID.UUID.UUIDString]];
    NSFileManager *files = NSFileManager.defaultManager;
    BOOL copied = [files createDirectoryAtPath:stage withIntermediateDirectories:NO
        attributes:@{NSFilePosixPermissions:@0700} error:NULL];
    for (NSString *name in managedPayloadHashes) {
        NSString *source = [[installer stringByDeletingLastPathComponent] stringByAppendingPathComponent:name];
        NSString *destination = [stage stringByAppendingPathComponent:name];
        copied = copied && [files copyItemAtPath:source toPath:destination error:NULL] &&
            [codeHash(destination) isEqual:managedPayloadHashes[name]];
    }
    copied = copied && [codeHash(managedApp) isEqual:managedAppHash];
    if (!copied) {
        [files removeItemAtPath:stage error:NULL];
        sendJSON(fd, @{@"errorCode":@"helper_bundle_invalid"}); return YES;
    }
    NSTask *task = [NSTask new];
    task.executableURL = [NSURL fileURLWithPath:[stage stringByAppendingPathComponent:@"mc-unlock-install"]];
    task.arguments = [operation isEqual:@"permission.prepare"]
        ? @[@"install", @"--locked-use-uid", [NSString stringWithFormat:@"%u",uid], resident, @"--service-managed"]
        : @[@"uninstall", @"--service-managed"];
    NSPipe *output = [NSPipe pipe];
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    task.standardOutput = output;
    task.standardError = NSFileHandle.fileHandleWithNullDevice;
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) {
        [files removeItemAtPath:stage error:NULL];
        sendJSON(fd, @{@"errorCode":@"helper_setup_failed"}); return YES;
    }
    double deadline = monotonicNow() + 20;
    while (task.running && monotonicNow() < deadline) usleep(10000);
    BOOL timedOut = task.running;
    if (timedOut) {
        [task terminate];
        double cleanupDeadline = monotonicNow() + 1;
        while (task.running && monotonicNow() < cleanupDeadline) usleep(10000);
        if (task.running) kill(task.processIdentifier, SIGKILL);
    }
    [task waitUntilExit];
    resetConsoleLockPin();
    [files removeItemAtPath:stage error:NULL];
    if (timedOut) { sendJSON(fd, @{@"errorCode":@"helper_setup_timeout"}); return YES; }
    if (task.terminationStatus == 0) { resetConsoleLockPin(); sendJSON(fd, @{@"completed":@YES}); return YES; }
    // The verified installer prints one short JSON line; relay only a bounded
    // lowercase code from it so Permissions can explain the actual refusal.
    [output.fileHandleForWriting closeAndReturnError:NULL];
    NSData *line = [output.fileHandleForReading readDataUpToLength:512 error:NULL];
    id reply = line ? [NSJSONSerialization JSONObjectWithData:line options:0 error:NULL] : nil;
    NSString *code = [reply isKindOfClass:NSDictionary.class] ? reply[@"errorCode"] : nil;
    BOOL valid = [code isKindOfClass:NSString.class] && code.length > 0 && code.length <= 64 &&
        [code rangeOfString:@"^[a-z_]+$" options:NSRegularExpressionSearch].location != NSNotFound;
    sendJSON(fd, @{@"errorCode":valid ? code : @"helper_setup_failed"});
    return YES;
}
static NSString *installationIssue(NSDictionary *receipt) {
    if (!receipt) return @"unlock_not_installed";
    if (![receipt[@"enabled"] boolValue]) return @"unlock_disabled";
    if (!artifactMatches(@"/Library/Security/SecurityAgentPlugins/MCUnlock.bundle", receipt[@"pluginCDHash"]) ||
        !artifactMatches(@STATE_DIR "/broker", receipt[@"brokerCDHash"])) return @"unlock_artifact_mismatch";
    if ([receipt[@"profile"] isEqual:@"locked_use"] && !consoleLockRunnerValid(receipt, YES)) {
        return !receipt[@"relockCDHash"] || access(CONSOLE_LOCK_PATH, F_OK) ? @"unlock_relock_helper_missing" : @"unlock_relock_artifact_mismatch";
    }
    if (![right(rightName) isEqual:receipt[@"dedicatedPolicy"]]) return @"unlock_policy_conflict";
    // Other plug-ins may share the screensaver rule; only our entry matters.
    NSDictionary *screensaver = right("system.login.screensaver");
    if (!screenUnlockRuleContains(screensaver, @(rightName))) {
        return screenUnlockEntries(screensaver) ? @"unlock_policy_entry_missing" : @"unlock_policy_conflict";
    }
    return nil;
}
static void recordFaultPause(NSString *reason) {
        paused = YES; pausedSawLock = NO;
        NSMutableDictionary *marker = [coveredState mutableCopy];
        marker[@"pauseReason"] = reason; marker[@"pausedUptime"] = @(monotonicNow());
        if (!resumablePause(reason)) {
            NSDictionary *history = readPlist(@FAULT_PATH);
            NSUInteger failures = sameSession(history, coveredState) ? MIN(10, [history[@"failures"] unsignedIntegerValue]) + 1 : 1;
            NSMutableDictionary *updated = [coveredState mutableCopy]; updated[@"failures"] = @(failures);
            persistState(@FAULT_PATH, updated);
            marker[@"recoveryDelaySeconds"] = @(faultRecoveryDelay(failures));
        }
        persistState(@PAUSE_PATH, marker);
}
static void requestRelock(NSString *reason) {
    unlink(GRANT_PATH);
    BOOL fault = ![reason isEqual:@"completed"] && ![reason isEqual:@"duration_expired"];
    if (relocking) {
        // Preserve the first cause, but a later fault cannot downgrade safety
        // merely because clean completion had already started.
        if (fault && !paused) recordFaultPause(reason);
        if (sameSession(sessionState(), coveredState)) driveConsoleLock(coveredState);
        return;
    }
    relocking = YES; relockStarted = monotonicNow(); endReason = reason;
    if (fault) recordFaultPause(reason);
    else unlink(FAULT_PATH);
    if (sameSession(sessionState(), coveredState)) driveConsoleLock(coveredState);
}
static void clearPause(void) {
    paused = NO; pausedSawLock = NO; unlink(PAUSE_PATH); unlink(WATCH_PATH);
}
static void finishCovered(BOOL locked) {
    if (!locked) stopConsoleLockChild();
    NSLog(@"Console relock readback (locked=%d elapsedMs=%.1f route=user_bootstrap_runner)",
        locked, (monotonicNow() - relockStarted) * 1000);
    if (paused && locked) pausedSawLock = YES;
    if (coveredFD >= 0) {
        sendJSON(coveredFD, @{@"ended":@YES, @"reason":endReason ?: @"session_changed", @"lockObserved":@(locked)});
        close(coveredFD);
    }
    coveredFD = -1; coveredState = nil; relocking = NO;
    // If a pause could not be written, retain the active marker so restart
    // fails closed instead of silently forgetting unexpected termination.
    if (!paused || readPlist(@PAUSE_PATH)) unlink(WATCH_PATH);
}
static void tickCovered(void) {
    reapConsoleLockChild();
    NSDictionary *current = sessionState();
    if (coveredState) {
        if (current && !sameSession(current, coveredState)) { finishCovered(NO); return; }
        if (relocking) {
            if ([current[@"locked"] boolValue]) { finishCovered(YES); return; }
            if (sameSession(current, coveredState)) driveConsoleLock(coveredState); return;
        }
        // Validation may block while the guardian completes and exits. Sample
        // death before draining, so any completion preceding that exit is
        // already queued when read. Never put a blocking check between them.
        double validationStarted = monotonicNow();
        BOOL installationBad = installationIssue(readPlist(@RECEIPT_PATH)) != nil;
        double validationMs = (monotonicNow() - validationStarted) * 1000;
        BOOL guardianGone = kill(coveredPID, 0) != 0;
        CoveredInput input = readCoveredInbox(coveredFD, &coveredInbox);
        double watchdogNow = monotonicNow();
        BOOL heartbeatExpired = watchdogNow >= heartbeatDeadline;
        NSString *reason = coveredInboxEnding(input, stopping, guardianGone,
            watchdogNow >= coveredDeadline, heartbeatExpired, installationBad);
        if (reason) {
            NSLog(@"Covered ending %@ (input=%d guardianGone=%d heartbeatExpired=%d installationBad=%d validationMs=%.1f)",
                reason, (int)input, guardianGone, heartbeatExpired, installationBad, validationMs);
            requestRelock(reason); return;
        }
        if (input == CoveredInputRenewal) {
            // The old hard deadline, watchdog, installation and live guardian
            // were checked above. Never revive an expired protected session.
            double remaining = coveredInbox.renewalUptime - NSProcessInfo.processInfo.systemUptime;
            double renewedDeadline = watchdogNow + remaining;
            if (!isfinite(remaining) || remaining <= 0 || remaining > 900 || renewedDeadline <= coveredDeadline) {
                requestRelock(@"invalid_renewal"); return;
            }
            coveredDeadline = renewedDeadline;
            coveredRenewals++;
            heartbeatDeadline = watchdogNow + 5;
            sendJSON(coveredFD, @{@"renewed":@YES, @"controlDeadlineUptime":@(coveredInbox.renewalUptime)});
        }
        if (input == CoveredInputHeartbeat) heartbeatDeadline = watchdogNow + 5;
        if ([current[@"locked"] boolValue]) { requestRelock(@"desktop_locked"); return; }
    }
    if (paused && !coveredState) {
        NSDictionary *initial = readPlist(@PAUSE_PATH);
        if (sameSession(initial, current) && [current[@"locked"] boolValue]) pausedSawLock = YES;
        NSString *reason = initial[@"pauseReason"];
        if (resumablePause(reason) && sameSession(initial, current)) {
            if (pausedSawLock && [current[@"desktopState"] isEqual:@"unlocked"] &&
                ![reason isEqual:@"local_use_episode"]) {
                NSMutableDictionary *marker = [initial mutableCopy];
                marker[@"pauseReason"] = @"local_use_episode";
                persistState(@PAUSE_PATH, marker);
            }
            if (!installationIssue(readPlist(@RECEIPT_PATH)) &&
                quietResumeEligible(YES, [current[@"locked"] boolValue],
                    [initial[@"pausedUptime"] isKindOfClass:NSNumber.class] ? [initial[@"pausedUptime"] doubleValue] : NAN,
                    monotonicNow(), physicalIdleSeconds())) clearPause();
        } else if (faultRecoveryEligible(sameSession(initial, current),
                   [current[@"locked"] boolValue],
                   lockConsoleAvailable() && !installationIssue(readPlist(@RECEIPT_PATH)),
                   [initial[@"pausedUptime"] isKindOfClass:NSNumber.class] ? [initial[@"pausedUptime"] doubleValue] : NAN,
                   monotonicNow(), physicalIdleSeconds(),
                   [initial[@"recoveryDelaySeconds"] isKindOfClass:NSNumber.class] ? [initial[@"recoveryDelaySeconds"] doubleValue] : 30) ||
                   (pausedSawLock && sameSession(initial, current) &&
                    [current[@"desktopState"] isEqual:@"unlocked"]) ||
                   (initial && current && !sameSession(initial, current))) {
            // Root lock/health/quiet evidence can recover without a person at
            // the console. Changed consoles still need fresh ordinary consent.
            clearPause();
        }
    }
}
static BOOL handle(int fd) {
    NSDictionary *request = receiveJSON(fd);
    if (!request) { sendJSON(fd, @{@"errorCode": @"invalid_request"}); return NO; }
    NSDictionary *receipt = readPlist(@RECEIPT_PATH);
    if (managePermission(fd, request, receipt)) return NO;
    NSDictionary *state = observe();
    pid_t pid = 0;
    BOOL allowed = peerAllowed(fd, receipt, &pid);
    NSString *issue = installationIssue(receipt);
    NSString *op = request[@"operation"];
    NSString *profile = receipt[@"profile"] ?: @"appliance";
    if ([op isEqual:@"status"]) {
        if (request.count != 1) { sendJSON(fd, @{@"errorCode":@"invalid_request"}); return NO; }
        sendJSON(fd, @{@"installation": receipt ? (issue && ![issue isEqual:@"unlock_disabled"] ? @"inconsistent" : @"healthy") : @"missing",
            @"policy": [receipt[@"enabled"] boolValue] ? @"enabled" : @"disabled",
            @"callerEligibility": allowed ? @"allowed" : @"denied",
            @"helperGeneration": epoch, @"helperDesktopGeneration": desktopEpoch,
            @"profile":profile, @"lockedUsePaused":@(paused),
            @"relockAvailable":@(lockConsoleAvailable() && consoleLockRunnerValid(receipt, NO)),
            @"relockRoute":@"user_bootstrap_runner", @"relockRunnerHealthy":@(consoleLockRunnerValid(receipt, NO)),
            @"coveredSession":@(coveredState != nil),
            @"coveredRenewal":@"owner_connection/v1",
            @"coveredRenewals":@(coveredRenewals),
            @"coveredRemainingSeconds":@(coveredState ? MAX(0, coveredDeadline - monotonicNow()) : 0),
            @"unlockRulePeers":screenUnlockPeers(right("system.login.screensaver"), @(rightName)),
            @"lockedUsePauseReason":paused ? (readPlist(@PAUSE_PATH)[@"pauseReason"] ?: @"safety_fault") : @"",
            @"lockedUseRecovery":paused ? (resumablePause(readPlist(@PAUSE_PATH)[@"pauseReason"]) ?
                @"same_console_locked_and_quiet" : @"same_console_locked_healthy_and_quiet") : NSNull.null,
            @"lockedUseRecoveryDelaySeconds":paused ? (readPlist(@PAUSE_PATH)[@"recoveryDelaySeconds"] ?: @30) : @0,
            @"errorCode": issue ?: (allowed ? @"" : @"unlock_caller_denied")});
        return NO;
    }
    BOOL covered = [op isEqual:@"covered_unlock"];
    BOOL resume = [op isEqual:@"covered.resume"];
    NSMutableSet *keys = [NSMutableSet setWithArray:@[@"operation", @"requestId", @"helperGeneration", @"helperDesktopGeneration"]];
    if (covered) [keys addObjectsFromArray:@[@"durationSeconds", @"coversReady", @"controlDeadlineUptime"]];
    if (![[NSSet setWithArray:request.allKeys] isSubsetOfSet:keys]) {
        sendJSON(fd, @{@"errorCode":@"invalid_request"}); return NO;
    }
    if (![op isEqual:@"unlock"] && !covered && !resume) { sendJSON(fd, @{@"errorCode": @"unsupported_operation"}); return NO; }
    if (!allowed || issue) { sendJSON(fd, @{@"errorCode": issue ?: @"unlock_caller_denied"}); return NO; }
    if (coveredState) { sendJSON(fd, @{@"errorCode": @"covered_session_busy"}); return NO; }
    if (((covered || resume) && ![profile isEqual:@"locked_use"]) || (!covered && !resume && ![profile isEqual:@"appliance"])) {
        sendJSON(fd, @{@"errorCode": @"unlock_profile_mismatch"}); return NO;
    }
    if (resume) {
        NSString *requestID = request[@"requestId"];
        if (request.count != 4 || ![requestID isKindOfClass:NSString.class] ||
            requestID.length < 1 || requestID.length > 128 || requests.count >= 4096 ||
            [requests containsObject:requestID]) {
            sendJSON(fd, @{@"errorCode":@"invalid_request"}); return NO;
        }
        [requests addObject:requestID];
        NSDictionary *marker = readPlist(@PAUSE_PATH);
        if (![request[@"helperGeneration"] isEqual:epoch] ||
            ![request[@"helperDesktopGeneration"] isEqual:desktopEpoch] ||
            (paused && (!resumablePause(marker[@"pauseReason"]) || !sameSession(marker, state)))) {
            sendJSON(fd, @{@"errorCode":@"pause_recovery_required"}); return NO;
        }
        clearPause(); sendJSON(fd, @{@"resumed":@YES}); return NO;
    }
    id duration = request[@"durationSeconds"];
    id controlDeadline = request[@"controlDeadlineUptime"];
    double remaining = [controlDeadline isKindOfClass:NSNumber.class] ?
        [controlDeadline doubleValue] - NSProcessInfo.processInfo.systemUptime : -1;
    if (covered && (paused || !lockConsoleAvailable() || !consoleLockRunnerValid(receipt, NO) ||
        ![duration isKindOfClass:NSNumber.class] || [duration doubleValue] < 1 || [duration doubleValue] > 900 ||
        CFGetTypeID((__bridge CFTypeRef)duration) == CFBooleanGetTypeID() || [duration doubleValue] != [duration integerValue] ||
        !isfinite(remaining) || remaining <= 0 || remaining > 900 || remaining > [duration doubleValue] + 1 ||
        ![request[@"coversReady"] isEqual:@YES])) {
        sendJSON(fd, @{@"errorCode":paused ? @"locked_use_paused" : @"covered_session_unavailable"}); return NO;
    }
    NSString *identifier = request[@"requestId"];
    if (![identifier isKindOfClass:NSString.class] || identifier.length < 1 || identifier.length > 128 ||
        ![request[@"helperGeneration"] isEqual:epoch] ||
        ![request[@"helperDesktopGeneration"] isEqual:desktopEpoch]) {
        sendJSON(fd, @{@"errorCode": @"stale_generation"}); return NO;
    }
    if ([requests containsObject:identifier] || requests.count >= 4096) {
        sendJSON(fd, @{@"errorCode": @"unlock_request_replayed_or_limit"}); return NO;
    }
    [requests addObject:identifier];
    if (![state[@"locked"] boolValue] || ![state[@"uid"] isEqual:receipt[@"allowedUID"]]) {
        sendJSON(fd, @{@"errorCode": @"unlock_session_unavailable"}); return NO;
    }
    NSMutableDictionary *grant = [state mutableCopy];
    grant[@"purpose"] = @"screen-unlock";
    grant[@"issued"] = @(monotonicNow()); grant[@"expires"] = @([grant[@"issued"] doubleValue] + (covered ? MIN(10, remaining) : 10));
    grant[@"brokerEpoch"] = epoch;
    grant[@"peerPID"] = @(pid);
    NSData *data = [NSPropertyListSerialization dataWithPropertyList:grant format:NSPropertyListBinaryFormat_v1_0 options:0 error:NULL];
    int file = open(GRANT_PATH, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (file < 0) { sendJSON(fd, @{@"errorCode": @"unlock_grant_unavailable"}); return NO; }
    BOOL written = write(file, data.bytes, data.length) == (ssize_t)data.length && !fsync(file);
    close(file);
    if (!written) { unlink(GRANT_PATH); sendJSON(fd, @{@"errorCode": @"unlock_grant_unavailable"}); return NO; }
    if (covered) {
        // Durable before authorization is acknowledged; daemon restart must
        // relock even if the previous process died during the unlock window.
        coveredState = state; coveredPID = pid; coveredInbox = (CoveredInbox){0};
        if (!persistState(@WATCH_PATH, state)) {
            unlink(GRANT_PATH); coveredState = nil;
            sendJSON(fd, @{ @"errorCode": @"covered_watchdog_state_unavailable" }); return NO;
        }
    }
    if (sendJSON(fd, @{@"armed": @YES})) {
        // The same authenticated connection owns this short transaction. EOF,
        // cancellation, timeout, or a session transition revokes remaining authority.
        double deadline = monotonicNow() + (covered ? MIN(10, remaining) : 10);
        BOOL unlocked = NO;
        while (monotonicNow() < deadline) {
            NSDictionary *current = sessionState();
            if (!sameConsoleIdentity(current, state)) break;
            if (![current[@"locked"] boolValue]) { unlocked = YES; break; }
            if (kill(pid, 0) || installationIssue(readPlist(@RECEIPT_PATH))) break;
            struct pollfd p = {fd, POLLIN | POLLHUP, 0};
            if (poll(&p, 1, 100) > 0) break;
        }
        unlink(GRANT_PATH);
        if (covered) {
            coveredFD = fd;
            coveredDeadline = monotonicNow() + MAX(0, [controlDeadline doubleValue] - NSProcessInfo.processInfo.systemUptime);
            coveredRenewals = 0;
            heartbeatDeadline = monotonicNow() + 5;
            if (!unlocked) requestRelock(@"unlock_not_observed");
            if (!sendJSON(fd, @{@"unlockedObserved": @(unlocked)})) requestRelock(@"owner_disconnected");
            observe(); return YES;
        }
        sendJSON(fd, @{@"unlockedObserved": @(unlocked)});
    }
    unlink(GRANT_PATH);
    observe();
    if (covered) { coveredFD = fd; requestRelock(@"owner_disconnected"); return YES; }
    return NO;
}
static int loopTimeout(BOOL notified) {
    return brokerPollMilliseconds(coveredState != nil, relocking, consoleLockPID > 1, stopping, notified);
}
int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc > 1 && !strcmp(argv[1], "--lock-console")) return runConsoleLock(argc, argv);
        serviceManaged = argc == 2 && !strcmp(argv[1], "--service-managed");
        if ((argc != 1 && !serviceManaged) || geteuid()) return 2;
        if (serviceManaged) {
            managedApp = managedApplication();
            if (!managedApp) return 3;
            managedAppHash = codeHash(managedApp);
            managedResidentHash = codeHash([managedApp stringByAppendingPathComponent:@"Contents/MacOS/macui"]);
            NSMutableDictionary *payload = [NSMutableDictionary dictionary];
            for (NSString *name in @[@"mc-unlock-install", @"mc-unlock-broker", @"MCUnlock.bundle"]) {
                NSData *hash = codeHash([[managedApp stringByAppendingPathComponent:@"Contents/Resources/unlock"] stringByAppendingPathComponent:name]);
                if (!hash) return 3;
                payload[name] = hash;
            }
            managedPayloadHashes = [payload copy];
            if (!managedAppHash || !managedResidentHash) return 3;
            if (mkdir(STATE_DIR, 0700) && errno != EEXIST) return 3;
        }
        struct stat st;
        if (lstat(STATE_DIR, &st) || !S_ISDIR(st.st_mode) || st.st_uid || (st.st_mode & 0077)) return 3;
        int lock = open(STATE_DIR "/broker.lock", O_CREAT | O_RDWR | O_NOFOLLOW, 0600);
        if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB)) return 4;
        signal(SIGPIPE, SIG_IGN);
        openStopPipe();
        signal(SIGTERM, stopSignal); signal(SIGINT, stopSignal);
        unlink(GRANT_PATH);
        epoch = NSUUID.UUID.UUIDString;
        [@{@"epoch":epoch, @"pid":@(getpid())} writeToFile:@STATE_DIR "/broker.plist" atomically:YES];
        chmod(STATE_DIR "/broker.plist", 0600);
        requests = [NSMutableSet set];
        paused = readPlist(@PAUSE_PATH) != nil;
        coveredState = readPlist(@WATCH_PATH);
        if (coveredState) requestRelock(@"helper_restarted");
        if (mkdir("/var/run/machine-control-unlock", 0755) && errno != EEXIST) return 5;
        if (lstat("/var/run/machine-control-unlock", &st) || !S_ISDIR(st.st_mode) || st.st_uid || (st.st_mode & 0022)) return 5;
        int server = socket(AF_UNIX, SOCK_STREAM, 0);
        struct sockaddr_un address = {.sun_family = AF_UNIX};
        strlcpy(address.sun_path, SOCKET_PATH, sizeof(address.sun_path));
        unlink(SOCKET_PATH);
        if (bind(server, (struct sockaddr *)&address, sizeof(address)) || chmod(SOCKET_PATH, 0666) || listen(server, 8)) return 6;
        ConsoleEvents console;
        startConsoleEvents(&console, "com.apple.screenIsLocked", "com.apple.screenIsUnlocked");
        while (YES) { @autoreleasepool {
            tickCovered();
            if (stopping && !coveredState) { stopConsoleLockChild(); stopConsoleEvents(&console); break; }
            observe();
            if (!brokerWait(server, &console, loopTimeout(console.fd >= 0 && stopPipe[0] >= 0))) continue;
            int fd = accept(server, NULL, NULL);
            if (fd < 0) continue;
            struct timeval timeout = {2, 0};
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
            if (!handle(fd)) close(fd);
        }}
    }
}
