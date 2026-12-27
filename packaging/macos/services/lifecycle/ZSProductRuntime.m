#import "ZSProductRuntime.h"
#import <CommonCrypto/CommonDigest.h>
#include <libproc.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <string.h>
#include <stdlib.h>
#include <math.h>

NSString *ZSBundlePath(void) { return [NSHomeDirectory() stringByAppendingPathComponent:@"Applications/ZeroSpace.app"]; }
NSString *ZSBootID(void) {
    char bytes[128] = {0}; size_t size = sizeof bytes;
    if (sysctlbyname("kern.bootsessionuuid", bytes, &size, NULL, 0) || size == 0 || size > sizeof bytes) return @"";
    return [[NSString stringWithUTF8String:bytes] lowercaseString] ?: @"";
}
NSDictionary *ZSProcessIdentity(pid_t pid) {
    struct proc_bsdinfo info = {0}; char path[PROC_PIDPATHINFO_MAXSIZE] = {0};
    if (pid <= 0 || proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, sizeof info) != sizeof info
        || info.pbi_pid != (uint32_t)pid || !info.pbi_start_tvsec || info.pbi_start_tvusec >= 1000000) return nil;
    int count = proc_pidpath(pid, path, sizeof path);
    if (count <= 0 || (size_t)count >= sizeof path) return nil;
    NSString *executable = [[NSFileManager defaultManager] stringWithFileSystemRepresentation:path length:strlen(path)];
    if (!executable.isAbsolutePath) return nil;
    // Keep physical spelling across the native/Python owner boundary. Cocoa
    // can shorten /private/tmp to /tmp, which is not Path.resolve()'s identity.
    char *physical=realpath(executable.fileSystemRepresentation,NULL);
    if (!physical) return nil;
    executable = [[NSFileManager defaultManager] stringWithFileSystemRepresentation:physical length:strlen(physical)];
    free(physical);
    return @{ @"pid":@(pid), @"ppid":@(info.pbi_ppid), @"uid":@(info.pbi_uid),
              @"started_sec":@(info.pbi_start_tvsec), @"started_usec":@(info.pbi_start_tvusec),
              @"executable":executable };
}
BOOL ZSSameProcess(NSDictionary *identity) {
    NSNumber *pid = identity[@"pid"];
    return [pid isKindOfClass:NSNumber.class] && [ZSProcessIdentity(pid.intValue) isEqual:identity];
}
BOOL ZSSameBirth(NSDictionary *first, NSDictionary *second) {
    for (NSString *key in @[@"pid",@"started_sec",@"started_usec"]) {
        if (![first[key] isKindOfClass:NSNumber.class] || ![second[key] isKindOfClass:NSNumber.class] ||
            ![first[key] isEqual:second[key]]) return NO;
    }
    return YES;
}
static NSString *Hex(const unsigned char bytes[CC_SHA256_DIGEST_LENGTH]) {
    static const char digits[]="0123456789abcdef";
    char result[2*CC_SHA256_DIGEST_LENGTH];
    for (NSUInteger i=0;i<CC_SHA256_DIGEST_LENGTH;i++) {
        result[2*i]=digits[bytes[i]>>4];
        result[2*i+1]=digits[bytes[i]&15];
    }
    return [[NSString alloc] initWithBytes:result length:sizeof result encoding:NSASCIIStringEncoding];
}
NSString *ZSDataDigest(NSData *data) {
    unsigned char digest[CC_SHA256_DIGEST_LENGTH]; CC_SHA256(data.bytes,(CC_LONG)data.length,digest); return Hex(digest);
}
NSString *ZSFileDigest(NSString *path, NSError **error) {
    int fd = open(path.fileSystemRepresentation,O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC);
    struct stat a,b; BOOL ok = fd >= 0 && !fstat(fd,&a) && S_ISREG(a.st_mode);
    if (!ok) { if (fd >= 0) close(fd); ZSSetError(error,@"NATIVE_FILE_INVALID"); return nil; }
    CC_SHA256_CTX ctx; CC_SHA256_Init(&ctx); unsigned char buffer[65536], digest[CC_SHA256_DIGEST_LENGTH];
    for (;;) {
        ssize_t n = read(fd,buffer,sizeof buffer);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) { ok=NO; break; }
        if (!n) break;
        CC_SHA256_Update(&ctx,buffer,(CC_LONG)n);
    }
    ok = ok && !fstat(fd,&b) && a.st_size==b.st_size && a.st_mtimespec.tv_sec==b.st_mtimespec.tv_sec
         && a.st_mtimespec.tv_nsec==b.st_mtimespec.tv_nsec && a.st_ctimespec.tv_sec==b.st_ctimespec.tv_sec
         && a.st_ctimespec.tv_nsec==b.st_ctimespec.tv_nsec;
    close(fd);
    if (!ok) { ZSSetError(error,@"NATIVE_FILE_CHANGED"); return nil; }
    CC_SHA256_Final(digest,&ctx); return Hex(digest);
}
static NSComparisonResult ByteOrder(NSString *a,NSString *b) {
    // Preserve the exact UTF-8 order hashed by the installer, including Unicode normalization.
    @autoreleasepool {
        int n=strcmp(a.UTF8String,b.UTF8String);
        return n<0 ? NSOrderedAscending : (n>0 ? NSOrderedDescending : NSOrderedSame);
    }
}
NSString *ZSTreeDigest(NSString *path, NSError **error) {
    return ZSTreeDigestWithLimit(path,4096,error);
}
static NSData *EntryLine(NSString *path, NSString *entry, NSError **error) {
    NSString *full=[entry isEqual:@"."]?path:[path stringByAppendingPathComponent:entry];
    struct stat s; if (lstat(full.fileSystemRepresentation,&s)) { ZSSetError(error,@"NATIVE_TREE_CHANGED"); return nil; }
    NSMutableData *line=[NSMutableData data];
    NSArray<NSString *> *fields;
    if (S_ISDIR(s.st_mode)) fields=@[@"D",entry,[NSString stringWithFormat:@"0%03o",s.st_mode&07777]];
    else if (S_ISREG(s.st_mode)) {
        NSString *hash=ZSFileDigest(full,error); if (!hash) return nil;
        fields=@[@"F",entry,[NSString stringWithFormat:@"0%03o",s.st_mode&07777],
                 [NSString stringWithFormat:@"%lld",(long long)s.st_size],hash];
    } else if (S_ISLNK(s.st_mode)) {
        NSString *target=[[NSFileManager defaultManager] destinationOfSymbolicLinkAtPath:full error:error];
        if (!target) return nil;
        fields=@[@"L",entry,target];
    } else { ZSSetError(error,@"NATIVE_TREE_SPECIAL_FILE"); return nil; }
    for (NSUInteger i=0;i<fields.count;i++) {
        if (i) [line appendBytes:"\0" length:1];
        [line appendData:[fields[i] dataUsingEncoding:NSUTF8StringEncoding]];
    }
    [line appendBytes:"\n" length:1];
    return line;
}
static BOOL RuntimeCache(NSString *path, NSString *entry, NSString *component) {
    NSString *prefix=[component isEqual:@"app"]?@"venv/lib/python3.13/site-packages/":
                     [component isEqual:@"toolchain"]?@"python/lib/python3.13/":nil;
    if (!prefix || ![entry hasPrefix:prefix]) return NO;
    if (![entry hasSuffix:@"__pycache__"] && ![entry hasSuffix:@".pyc"]) return NO;
    NSString *full=[path stringByAppendingPathComponent:entry];
    struct stat item;
    if (lstat(full.fileSystemRepresentation,&item)) return NO;
    if ([entry.lastPathComponent isEqual:@"__pycache__"]) return S_ISDIR(item.st_mode);
    NSString *directory=full.stringByDeletingLastPathComponent;
    if (!S_ISREG(item.st_mode) || ![directory.lastPathComponent isEqual:@"__pycache__"] ||
        lstat(directory.fileSystemRepresentation,&item) || !S_ISDIR(item.st_mode)) return NO;
    static NSRegularExpression *pattern;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        pattern=[NSRegularExpression regularExpressionWithPattern:@"^(.+)\\.cpython-313(?:\\.opt-[12])?\\.pyc$" options:0 error:NULL];
    });
    NSString *name=entry.lastPathComponent;
    NSTextCheckingResult *match=[pattern firstMatchInString:name options:0 range:NSMakeRange(0,name.length)];
    if (!match || match.range.length!=name.length) return NO;
    NSString *source=[directory.stringByDeletingLastPathComponent
        stringByAppendingPathComponent:[[name substringWithRange:[match rangeAtIndex:1]] stringByAppendingString:@".py"]];
    return !lstat(source.fileSystemRepresentation,&item) && S_ISREG(item.st_mode);
}
static NSString *TreeDigest(NSString *path, NSUInteger limit, NSString *component, NSError **error) {
    if (!limit || limit>100000) { ZSSetError(error,@"NATIVE_TREE_LIMIT"); return nil; }
    struct stat root;
    if (!ZSNoLinks(path) || lstat(path.fileSystemRepresentation,&root) || !S_ISDIR(root.st_mode)) {
        ZSSetError(error,@"NATIVE_TREE_INVALID"); return nil;
    }
    NSDirectoryEnumerator *enumerator = [[NSFileManager defaultManager] enumeratorAtPath:path];
    if (!enumerator) { ZSSetError(error,@"NATIVE_TREE_UNAVAILABLE"); return nil; }
    NSMutableArray<NSString *> *entries=[NSMutableArray array];
    for (;;) {
        NSString *entry;
        @autoreleasepool { entry=[enumerator nextObject]; }
        if (!entry) break;
        if (component && RuntimeCache(path,entry,component)) continue;
        [entries addObject:entry];
        if (entries.count>limit) { ZSSetError(error,@"NATIVE_TREE_LIMIT"); return nil; }
    }
    [entries sortUsingComparator:^NSComparisonResult(NSString *a,NSString *b){return ByteOrder(a,b);}];
    [entries insertObject:@"." atIndex:0];
    CC_SHA256_CTX ctx; CC_SHA256_Init(&ctx);
    // Read a bounded batch concurrently. Only the caller updates the digest
    // and reports the first error, both in the installer's exact byte order.
    enum { batchSize=64 };
    for (NSUInteger start=0; start<entries.count; start+=batchSize) {
        NSUInteger count=MIN(batchSize,entries.count-start);
        NSData *lines[batchSize]={nil};
        NSError *failures[batchSize]={nil};
        NSData *__strong *output=lines;
        NSError *__strong *errors=failures;
        void (^readEntry)(size_t)=^(size_t i) {
            @autoreleasepool {
                NSError *failure=nil;
                output[i]=EntryLine(path,entries[start+i],&failure);
                errors[i]=failure;
            }
        };
        if (count==batchSize) dispatch_apply(count,DISPATCH_APPLY_AUTO,readEntry);
        else for (NSUInteger i=0;i<count;i++) readEntry(i);
        for (NSUInteger i=0;i<count;i++) {
            if (!lines[i]) { if (error) *error=failures[i]; return nil; }
            CC_SHA256_Update(&ctx,lines[i].bytes,(CC_LONG)lines[i].length);
        }
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH]; CC_SHA256_Final(digest,&ctx); return Hex(digest);
}
NSString *ZSTreeDigestWithLimit(NSString *path, NSUInteger limit, NSError **error) {
    NSString *digest;
    NSError *failure=nil;
    @autoreleasepool { digest=TreeDigest(path,limit,nil,&failure); }
    if (!digest && error) *error=failure;
    return digest;
}
BOOL ZSProductTreeMatches(NSString *path, NSString *component, NSString *expected, NSError **error) {
    if (([component isEqual:@"app"] || [component isEqual:@"toolchain"]) &&
        [TreeDigest(path,100000,component,NULL) isEqual:expected]) return YES;
    return [ZSTreeDigestWithLimit(path,100000,error) isEqual:expected];
}
static int OpenLock(NSString *path, BOOL exclusive, BOOL create, NSError **error) {
    if (!ZSNoLinks(path)) { ZSSetError(error,@"NATIVE_PATH_UNSAFE"); return -1; }
    int fd=open(path.fileSystemRepresentation,(create?(O_RDWR|O_CREAT):O_RDONLY)|O_NOFOLLOW|O_CLOEXEC,0600);
    struct stat a,b;
    BOOL safe=fd>=0 && !fstat(fd,&a) && !lstat(path.fileSystemRepresentation,&b)
              && S_ISREG(a.st_mode) && a.st_uid==getuid() && (a.st_mode&0777)==0600
              && a.st_dev==b.st_dev && a.st_ino==b.st_ino;
    if (!safe) { if(fd>=0)close(fd); ZSSetError(error,@"NATIVE_LOCK_INVALID");return -1; }
    if(flock(fd,(exclusive?LOCK_EX:LOCK_SH)|LOCK_NB)) {
        close(fd);ZSSetError(error,@"NATIVE_BUSY");return -1;
    }
    return fd;  // The owning caller closes; borrowers never unlock it.
}
int ZSOpenLock(NSString *path, BOOL exclusive, NSError **error) { return OpenLock(path,exclusive,YES,error); }
int ZSOpenExistingLock(NSString *path, NSError **error) { return OpenLock(path,NO,NO,error); }
NSString *ZSClassify(NSArray<NSString *> *args) {
    if(!args.count)return @"USAGE";
    NSString *command=args[0];
    if([command isEqual:@"doctor"] && args.count>1) {
        if([@[@"route",@"repair",@"add-host",@"relay"] containsObject:args[1]])return @"EX";
        if(![args[1] hasPrefix:@"--"] && ![args[1] isEqual:@"status"])return @"USAGE";
    }
    if([command isEqual:@"credentials"])return args.count>1 && [@[@"login",@"api-key"] containsObject:args[1]]?@"SH":@"USAGE";
    if([@[@"version",@"status",@"doctor",@"check"] containsObject:command])return @"SH";
    if([command isEqual:@"permission"])return (args.count>1 && [@[@"status",@"request"] containsObject:args[1]])?@"SH":@"USAGE";
    if([command isEqual:@"audio"] && args.count>1) {
        if([args[1] isEqual:@"status"])return @"SH";
        if([args[1] isEqual:@"setup"])return @"EX";
        return @"USAGE";
    }
    if([command isEqual:@"update"])return [args containsObject:@"--check"]?@"SH":@"MAINTENANCE";
    if([@[@"recover",@"uninstall"] containsObject:command])return @"MAINTENANCE";
    if([command isEqual:@"pair"] && args.count>1 && [args[1] isEqual:@"whatsapp"])return @"EX";
    if(args.count>=2 && [command isEqual:@"messaging"] && [args[1] isEqual:@"send"]) {
        // Internal sends serialize their records under ConversationStore. Hold the shared
        // installation lock so they can run alongside services, but never during maintenance.
        NSArray *options=@[@"--to",@"--message",@"--message-file",@"--reference",@"--attachment",@"--confirm",@"--json",
                           @"--after-turn",@"--model",@"--thinking",@"--conversation-subject",@"--return-message",@"--return-model",@"--return-thinking"];
        BOOL confirm=NO, to=NO, body=NO;
        for(NSUInteger i=2;i<args.count;i++) {
            NSString *key=[args[i] componentsSeparatedByString:@"="].firstObject;
            if([key hasPrefix:@"-"] && ![options containsObject:key])return @"EX";
            confirm |= [key isEqual:@"--confirm"];
            to |= [key isEqual:@"--to"];
            body |= [key isEqual:@"--message"] || [key isEqual:@"--message-file"];
        }
        return confirm || (to && body) ? @"SH" : @"EX";
    }
    if(args.count>=2 && [command isEqual:@"messaging"] && [@[@"read", @"conversations"] containsObject:args[1]])return @"SH";
    if(args.count>=2 && [command isEqual:@"messaging"] && [args[1] isEqual:@"status"])return @"SH";
    if(args.count>=3 && [command isEqual:@"messaging"] && [args[1] isEqual:@"reader"] && [args[2] isEqual:@"status"])return @"SH";
    if(args.count>=3 && [command isEqual:@"messaging"] && [args[1] isEqual:@"reader"] && [args[2] isEqual:@"recover"])return @"EX";
    if(args.count>=2 && [command isEqual:@"channel"] && [args[1] isEqual:@"reply-once"])return @"EX";
    if(args.count>=3 && [command isEqual:@"channel"] && [args[1] isEqual:@"people"] &&
       [@[@"list",@"find",@"add",@"update",@"link",@"unlink",@"revoke",
          @"policy",@"set-input",@"set-routine",@"grant",@"withdraw"] containsObject:args[2]])return @"SH";
    if(args.count>=3 && [command isEqual:@"channel"] && [@[@"imessage",@"whatsapp"] containsObject:args[2]]) {
        if([args[2] isEqual:@"imessage"] && [args[1] isEqual:@"identities"])return @"SH";
        if([args[2] isEqual:@"imessage"] && [args[1] isEqual:@"binding"]) {
            for(NSUInteger i=3;i<args.count;i++)
                if([[args[i] componentsSeparatedByString:@"="].firstObject isEqual:@"--identity"])return @"EX";
            return @"SH";
        }
        if([args[2] isEqual:@"imessage"] && [args[1] isEqual:@"destination"]) {
            NSArray *setters=@[@"--proactive-recipient",@"--clear-proactive-recipient",@"--self-alias"];
            for(NSUInteger i=3;i<args.count;i++)
                if([setters containsObject:[args[i] componentsSeparatedByString:@"="].firstObject])return @"EX";
            return @"SH";
        }
        if([@[@"status",@"delivery",@"send"] containsObject:args[1]])return @"SH";
        if([@[@"card",@"enable",@"disable"] containsObject:args[1]])return @"EX";
        if([args[2] isEqual:@"imessage"] && [args[1] isEqual:@"resolve"])return @"EX";
        if([args[2] isEqual:@"whatsapp"]) {
            if([args[1] isEqual:@"pair-wait"])return @"WAIT";
            if([@[@"pair-start",@"pair-cancel",@"unlink"] containsObject:args[1]])return @"EX";
        }
    }
    return @"USAGE";
}
