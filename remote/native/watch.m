// Paths are configured by the parent. Never emit a path, token or message.
#import <AppKit/AppKit.h>
#import <CoreServices/CoreServices.h>
#include <sys/event.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>

@interface Registration : NSObject
@property int fd;
@property dev_t device;
@property ino_t inode;
@property uintptr_t generation;
@property(copy) NSString *scope;
@property BOOL directory;
@end
@implementation Registration
@end

// All mutation and stdout writes are serialized on the main queue. The
// kevent thread only waits and passes value copies, never object pointers.
static int queueFD;
static int outputFD = STDOUT_FILENO;
static NSString *messages, *service, *epoch;
static NSRegularExpression *pattern;
static NSMutableDictionary<NSString *,Registration *> *watched;
static FSEventStreamRef stream;
static NSArray *streamRoots;
static uintptr_t generation;
static unsigned long long sequence;
static BOOL backpressure;
static int watchCode = -1, watchError;
static const unsigned int changes = NOTE_WRITE | NOTE_EXTEND | NOTE_ATTRIB |
    NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE | NOTE_LINK;

// Embedded exits are serialized on the main queue. Only the launcher reaps
// the coordinator and publishes the terminal snapshot.
void WXStopWatch(int code, int error) {
#ifdef WXREMOTE_EMBEDDED
    if (watchCode >= 0) return;
    watchCode = code;
    watchError = error;
    CFRunLoopStop(CFRunLoopGetMain());
#else
    (void)error;
    _exit(code);
#endif
}

static void emit(NSString *kind, NSString *scope, NSString *reason) {
    if (backpressure) return; // next writable edge sends a full rescan
    NSDictionary *frame = @{@"v":@1, @"epoch":epoch, @"seq":@(sequence+1),
        @"kind":kind, @"scope":scope, @"reason":reason};
    NSMutableData *line = [[NSJSONSerialization dataWithJSONObject:frame options:0 error:nil] mutableCopy];
    [line appendBytes:"\n" length:1];
    // PIPE_BUF on Darwin is smaller than the protocol's 4096 byte limit.
    if (line.length > 512) { WXStopWatch(65, EOVERFLOW); return; }
    ssize_t n;
    do { n = write(outputFD, line.bytes, line.length); } while (n < 0 && errno == EINTR);
    if (n < 0 && errno == EAGAIN) { backpressure = YES; return; }
    if (n != (ssize_t)line.length) {
        WXStopWatch(n < 0 && errno == EPIPE ? 0 : 74, 0);
        return;
    }
    sequence++;
}

static void problem(int error) {
    if (error == ENOENT || error == ENOTDIR) return;
#ifdef WXREMOTE_EMBEDDED
    WXStopWatch(77, error);
#endif
    NSString *reason = error == EPERM ? @"tcc_blocked" : error == EACCES ? @"permission_denied" : @"watch_failed";
    emit(error == EPERM || error == EACCES ? @"denied" : @"error", @"all", reason);
#ifndef WXREMOTE_EMBEDDED
    WXStopWatch(77, error);
#endif
}

static NSString *fileScope(NSString *path) {
    NSString *parent = path.stringByDeletingLastPathComponent, *name = path.lastPathComponent;
    if ([parent isEqual:messages]) {
        NSRange r = [pattern rangeOfFirstMatchInString:name options:0 range:NSMakeRange(0,name.length)];
        if (r.location == 0 && r.length == name.length) return @"message";
    } else if ([parent isEqual:service]) {
        if ([name isEqual:@"server.json"]) return @"server";
        if ([name isEqual:@"send_allowlist.json"]) return @"policy";
    }
    return nil;
}

static void detach(NSString *path) {
    Registration *r = watched[path];
    if (!r) return;
    close(r.fd); // closing the last fd removes its knote
    [watched removeObjectForKey:path];
}

