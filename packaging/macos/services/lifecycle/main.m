#import "ZSApp.h"
#import "ZSProductRuntime.h"
#include <sys/stat.h>
#include <unistd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <arpa/inet.h>

static BOOL WriteFrame(int fd, NSDictionary *value) {
    NSData *data=[NSJSONSerialization dataWithJSONObject:value options:0 error:NULL];
    uint32_t size=htonl((uint32_t)data.length);
    return data.length && data.length<=UINT32_MAX && ZSWriteAll(fd,&size,sizeof size) && ZSWriteAll(fd,data.bytes,data.length);
}

static NSDictionary *ReadFrame(int fd) {
    uint32_t size=0;
    if (recv(fd,&size,sizeof size,MSG_WAITALL)!=sizeof size || !size) return nil;
    NSMutableData *data=[NSMutableData data];
    unsigned char chunk[8192];
    for (size_t left=ntohl(size); left;) {
        ssize_t n=recv(fd,chunk,MIN(left,sizeof chunk),0);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) return nil;
        [data appendBytes:chunk length:n];
        left-=n;
    }
    id object=[NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    return [object isKindOfClass:NSDictionary.class] ? object : nil;
}

// The existing channel bridge owns the queue. Bind its live socket before
// disclosing the message. There is no installer child or new native run.
static NSDictionary *ChannelExchange(int fd, NSString *root, NSString *channel, NSDictionary *args, BOOL *released) {
    BOOL wa=[channel isEqual:@"whatsapp"];
    NSString *path=[root stringByAppendingPathComponent:wa?@"state/.wa-send.sock":@"state/.im-send.sock"];
    struct sockaddr_un address={.sun_family=AF_UNIX};
    int on=1;
    struct timeval timeout={5,0};
    if (strlcpy(address.sun_path,path.fileSystemRepresentation,sizeof address.sun_path)>=sizeof address.sun_path ||
        setsockopt(fd,SOL_SOCKET,SO_NOSIGPIPE,&on,sizeof on) ||
        setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout) ||
        setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout) ||
        connect(fd,(struct sockaddr *)&address,sizeof address)) return nil;
    pid_t pid=0; socklen_t len=sizeof pid;
    if (getsockopt(fd,SOL_LOCAL,LOCAL_PEERPID,&pid,&len)) return nil;
    NSString *run=ReadFrame(fd)[@"run"];
    if (![run isKindOfClass:NSString.class] || ![[[NSUUID alloc] initWithUUIDString:run].UUIDString.lowercaseString isEqual:run]) return nil;
    NSString *name=[NSString stringWithFormat:@"state/native-app/runs/%@.json",run];
    NSDictionary *record=ZSReadObject([root stringByAppendingPathComponent:name],65536,NULL);
    NSDictionary *host=record[@"host_identity"], *peer=ZSProcessIdentity(pid);
    if (![record[@"run_id"] isEqual:run] || ![record[@"phase"] isEqual:@"running"] ||
        !([record[@"role"] isEqual:wa?@"whatsapp_bridge":@"imessage"] || [record[@"role"] isEqual:@"channel_control"]) ||
        ![peer[@"uid"] isEqual:@(getuid())] || ![peer isEqual:record[@"child_identity"]] ||
        ![host isKindOfClass:NSDictionary.class] || ![host[@"executable"] isEqual:ZSProcessIdentity(getpid())[@"executable"]] ||
        !ZSSameProcess(host)) return nil;
    char ready=0;
    if (!WriteFrame(fd,@{@"run":@"channels"}) || recv(fd,&ready,1,0)!=1 || ready!='R' ||
        !WriteFrame(fd,@{@"arguments":args,@"codex_home":NSNull.null})) return nil;
    timeout.tv_sec=65; // The resident waits up to 60 seconds for the original receipt.
    if (setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout)) return nil;
    *released=YES;
    return ZSWriteAll(fd,"S",1) ? ReadFrame(fd) : nil;
}

