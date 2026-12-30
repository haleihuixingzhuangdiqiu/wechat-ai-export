// The app owns container handles. There is no path argument on the private wire.
#import "container_access.h"
#include <arpa/inet.h>
#include <dirent.h>
#include <fcntl.h>
#include <libproc.h>
#include <pwd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

NSString *WXHome(void) {
#ifdef WXREMOTE_FIXTURE
    return NSProcessInfo.processInfo.environment[@"HOME"];
#else
    return [NSString stringWithUTF8String:getpwuid(getuid())->pw_dir];
#endif
}
NSString *WXRuntime(void) { return [WXHome() stringByAppendingPathComponent:@".local/share/wxremote-bridge"]; }
static NSString *container(void) {
    return [WXHome() stringByAppendingPathComponent:@"Library/Containers/com.tencent.xinWeChat/Data"];
}
static NSDictionary *runtimeConfig(void);
static BOOL matches(id text, NSString *regex);

NSString *WXOwner(void) {
    NSDictionary *cfg = runtimeConfig();
    id acc = cfg[@"account_id"];
    if (![acc isKindOfClass:NSString.class] && [cfg[@"channels"] isKindOfClass:NSArray.class]
        && [(NSArray *)cfg[@"channels"] count] == 1) {
        acc = cfg[@"channels"][0];
    }
    if (matches(acc, @"^[A-Za-z0-9_-]{3,64}$") && ![acc isEqual:@"filehelper"]) return (NSString *)acc;
#ifdef WXREMOTE_FIXTURE
    const char *env = getenv("WXREMOTE_OWNER_ID");
    if (env && *env) return [NSString stringWithUTF8String:env];
    return @"wxid_example_owner";
#else
    return @"";
#endif
}
static NSString *accountDir(void) {
    NSDictionary *cfg = runtimeConfig();
    NSString *owner = WXOwner();
    id dir = cfg[@"account_dir"];
    if (owner.length > 0 && matches(dir, @"^[A-Za-z0-9_-]{3,64}_[0-9a-f]{4}$")
        && [(NSString *)dir hasPrefix:[owner stringByAppendingString:@"_"]]) {
        return (NSString *)dir;
    }
#ifdef WXREMOTE_FIXTURE
    const char *env = getenv("WXREMOTE_ACCOUNT_DIR");
    if (env && *env) return [NSString stringWithUTF8String:env];
    return [owner stringByAppendingString:@"_0000"];
#else
    return @"";
#endif
}
NSString *WXMessages(void) {
    NSString *dir = accountDir();
    if (dir.length == 0) return @"";
    return [container() stringByAppendingPathComponent:
        [NSString stringWithFormat:@"Documents/xwechat_files/%@/db_storage/message", dir]];
}
NSString *WXService(void) {
    return [container() stringByAppendingPathComponent:@"Library/Application Support/WXHeadlessExport"];
}
static NSString *exports(void) { return [container() stringByAppendingPathComponent:@"tmp/wxheadless_exports"]; }
static NSString *uploads(void) { return [container() stringByAppendingPathComponent:@"tmp/wxheadless_uploads"]; }