static BOOL attach(NSString *path, NSString *scope, BOOL directory) {
#ifdef WXREMOTE_FIXTURE
    if (getenv("WXREMOTE_WATCH_ERROR") && [path.lastPathComponent isEqual:@"message_1.db-wal"]) {
        problem(!strcmp(getenv("WXREMOTE_WATCH_ERROR"),"EPERM") ? EPERM : EACCES);
        return NO;
    }
#endif
    const char *p = path.fileSystemRepresentation;
    struct stat st;
    if (lstat(p, &st) < 0) { problem(errno); return NO; }
    if (directory ? !S_ISDIR(st.st_mode) : !S_ISREG(st.st_mode)) {
        if (directory) problem(EACCES);
        return NO;
    }
    Registration *old = watched[path];
    if (old && old.device == st.st_dev && old.inode == st.st_ino) return YES;
    detach(path);
    int flags = O_EVTONLY | O_CLOEXEC | O_NOFOLLOW;
#ifdef WXREMOTE_EMBEDDED
    flags = O_EVTONLY | O_CLOEXEC | O_NOFOLLOW_ANY;
#endif
    int fd = open(p, flags);
    if (fd < 0) { problem(errno); return NO; }
    if (fstat(fd, &st) < 0) { int err = errno; close(fd); problem(err); return NO; }
    if (directory ? !S_ISDIR(st.st_mode) : !S_ISREG(st.st_mode)) {
        close(fd); problem(EACCES); return NO;
    }
    Registration *r = [Registration new];
    r.fd = fd; r.device = st.st_dev; r.inode = st.st_ino;
    r.scope = scope; r.directory = directory; r.generation = ++generation;
    struct kevent k;
    EV_SET(&k, fd, EVFILT_VNODE, EV_ADD | EV_CLEAR, changes, 0, (void *)r.generation);
    if (kevent(queueFD, &k, 1, NULL, 0, NULL) < 0) {
        int err = errno; close(fd); problem(err); return NO;
    }
    watched[path] = r;
    return YES;
}

static void fsEvents(ConstFSEventStreamRef, void *, size_t, void *,
                     const FSEventStreamEventFlags [], const FSEventStreamEventId []);

static void installStream(NSArray *roots, BOOL force) {
    if (!force && [roots isEqual:streamRoots]) return;
    if (stream) {
        FSEventStreamStop(stream);
        FSEventStreamInvalidate(stream);
        FSEventStreamRelease(stream);
        stream = NULL;
    }
    streamRoots = [roots copy];
    stream = FSEventStreamCreate(NULL, fsEvents, NULL, (__bridge CFArrayRef)roots,
        kFSEventStreamEventIdSinceNow, 0.10, kFSEventStreamCreateFlagFileEvents |
        kFSEventStreamCreateFlagWatchRoot | kFSEventStreamCreateFlagNoDefer);
    if (stream) {
        FSEventStreamSetDispatchQueue(stream, dispatch_get_main_queue());
        if (FSEventStreamStart(stream)) return;
        FSEventStreamInvalidate(stream);
        FSEventStreamRelease(stream);
        stream = NULL;
    }
    // kqueue still provides real changes. Report degraded coverage explicitly.
    emit(@"error", @"all", @"fsevents_unavailable");
}