static int ChannelSend(NSString *root, NSArray<NSString *> *argv) {
    NSString *channel=argv[4];
    NSMutableDictionary *options=[NSMutableDictionary dictionary];
    NSMutableArray *files=[NSMutableArray array];
    for (NSUInteger i=5;i<argv.count;i++) {
        NSString *arg=argv[i];
        if ([arg isEqual:@"--json"]) continue;
        NSRange eq=[arg rangeOfString:@"="];
        NSString *key=eq.length ? [arg substringToIndex:eq.location] : arg;
        if (![@[@"--thread-id",@"--request-id",@"--text",@"--attachment",@"--to",@"--chat"] containsObject:key] ||
            (!eq.length && (i+1==argv.count || [argv[i+1] hasPrefix:@"--"]))) return 2;
        NSString *value=eq.length ? [arg substringFromIndex:eq.location+1] : argv[++i];
        if ([key isEqual:@"--attachment"]) [files addObject:value];
        else if (options[key]) return 2;
        else options[key]=value;
    }
    if (!options[@"--request-id"] || (options[@"--to"] && options[@"--chat"])) return 2;
    id target=options[@"--to"] ? @{@"to":options[@"--to"]} : options[@"--chat"] ? @{@"chat":options[@"--chat"]} : NSNull.null;
    NSDictionary *args=@{@"request_id":options[@"--request-id"], @"thread_id":options[@"--thread-id"] ?: NSNull.null,
        @"calling_thread_id":NSProcessInfo.processInfo.environment[@"CODEX_THREAD_ID"] ?: NSNull.null,
        @"target":target, @"text":options[@"--text"] ?: @"", @"attachments":files,
        @"expected_binding":NSNull.null, @"expected_files":NSNull.null};
    BOOL released=NO;
    int fd=socket(AF_UNIX,SOCK_STREAM,0);
    NSMutableDictionary *data=fd<0 ? nil : [ChannelExchange(fd,root,channel,args,&released) mutableCopy];
    if (fd>=0) close(fd);
    NSString *status=data[@"status"], *delivery=data[@"delivery_status"];
    id thread=[options[@"--thread-id"] length] ? options[@"--thread-id"] : args[@"calling_thread_id"];
    BOOL receipt=([status isEqual:@"queued"] || [status isEqual:@"existing"]) &&
        [data[@"channel"] isEqual:channel] && [data[@"request_id"] isEqual:args[@"request_id"]] &&
        [data[@"source_thread_id"] isEqual:thread] &&
        [data[@"queue_id"] isKindOfClass:NSString.class] && [data[@"queue_id"] hasPrefix:@"exp-"];
    BOOL sent=receipt && [delivery isEqual:@"SENT"];
    if (receipt) {
        if (!sent) data[@"error_code"]=[delivery isEqual:@"ERROR"] ?
            ([data[@"error"] isKindOfClass:NSString.class] ? data[@"error"] : @"ERROR") : @"delivery_unconfirmed";
    } else if (!([status isEqual:@"rejected"] || [status isEqual:@"publication_unconfirmed"]) ||
               ![data[@"error_code"] isKindOfClass:NSString.class]) {
        status=released ? @"publication_unconfirmed" : @"rejected";
        data=[@{@"error_code":released ? status : @"channel_unavailable"} mutableCopy];
    }
    [data removeObjectForKey:@"status"];
    data[@"channel"]=channel;
    data[@"request_id"]=args[@"request_id"];
    NSDictionary *response=@{@"schema_version":@1,@"command":[@"channel send " stringByAppendingString:channel],
        @"ok":@(sent),@"status":status,@"data":data,@"warnings":@[],
        @"errors":sent ? @[] : @[@{@"code":data[@"error_code"],@"component":channel,@"phase":@"send"}]};
    NSData *json=[NSJSONSerialization dataWithJSONObject:response options:0 error:NULL];
    if (!json || !ZSWriteAll(STDOUT_FILENO,json.bytes,json.length) || !ZSWriteAll(STDOUT_FILENO,"\n",1)) return 34;
    return sent ? 0 : 34;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        umask(0077);
        NSString *root=ZSRootPath(), *bundle=ZSBundlePath();
        NSMutableArray<NSString *> *arguments=[NSMutableArray array];
        for (int i=1; i<argc; i++) {
            NSString *argument=[NSString stringWithUTF8String:argv[i]];
            if (!argument) return 2;
            [arguments addObject:argument];
        }
        if ([arguments isEqual:@[@"--resident-maintenance"]]) return ZSRequestResidentExit(root,bundle);
        if (arguments.count>=5 && [[arguments subarrayWithRange:NSMakeRange(0,4)]
                isEqual:@[@"--installed-cli",@"--",@"channel",@"send"]] &&
                [@[@"imessage",@"whatsapp"] containsObject:arguments[4]]) return ChannelSend(root,arguments);
        if ([arguments.firstObject isEqual:@"--installed-cli"]) return ZSRunNative(arguments,root,bundle);
        if (arguments.count != 1 || ![@[@"resident",@"mail",@"imessage",@"whatsapp_bridge"] containsObject:arguments[0]]) return 2;
        NSDictionary *parent=ZSProcessIdentity(getppid());
        NSString *expected=[bundle stringByAppendingPathComponent:@"Contents/MacOS/ZeroSpace"];
        if (![parent[@"executable"] isEqual:expected] || ![parent[@"uid"] isEqual:@(getuid())]) return 5;
        if ([arguments[0] isEqual:@"resident"]) return ZSRunNative(@[@"--resident"],root,bundle);
        return ZSRunNative(@[@"--service",arguments[0]],root,bundle);
    }
}