static NSString *reason(int error) {
    if (error == EPERM) return @"tcc_blocked";
    if (error == ENOENT) return @"missing";
    return @"permission_denied";
}
static BOOL matches(id text, NSString *regex) {
    if (![text isKindOfClass:NSString.class]) return NO;
    NSRange range = [text rangeOfString:regex options:NSRegularExpressionSearch];
    return range.location == 0 && range.length == [text length];
}
static int directory(NSString *path) {
    // Darwin O_NOFOLLOW_ANY protects intermediate components as well.
    int fd = open(path.fileSystemRepresentation,O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW_ANY);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd,&st) || st.st_uid != getuid() || (st.st_mode & 0022)) {
        close(fd); errno = EACCES; return -1;
    }
    return fd;
}
static int regular(int dir, NSString *name, BOOL secret) {
    int fd = openat(dir,name.fileSystemRepresentation,O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);
    if (fd<0) return -1;
    struct stat st;
    if (fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_nlink!=1 || st.st_uid!=getuid() ||
            (secret && (st.st_mode & 0077))) {
        close(fd); errno=EACCES; return -1;
    }
    return fd;
}
static NSData *bounded(NSString *path, NSString *name, NSUInteger cap, BOOL secret) {
    int dir=directory(path);
    if (dir<0) return nil;
    int fd=regular(dir,name,secret);
    int saved=errno;
    close(dir);
    if (fd<0) { errno=saved; return nil; }
    struct stat st;
    if (fstat(fd,&st) || st.st_size<=0 || (uint64_t)st.st_size>cap) {
        close(fd); errno=EACCES; return nil;
    }
    NSMutableData *data=[NSMutableData dataWithLength:(NSUInteger)st.st_size];
    size_t pos=0;
    while (pos<data.length) {
        ssize_t n=read(fd,(char *)data.mutableBytes+pos,data.length-pos);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) { saved=n<0?errno:EIO; close(fd); errno=saved; return nil; }
        pos+=(size_t)n;
    }
    close(fd);
    return data;
}
static NSDictionary *metadata(NSString *name) {
    NSData *data=bounded(WXService(),name,65536,YES);
    if (!data) return nil;
    id obj=[NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![obj isKindOfClass:NSDictionary.class]) { errno=EACCES; return nil; }
    return obj;
}
static NSString *scan(BOOL *wal, NSString **binding) {
    int dir=directory(WXMessages());
    if (dir<0) return reason(errno);
    struct stat st;
    if (fstat(dir,&st)) { close(dir); return @"permission_denied"; }
    *binding=[NSString stringWithFormat:@"%d:%llu",st.st_dev,st.st_ino];
    DIR *entries=fdopendir(dir);
    if (!entries) { int e=errno; close(dir); return reason(e); }
    NSString *status=@"missing";
    for (;;) {
        errno=0;
        struct dirent *item=readdir(entries);
        if (!item) { if (errno) status=reason(errno); break; }
        NSString *name=[NSString stringWithUTF8String:item->d_name];
        if (!matches(name,@"^message_[0-9]+\\.db(-wal)?$")) continue;
        int fd=regular(dir,name,NO);
        if (fd<0) {
            if (errno==ENOENT) continue; // WAL was replaced during enumeration
            status=reason(errno); break;
        }
        close(fd); // never read DB contents
        if ([name hasSuffix:@"-wal"]) *wal=YES;
        else status=@"ok";
    }
    closedir(entries);
    return status;
}
static NSString *inspect(NSDictionary *server, NSString *key, NSString *expected) {
    if (!server[key]) return @"missing";
    if (![server[key] isEqual:expected]) return @"permission_denied";
    int fd=directory(expected);
    if (fd<0) return reason(errno);
    close(fd);
    return @"ok";
}
NSDictionary *WXPreflight(void) {
    NSMutableDictionary *checks=[NSMutableDictionary dictionary];
    NSDictionary *server=metadata(@"server.json");
    checks[@"server"]=server?@"ok":reason(errno);
    BOOL wal=NO;
    NSString *binding=nil;
    checks[@"messages"]=scan(&wal,&binding);
    checks[@"staging"]=inspect(server,@"staging_dir",exports());
    if (server[@"upload_dir"]) checks[@"upload"]=inspect(server,@"upload_dir",uploads());
    NSArray *values=checks.allValues;
    NSString *state=@"ok";
    for (NSString *s in @[@"missing",@"permission_denied",@"tcc_blocked"])
        if ([values containsObject:s]) state=s;
    checks[@"wal"]=wal?@"ok":@"missing";
    NSString *watcher=[state isEqual:@"ok"]?WXProbeWatcher(WXMessages(),WXService()):@"unavailable";
    return @{@"access":state,@"checks":checks,@"watcher":watcher};
}

BOOL WXSnapshot(NSDictionary *state) {
    int dir=directory(WXRuntime());
    if (dir<0) return NO;
    NSString *name=[@".health-" stringByAppendingString:NSUUID.UUID.UUIDString];
    int fd=openat(dir,name.UTF8String,O_CREAT|O_WRONLY|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);
    if (fd<0) { close(dir); return NO; }
    NSData *data=[NSJSONSerialization dataWithJSONObject:state options:0 error:nil];
    BOOL ok=data && write(fd,data.bytes,data.length)==(ssize_t)data.length && !fsync(fd);
    close(fd);
    if (ok) ok=!renameat(dir,name.UTF8String,dir,"launcher-health.json");
    if (!ok) unlinkat(dir,name.UTF8String,0);
    else fsync(dir);
    close(dir);
    return ok;
}