// Attach the nearest existing parents before enumerating children. A missing
// directory can thus come back without a timer. Compare registrations, not size.
static void refresh(BOOL announce, BOOL force) {
    if (watchCode >= 0) return;
    NSDictionary<NSString *,Registration *> *before = [watched copy];
    NSMutableOrderedSet *roots = [NSMutableOrderedSet orderedSet];
    for (NSString *dir in @[messages,service]) {
        NSString *p = dir;
        while (![p isEqual:@"/"] && !attach(p, @"all", YES)) {
            if (watchCode >= 0) return;
            p = p.stringByDeletingLastPathComponent;
        }
        if ([p isEqual:@"/"]) problem(EACCES);
        [roots addObject:p];
    }
    installStream(roots.array, force);
    NSMutableSet *keep = [NSMutableSet setWithArray:roots.array];
    for (NSString *dir in @[messages,service]) {
        if (![roots containsObject:dir]) continue;
        NSError *error = nil;
        NSArray *names = [[NSFileManager defaultManager] contentsOfDirectoryAtPath:dir error:&error];
        if (!names && error.code != NSFileReadNoSuchFileError) {
            NSError *underlying = error.userInfo[NSUnderlyingErrorKey] ?: error;
            problem([underlying.domain isEqual:NSPOSIXErrorDomain] ? (int)underlying.code : EACCES);
            return;
        }
        for (NSString *name in names) {
            NSString *p = [dir stringByAppendingPathComponent:name];
            NSString *scope = fileScope(p);
            if (scope && attach(p, scope, NO)) [keep addObject:p];
            if (watchCode >= 0) return;
        }
    }
    for (NSString *p in watched.allKeys)
        if (![keep containsObject:p]) detach(p);
    if (!announce) return;
    NSMutableSet *paths = [NSMutableSet setWithArray:before.allKeys];
    [paths addObjectsFromArray:watched.allKeys];
    NSMutableSet *scopes = [NSMutableSet set];
    for (NSString *p in paths) {
        if (watched[p] != before[p]) [scopes addObject:(watched[p] ?: before[p]).scope];
    }
    for (NSString *scope in scopes) emit(@"dirty", scope, @"topology");
}

static void rebuild(NSString *kind, NSString *reason) {
    for (NSString *p in watched.allKeys) detach(p);
    refresh(NO, YES);
    emit(kind, @"all", reason);
}

static void fsEvents(ConstFSEventStreamRef ref, void *ctx, size_t count, void *paths,
                     const FSEventStreamEventFlags flags[], const FSEventStreamEventId ids[]) {
    (void)ctx; (void)ids;
    if (ref != stream) return;
    BOOL dropped = NO, rootChanged = NO;
    NSMutableSet *scopes = [NSMutableSet set];
    for (size_t i = 0; i < count; i++) {
        if (flags[i] & kFSEventStreamEventFlagRootChanged) rootChanged = YES;
        if (flags[i] & (kFSEventStreamEventFlagMustScanSubDirs |
                        kFSEventStreamEventFlagUserDropped | kFSEventStreamEventFlagKernelDropped |
                        kFSEventStreamEventFlagEventIdsWrapped)) dropped = YES;
        NSString *path = [NSString stringWithUTF8String:((char **)paths)[i]];
        NSString *scope = fileScope(path);
        if (scope) [scopes addObject:scope];
    }
    // Never invalidate a stream inside its callback.
    dispatch_async(dispatch_get_main_queue(), ^{
        if (rootChanged) { rebuild(@"rescan", @"root_changed"); return; }
        refresh(!dropped, NO);
        if (dropped) emit(@"rescan", @"all", @"dropped");
        else for (NSString *s in scopes) emit(@"dirty", s, @"fsevents");
    });
}

static void onKevent(struct kevent e) {
    if ((e.flags & EV_ERROR) && (e.data == EPERM || e.data == EACCES)) {
        problem((int)e.data);
        return;
    }
    if (e.filter == EVFILT_WRITE) {
        if (e.flags & (EV_EOF | EV_ERROR)) { WXStopWatch(0, 0); return; }
        if (backpressure) {
            backpressure = NO;
            emit(@"rescan", @"all", @"backpressure");
        }
        return;
    }
    for (NSString *p in watched.allKeys) {
        Registration *r = watched[p];
        if ((uintptr_t)e.udata != r.generation || e.ident != (uintptr_t)r.fd) continue;
        BOOL lost = (e.flags & (EV_ERROR | EV_EOF)) ||
            (e.fflags & (NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE));
        if (lost) detach(p);
        if (r.directory || lost) refresh(YES, NO);
        if (!r.directory || lost) emit(lost ? @"rescan" : @"dirty", r.scope, @"vnode");
        break;
    }
}

