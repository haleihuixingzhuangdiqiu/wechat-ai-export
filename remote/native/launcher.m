#import "container_access.h"
#include <sys/socket.h>
#include <sys/stat.h>
#include <signal.h>
#include <unistd.h>

static NSString *launchID;
static BOOL agent;
static NSDictionary *state(NSDictionary *probe, NSString *error) {
    NSMutableDictionary *data=[probe mutableCopy];
    [data addEntriesFromDictionary:@{@"launch_id":launchID,@"launcher_pid":@(getpid()),@"agent":@(agent),
        @"checked_at":@((long long)time(NULL)),@"loaded":@NO,@"running":@NO,@"lock_owned":@NO,
        @"identity":@"unverified",@"policy":@"disabled",@"ready":@NO,
        @"ipc":[probe[@"access"] isEqual:@"missing"]?@"offline":@"unchecked",
        @"last_error":error?:NSNull.null}];
    return data;
}
static void emit(NSDictionary *object) {
    NSData *data=[NSJSONSerialization dataWithJSONObject:object options:0 error:nil];
    fwrite(data.bytes,1,data.length,stdout);
    putchar('\n');
    fflush(stdout);
}
static BOOL writeAll(int fd, NSData *data) {
    for (size_t off=0;off<data.length;) {
        ssize_t n=write(fd,(const char *)data.bytes+off,data.length-off);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) return NO;
        off+=n;
    }
    return YES;
}
static void broker(int fd) {
    FILE *input=fdopen(fd,"r");
    if (!input) { close(fd); return; }
    char line[32769];
    while (fgets(line,sizeof(line),input)) {
        @autoreleasepool {
            size_t n=strlen(line);
            if (!n || line[n-1]!='\n') break;
            id req=[NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:line length:n] options:0 error:nil];
            if (![req isKindOfClass:NSDictionary.class]) break;
            NSData *blob=nil;
            NSDictionary *response=WXRequest(req,&blob);
            NSDictionary *frame=@{@"data":response,@"length":@(blob.length)};
            NSData *header=[NSJSONSerialization dataWithJSONObject:frame options:0 error:nil];
            if (!writeAll(fd,header) || write(fd,"\n",1)!=1 || !writeAll(fd,blob)) break;
        }
    }
    fclose(input);
}

static NSTask *coordinator(NSString *mode) {
    NSString *resource=NSBundle.mainBundle.resourcePath;
    NSTask *child=[NSTask new];
    child.executableURL=[NSURL fileURLWithPath:@"/usr/bin/python3"];
    child.arguments=@[@"-I",@"-S",@"-B",[resource stringByAppendingPathComponent:@"cli/wxremote"],mode];
    child.environment=@{@"HOME":WXHome(),@"PATH":@"/usr/bin:/bin:/usr/sbin:/sbin",@"LANG":@"en_US.UTF-8",
                        @"WXREMOTE_LAUNCH_ID":launchID};
    child.currentDirectoryURL=[NSURL fileURLWithPath:WXHome()];
    child.standardError=NSFileHandle.fileHandleWithNullDevice;
    return child;
}

static BOOL intact(void) {
    NSTask *verify=[NSTask new];
    verify.executableURL=[NSURL fileURLWithPath:@"/usr/bin/codesign"];
    verify.arguments=@[@"--verify",@"--strict",@"--deep",NSBundle.mainBundle.bundlePath];
    verify.standardOutput=NSFileHandle.fileHandleWithNullDevice;
    verify.standardError=NSFileHandle.fileHandleWithNullDevice;
    if (![verify launchAndReturnError:nil]) return NO;
    [verify waitUntilExit];
    return verify.terminationStatus==0;
}