static BOOL number(id v, NSInteger lo, NSInteger hi) {
    return [v isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)v)!=CFBooleanGetTypeID()
        && [v doubleValue]==[v integerValue] && [v integerValue]>=lo && [v integerValue]<=hi;
}
static BOOL trusted(NSDictionary *s) {
    if (![s[@"host"] isEqual:@"127.0.0.1"] || !number(s[@"port"],1,65535) ||
        !number(s[@"pid"],2,INT_MAX) || !number(s[@"started_at"],1,time(NULL)+2) ||
        !matches(s[@"token"],@"^[0-9a-f]{64}$") || ![s[@"ready"] isEqual:@YES] ||
        ![s[@"wechat_version"] isEqual:@"4.2.1 (270691)"] ||
        ![s[@"staging_dir"] isEqual:exports()] ||
        (s[@"upload_dir"] && ![s[@"upload_dir"] isEqual:uploads()])) return NO;
    pid_t pid=[s[@"pid"] intValue];
    struct proc_bsdinfo info;
    char path[PROC_PIDPATHINFO_MAXSIZE];
    return proc_pidinfo(pid,PROC_PIDTBSDINFO,0,&info,sizeof(info))==sizeof(info)
        && info.pbi_uid==getuid() && info.pbi_start_tvsec<=[s[@"started_at"] unsignedLongLongValue]+1
        && proc_pidpath(pid,path,sizeof(path))>0
        && [[NSString stringWithUTF8String:path] hasSuffix:@"/WeChat.app/Contents/MacOS/WeChat"];
}

// Direct loopback, fixed routes, no redirects/proxies. Nothing from server.json is logged.
static NSDictionary *exchange(NSDictionary *s, NSString *op, NSDictionary *payload, int *code) {
    int fd=socket(AF_INET,SOCK_STREAM,0);
    if (fd<0) return nil;
    fcntl(fd,F_SETFD,FD_CLOEXEC);
    struct timeval limit={ [op isEqual:@"export"]?90:([op isEqual:@"send"]?30:7),0 };
    setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&limit,sizeof(limit));
    setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&limit,sizeof(limit));
    struct sockaddr_in addr={.sin_len=sizeof(addr),.sin_family=AF_INET,
        .sin_port=htons([s[@"port"] intValue]),.sin_addr.s_addr=htonl(INADDR_LOOPBACK)};
    if (connect(fd,(struct sockaddr *)&addr,sizeof(addr)) ||
        ![metadata(@"server.json") isEqual:s]) { close(fd); return nil; }
    NSData *body=payload?[NSJSONSerialization dataWithJSONObject:payload options:0 error:nil]:[NSData data];
    NSString *head=[NSString stringWithFormat:@"%@ /v1/%@ HTTP/1.1\r\nHost: 127.0.0.1:%@\r\nAuthorization: Bearer %@\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: %lu\r\n\r\n",
        payload?@"POST":@"GET",op,s[@"port"],s[@"token"],(unsigned long)body.length];
    NSMutableData *request=[[head dataUsingEncoding:NSUTF8StringEncoding] mutableCopy];
    [request appendData:body];
    for (size_t pos=0; pos<request.length;) {
        ssize_t n=write(fd,(const char *)request.bytes+pos,request.length-pos);
        if (n<=0) { close(fd); return nil; }
        pos+=n;
    }
    NSMutableData *reply=[NSMutableData data];
    char chunk[8192];
    ssize_t n;
    while ((n=read(fd,chunk,sizeof(chunk)))>0 && reply.length<=1024*1024) [reply appendBytes:chunk length:n];
    close(fd);
    if (n!=0 || ![metadata(@"server.json") isEqual:s]) return nil;
    NSRange split=[reply rangeOfData:[@"\r\n\r\n" dataUsingEncoding:NSASCIIStringEncoding]
                              options:0 range:NSMakeRange(0,reply.length)];
    if (split.location==NSNotFound || split.location>16384) return nil;
    NSString *header=[[NSString alloc] initWithData:[reply subdataWithRange:NSMakeRange(0,split.location)]
                                           encoding:NSASCIIStringEncoding];
    if (!header || ![header hasPrefix:@"HTTP/1.1 "] || header.length<12) return nil;
    *code=[[header substringWithRange:NSMakeRange(9,3)] intValue];
    NSData *data=[reply subdataWithRange:NSMakeRange(NSMaxRange(split),reply.length-NSMaxRange(split))];
    NSInteger lengths=0;
    for (NSString *line in [header componentsSeparatedByString:@"\r\n"])
        if ([line.lowercaseString hasPrefix:@"content-length:"]) {
            if ([line substringFromIndex:15].integerValue!=(NSInteger)data.length) return nil;
            lengths++;
        }
    if (lengths!=1) return nil;
    id r=[NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [r isKindOfClass:NSDictionary.class]?r:nil;
}