NSString *WXProbeWatcher(NSString *messageDir, NSString *serviceDir) {
    int queue = kqueue();
    if (queue < 0) return @"unavailable";
    for (NSString *path in @[messageDir,serviceDir]) {
        int fd = open(path.fileSystemRepresentation, O_EVTONLY | O_CLOEXEC | O_NOFOLLOW_ANY | O_DIRECTORY);
        struct kevent k;
        EV_SET(&k, fd, EVFILT_VNODE, EV_ADD | EV_CLEAR, changes, 0, NULL);
        BOOL ok = fd >= 0 && kevent(queue, &k, 1, NULL, 0, NULL) == 0;
        if (fd >= 0) close(fd);
        if (!ok) { close(queue); return @"unavailable"; }
    }
    close(queue);
    NSArray *roots = @[messageDir,serviceDir];
    FSEventStreamRef trial = FSEventStreamCreate(NULL, fsEvents, NULL, (__bridge CFArrayRef)roots,
        kFSEventStreamEventIdSinceNow, 0.10, kFSEventStreamCreateFlagFileEvents |
        kFSEventStreamCreateFlagWatchRoot | kFSEventStreamCreateFlagNoDefer);
    if (!trial) return @"kqueue";
    FSEventStreamSetDispatchQueue(trial, dispatch_get_main_queue());
    BOOL ok = FSEventStreamStart(trial);
    if (ok) FSEventStreamStop(trial);
    FSEventStreamInvalidate(trial);
    FSEventStreamRelease(trial);
    return ok ? @"kqueue+fsevents" : @"kqueue";
}

int WXWatch(NSString *messageDir, NSString *serviceDir, int output, int *failure) {
    @autoreleasepool {
#ifdef WXREMOTE_EMBEDDED
        // Keep the exact absolute paths validated by the launcher. Foundation
        // can shorten /private/tmp to /tmp, introducing a forbidden symlink.
        messages = messageDir;
        service = serviceDir;
#else
        messages = messageDir.stringByStandardizingPath;
        service = serviceDir.stringByStandardizingPath;
#endif
        outputFD = output;
        if (!messages.isAbsolutePath || !service.isAbsolutePath) return 64;
        epoch = NSUUID.UUID.UUIDString;
        watched = [NSMutableDictionary dictionary];
        pattern = [NSRegularExpression regularExpressionWithPattern:@"^message_[0-9]+\\.db(-wal)?$"
                                                            options:0 error:nil];
        signal(SIGPIPE, SIG_IGN);
        queueFD = kqueue();
        if (queueFD < 0 || fcntl(outputFD, F_SETFL, O_NONBLOCK) < 0) return 74;
        struct kevent out;
        EV_SET(&out, outputFD, EVFILT_WRITE, EV_ADD | EV_CLEAR, 0, 0, NULL);
        if (kevent(queueFD, &out, 1, NULL, 0, NULL) < 0) return 74;
        [NSWorkspace.sharedWorkspace.notificationCenter
            addObserverForName:NSWorkspaceDidWakeNotification object:nil
            queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *note) {
                (void)note;
                rebuild(@"wake", @"wake");
            }];
        refresh(NO, YES);
        refresh(NO, NO);
        if (watchCode < 0) emit(@"ready", @"all", stream ? @"kqueue+fsevents" : @"kqueue");
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0), ^{
            for (;;) {
                struct kevent batch[32];
                int n = kevent(queueFD, NULL, 0, batch, 32, NULL);
                if (n < 0 && errno == EINTR) continue;
                if (n < 0) {
                    int error = errno;
                    dispatch_async(dispatch_get_main_queue(), ^{ WXStopWatch(74, error); });
                    return;
                }
                for (int i=0; i<n; i++) {
                    struct kevent event = batch[i];
                    dispatch_sync(dispatch_get_main_queue(), ^{
                        @autoreleasepool { onKevent(event); }
                    });
                }
            }
        });
        if (watchCode < 0) CFRunLoopRun();
    }
    if (failure) *failure = watchError;
    return watchCode < 0 ? 0 : watchCode;
}

#ifndef WXREMOTE_EMBEDDED
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 3) return 64;
        return WXWatch([NSString stringWithUTF8String:argv[1]],
                       [NSString stringWithUTF8String:argv[2]], STDOUT_FILENO, NULL);
    }
}
#endif