static int run(NSString **failure) {
    int pair[2];
    if (socketpair(AF_UNIX,SOCK_STREAM,0,pair)) return 71;
    fcntl(pair[0],F_SETFD,FD_CLOEXEC);
    NSTask *child=coordinator(@"_agent");
#ifdef WXREMOTE_FIXTURE
    // Test executable only. The isolated child registers its TERM handler
    // before creating a WAL that triggers the injected runtime failure.
    child.arguments=@[@"-I",@"-S",@"-B",@"-c",
        (@"import json, os, signal, sys\n"
         "def stop(*args):\n"
         "    open('child.stopped','w').write(str(os.getpid()))\n"
         "    sys.exit(0)\n"
         "signal.signal(signal.SIGTERM,stop)\n"
         "for line in sys.stdin:\n"
         "    if json.loads(line)['kind']=='ready':\n"
         "        open('child.pid','w').write(str(os.getpid()))\n"
         "        open(sys.argv[1],'xb').close()\n"
         "        signal.pause()\n"),
        [WXMessages() stringByAppendingPathComponent:@"message_1.db-wal"]];
#endif
    NSPipe *events=[NSPipe pipe];
    int output=events.fileHandleForWriting.fileDescriptor;
    NSFileHandle *channel=[[NSFileHandle alloc] initWithFileDescriptor:pair[1] closeOnDealloc:YES];
    child.standardInput=events.fileHandleForReading;
    child.standardOutput=channel;
    child.terminationHandler=^(NSTask *finished) {
        (void)finished;
        dispatch_async(dispatch_get_main_queue(), ^{ WXStopWatch(0, 0); });
    };
    if (![child launchAndReturnError:nil]) { close(pair[0]); return 71; }
    [channel closeFile];
    [events.fileHandleForReading closeFile];
    signal(SIGTERM,SIG_IGN);
    signal(SIGINT,SIG_IGN);
    NSMutableArray *signals=[NSMutableArray array];
    for (NSNumber *sig in @[@(SIGTERM),@(SIGINT)]) {
        dispatch_source_t handler=dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL,sig.intValue,0,dispatch_get_main_queue());
        dispatch_source_set_event_handler(handler,^{ if (child.running) [child terminate]; });
        [signals addObject:handler];
        dispatch_resume(handler);
    }
    int brokerFD=pair[0];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{ broker(brokerFD); });
    int watchError=0;
    int code=WXWatch(WXMessages(),WXService(),output,&watchError);
    if (child.running) [child terminate];
    [child waitUntilExit];
    [signals removeAllObjects];
    [events.fileHandleForWriting closeFile];
    if (code) {
        *failure=watchError==EPERM ? @"tcc_blocked" :
                 watchError==EACCES ? @"permission_denied" : @"watch_failed";
        return code;
    }
    if (child.terminationStatus) *failure=@"coordinator_failed";
    return child.terminationStatus;
}

int main(int argc,const char **argv) {
    @autoreleasepool {
        umask(0077);
        signal(SIGPIPE,SIG_IGN);
        if (argc!=2 && argc!=3) return 64;
        NSString *mode=[NSString stringWithUTF8String:argv[1]];
        agent=argc==3 && !strcmp(argv[2],"--launch-agent");
        if (argc==3 && !agent) return 64;
        launchID=NSUUID.UUID.UUIDString;
        if ([mode isEqual:@"health"]) {
            if (!intact()) return 77;
            NSTask *task=coordinator(@"health");
            if (![task launchAndReturnError:nil]) return 71;
            [task waitUntilExit];
            return task.terminationStatus;
        }
        BOOL preflight=[mode isEqual:@"preflight-only"];
        BOOL check=[mode isEqual:@"check-identity"];
        if (!preflight && !check && ![mode isEqual:@"run"]) return 64;
        NSDictionary *probe=WXPreflight();
#ifdef WXREMOTE_FIXTURE
        if (getenv("WXREMOTE_DENY")) probe=@{@"access":@"tcc_blocked",@"watcher":@"unavailable"};
        if (!preflight && [probe[@"access"] isEqual:@"ok"]) {
            if (check || !getenv("WXREMOTE_WATCH_ERROR")) return 77;
            probe=@{@"access":@"ok",@"watcher":@"kqueue+fsevents"};
        }
#endif
        NSString *error=![probe[@"access"] isEqual:@"ok"]?probe[@"access"]:
                         (![probe[@"watcher"] isEqual:@"kqueue+fsevents"]?@"watcher_unavailable":nil);
        if (check && !error) {
            NSData *unused=nil;
            NSDictionary *reply=WXRequest(@{@"op":@"status"},&unused);
            NSString *owner=WXOwner();
            BOOL okId=(owner.length>0 && [reply[@"account_id"] isEqual:owner])
                      || ([reply[@"supervised_v1"] isEqual:@YES] && [reply[@"logged_in"] isEqual:@YES]);
            if (!okId) error=@"identity_unverified";
        }
        NSDictionary *report=state(probe,error);
        if ((agent || error) && !WXSnapshot(report) && !error) error=@"snapshot_failed";
        if (preflight || check || error) {
            emit(error?state(probe,error):report);
            return error?77:0;
        }
#ifndef WXREMOTE_FIXTURE
        if (!intact()) {
            WXSnapshot(state(probe,@"launcher_failed"));
            return 77;
        }
#endif
        int code=run(&error);
        if (code) {
            if ([error isEqual:@"tcc_blocked"] || [error isEqual:@"permission_denied"])
                probe=@{@"access":error,@"watcher":@"unavailable"};
            WXSnapshot(state(probe,error?:@"launcher_failed"));
        }
        return code;
    }
}