static NSDictionary *runtimeConfig(void) {
    NSData *data=bounded(WXRuntime(),@"wxremote.json",65536,YES);
    if (!data) return nil;
    id obj=[NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [obj isKindOfClass:NSDictionary.class]?(NSDictionary *)obj:nil;
}

static BOOL supervisedV1(void) {
    NSDictionary *cfg=runtimeConfig();
    if (!cfg) return NO;
    id flag=cfg[@"supervised_v1"];
    if (!flag || CFGetTypeID((__bridge CFTypeRef)flag)!=CFBooleanGetTypeID() || ![flag boolValue]) return NO;
    if (!matches(cfg[@"anchor_svr"],@"^[1-9][0-9]{0,18}$")) return NO;
    return number(cfg[@"anchor_time"],1,UINT32_MAX);
}

static NSDictionary *policy(void) {
    NSString *owner=WXOwner();
    if (owner.length==0) return @{@"enabled":@NO,@"allowlist":@[],@"min_interval_seconds":@3,@"max_per_minute":@10};
    NSDictionary *p=metadata(@"send_allowlist.json");
    BOOL enabled=[p[@"enabled"] isEqual:@YES] && [p[@"allowlist"] isKindOfClass:NSArray.class]
                 && [p[@"allowlist"] containsObject:owner];
    return @{@"enabled":@(enabled), @"allowlist":enabled?@[owner]:@[],
        @"min_interval_seconds":p[@"min_interval_seconds"]?:@3, @"max_per_minute":p[@"max_per_minute"]?:@10};
}

NSDictionary *WXRequest(NSDictionary *request, NSData **attachment) {
    static NSDictionary *generation;
    static NSString *epoch, *binding;
    static NSMutableSet<NSString *> *pending;
    static BOOL verified;
    NSDictionary *denied=@{@"failure":@"permission_denied"};
    NSString *op=request[@"op"];
    if ([op isEqual:@"preflight"]) return WXPreflight();
    if ([op isEqual:@"policy"]) return policy();
    NSDictionary *s=metadata(@"server.json");
    if (!s) return @{@"failure":reason(errno)};
    if (!trusted(s)) return denied;
    NSString *current=nil;
    BOOL wal=NO;
    NSString *access=scan(&wal,&current);
    if (![access isEqual:@"ok"]) return @{@"failure":access};
    BOOL status=[op isEqual:@"status"];
    if (status) {
        if (![s isEqual:generation] || ![binding isEqual:current]) {
            generation=s; epoch=NSUUID.UUID.UUIDString; binding=current; pending=[NSMutableSet set];
        }
        verified=NO;
    } else if (![request[@"epoch"] isEqual:epoch] || ![s isEqual:generation] || ![binding isEqual:current]) {
        return @{@"failure":@"changed"};
    }
    NSDictionary *payload=nil;
    if ([op isEqual:@"cleanup"]) {
        if (![request[@"filename"] isKindOfClass:NSString.class] ||
            ![pending containsObject:request[@"filename"]]) return denied;
        payload=@{@"filename":request[@"filename"]};
    } else if (!status) {
        NSString *owner=WXOwner();
        if (!verified || owner.length==0) return denied;
        if ([op isEqual:@"export"]) {
            if (pending.count>=32) return @{@"failure":@"cleanup_failed"};
            if (!number(request[@"since"],0,UINT32_MAX) || !number(request[@"until"],1,UINT32_MAX)
                || !number(request[@"limit"],1,50000) || [request[@"until"] longLongValue]<[request[@"since"] longLongValue]
                || [request[@"until"] longLongValue]-[request[@"since"] longLongValue]>902) return denied;
            BOOL media=[request[@"include_media"] isEqual:@YES];
            if (media && [request[@"until"] longLongValue]-[request[@"since"] longLongValue]>2) return denied;
            BOOL dl=media && [request[@"download_missing_media"] isEqual:@YES];
            payload=@{@"chat_id":owner,@"since":request[@"since"],@"until":request[@"until"],
                @"limit":request[@"limit"],@"last":@0,@"include_media":@(media),
                @"download_missing_media":@(dl),@"transcribe_voice":@NO,@"transcribe_video":@NO,
                @"speech_locale":@"zh-CN",@"per_media_timeout_ms":@15000};
        } else if ([op isEqual:@"send"]) {
            NSString *text=request[@"text"];
            if (!request[@"dry_run"] || CFGetTypeID((__bridge CFTypeRef)request[@"dry_run"])!=CFBooleanGetTypeID()
                || ![text isKindOfClass:NSString.class] || ![text hasPrefix:@"[AG] "] ||
                [text lengthOfBytesUsingEncoding:NSUTF8StringEncoding]>4000 ||
                [text rangeOfString:@"\0"].location!=NSNotFound || ![policy()[@"enabled"] boolValue])
                return denied;
            payload=@{@"chat_id":owner,@"text":text,@"dry_run":@([request[@"dry_run"] isEqual:@YES])};
        } else return denied;
    }
    int code=0;
    NSDictionary *reply=exchange(s,op,payload,&code);
    if (!reply) return @{@"failure":@"transport"};
    if (code!=200 || ![reply[@"ok"] isEqual:@YES]) {
        id error=reply[@"error"];
        NSString *key=@"ipc";
        if ([error isKindOfClass:NSString.class]) {
            NSString *category=[error componentsSeparatedByString:@":"].firstObject;
            if ([@[@"not_logged_in",@"bridge_not_ready",@"too_many_connections"] containsObject:category])
                key=category;
        }
        return @{@"code":@(code),@"error":key,@"retry_after_seconds":reply[@"retry_after_seconds"]?:@0};
    }
    if (status) {
        if (![reply[@"pid"] isEqual:s[@"pid"]] || ![reply[@"wechat_version"] isEqual:s[@"wechat_version"]]
            || ![reply[@"staging_dir"] isEqual:exports()] || ![reply[@"ready"] isEqual:@YES]
            || ![reply[@"wechat_guards_ok"] isEqual:@YES]) return denied;
        BOOL login=[reply[@"logged_in"] isEqual:@YES];
        NSString *owner=WXOwner();
        id acc=reply[@"account_id"];
        BOOL hasAcc=[acc isKindOfClass:NSString.class] && [(NSString *)acc length]>0;
        BOOL exact=login && owner.length>0 && hasAcc && [(NSString *)acc isEqual:owner];
        BOOL supervised=login && owner.length>0 && !hasAcc && supervisedV1();
        verified=exact || supervised;
        return @{@"epoch":epoch,@"binding":binding,@"logged_in":@(login),
                 @"account_id":exact?owner:@"",
                 @"supervised_v1":@(supervised),
                 @"policy":policy()};
    }
    if ([op isEqual:@"cleanup"]) {
        int dir=directory(exports());
        if (dir<0) return denied;
        struct stat st;
        NSString *target=payload[@"filename"];
        BOOL gone=fstatat(dir,target.UTF8String,&st,AT_SYMLINK_NOFOLLOW)<0 && errno==ENOENT;
        close(dir);
        if (!gone) return @{@"failure":@"cleanup_failed"};
        [pending removeObject:target];
        return @{@"ok":@YES};
    }
    if ([op isEqual:@"export"]) {
        NSString *job=reply[@"job_id"];
        if (!matches(job,@"^[0-9]{8}_[0-9]{6}_[a-f0-9]{8}$")) return denied;
        NSString *filename=[NSString stringWithFormat:@"wechat_ai_%@.zip",job];
        if (![reply[@"zip_path"] isEqual:[exports() stringByAppendingPathComponent:filename]]) return denied;
        [pending addObject:filename];
        *attachment=bounded(exports(),filename,([payload[@"include_media"] boolValue]?128:32)*1024*1024,NO);
        return @{@"job_id":job,@"zip_bytes":reply[@"zip_bytes"]?:@0,@"zip_sha256":reply[@"zip_sha256"]?:@"",
                 @"message_count":reply[@"message_count"]?:@0,@"chat_id":reply[@"chat_id"]?:@""};
    }
    return @{@"sent":reply[@"sent"]?:@NO,@"dry_run":reply[@"dry_run"]?:@NO,@"chat_id":reply[@"chat_id"]?:@"",
             @"text_bytes":reply[@"text_bytes"]?:@0,@"sent_at":reply[@"sent_at"]?:@0};
}
