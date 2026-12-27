#import "ZSApp.h"
#import "ZSProductRuntime.h"
#import <Cocoa/Cocoa.h>
#import <Carbon/Carbon.h>
#import <Security/Security.h>
#import <Security/AuthSession.h>
#include <sys/file.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <spawn.h>
#include <poll.h>
#include <fcntl.h>
#include <unistd.h>
#include <signal.h>
#include <errno.h>
#include <time.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <arpa/inet.h>
#include <os/log.h>

#ifdef ZS_ENTRY_FIXTURE
// The entry test never runs the licensed production service.
int ZSLicenseMain(int argc, const char *argv[]) { (void)argc; (void)argv; return 2; }
extern pid_t ZSFixtureWaitpid(pid_t child, int *status, int options);
extern int ZSFixtureExecv(const char *path, char *const values[]);
#define ZSExecv ZSFixtureExecv
#define ZSWaitpid ZSFixtureWaitpid
#else
#define ZSWaitpid waitpid
#define ZSExecv execv
#endif

static BOOL Text(id value) { return [value isKindOfClass:NSString.class] && [value length]>0; }
static BOOL Hash(id value) {
    return Text(value) && [value length]==64 &&
        [[NSRegularExpression regularExpressionWithPattern:@"^[0-9a-f]{64}$" options:0 error:NULL]
          numberOfMatchesInString:value options:0 range:NSMakeRange(0,64)]==1;
}
static BOOL Object(id value) { return [value isKindOfClass:NSDictionary.class]; }
static BOOL One(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value)!=CFBooleanGetTypeID()
        && [value isEqual:@1];
}
static BOOL Keys(NSDictionary *object, NSArray<NSString *> *keys) {
    return Object(object) && [[NSSet setWithArray:object.allKeys] isEqual:[NSSet setWithArray:keys]];
}
static NSString *PhysicalPath(NSString *path) {
    if (!Text(path) || [path rangeOfString:@"\0"].location!=NSNotFound) return nil;
    char *physical=realpath(path.fileSystemRepresentation,NULL);
    if (!physical) return nil;
    NSString *resolved=[[NSFileManager defaultManager] stringWithFileSystemRepresentation:physical length:strlen(physical)];
    free(physical);
    return resolved;
}
static BOOL Canonical(NSString *path) {
    if (!Text(path) || ![path hasPrefix:@"/"] || [path rangeOfString:@"\0"].location!=NSNotFound) return NO;
    if ([path isEqual:@"/"]) return YES;
    NSArray<NSString *> *parts=[path componentsSeparatedByString:@"/"];
    for (NSUInteger i=1;i<parts.count;i++) {
        if (!parts[i].length || [parts[i] isEqual:@"."] || [parts[i] isEqual:@".."]) return NO;
    }
    // Foundation puede abreviar /private/var a su alias /var. La identidad
    // compartida con Python conserva la ruta física, también en temporales.
    NSString *existing=path;
    NSMutableArray<NSString *> *missing=[NSMutableArray array];
    while (YES) {
        struct stat info;
        if (!lstat(existing.fileSystemRepresentation,&info) && S_ISLNK(info.st_mode)) return NO;
        NSString *canonical=PhysicalPath(existing);
        if (canonical) {
            for (NSString *part in missing.reverseObjectEnumerator) canonical=[canonical stringByAppendingPathComponent:part];
            return [path isEqual:canonical];
        }
        // El origen de una instalación terminada puede haberse retirado.
        if (errno!=ENOENT || [existing isEqual:@"/"]) return NO;
        [missing addObject:existing.lastPathComponent];
        existing=existing.stringByDeletingLastPathComponent;
    }
}
static BOOL Present(NSString *path) {
    struct stat entry; return !lstat(path.fileSystemRepresentation,&entry) || errno!=ENOENT;
}
static NSString *UTC(void) {
    NSISO8601DateFormatter *formatter = [NSISO8601DateFormatter new];
    formatter.timeZone = [NSTimeZone timeZoneForSecondsFromGMT:0];
    return [formatter stringFromDate:NSDate.date];
}
static double Monotonic(void) {
    struct timespec value; clock_gettime(CLOCK_MONOTONIC,&value);
    return value.tv_sec + value.tv_nsec/1e9;
}
static double VersionClock(NSString *root, BOOL wall) {
#ifdef ZS_ENTRY_FIXTURE
    NSDictionary *clock=ZSReadObject([root stringByAppendingPathComponent:@"config/fixture-version-clock.json"],4096,NULL);
    id value=clock[wall?@"wall":@"monotonic"];
    if([value isKindOfClass:NSNumber.class] && isfinite([value doubleValue]) && [value doubleValue]>=0)return [value doubleValue];
#else
    (void)root;
#endif
    return wall?NSDate.date.timeIntervalSince1970:Monotonic();
}
static BOOL SupervisorCommand=NO;
static NSString *LastFailure=nil;
static int Failure(NSString *code, int status) {
    if (SupervisorCommand) LastFailure=code;
    else fprintf(stderr,"%s\n",code.UTF8String);
    return status;
}

static OSStatus MessagesAutomation(NSString *root, BOOL request) {
#ifdef ZS_ENTRY_FIXTURE
    // Fixture-only provider: never contact TCC or Messages.
    NSDictionary *fixture=ZSReadObject([root stringByAppendingPathComponent:@"config/fixture-automation.json"],4096,NULL);
    NSString *path=[root stringByAppendingPathComponent:@"state/automation-calls.jsonl"];
    int fd=open(path.fileSystemRepresentation,O_WRONLY|O_APPEND|O_CREAT|O_NOFOLLOW|O_CLOEXEC,0600);
    if(fd>=0){ZSWriteAll(fd,request?"true\n":"false\n",request?5:6);close(fd);}
    return fixture?[fixture[request?@"request":@"query"] intValue]:noErr;
#else
    (void)root;
    NSData *target=[@"com.apple.MobileSMS" dataUsingEncoding:NSUTF8StringEncoding];
    AEAddressDesc address={typeNull,NULL};
    OSStatus status=AECreateDesc(typeApplicationBundleID,target.bytes,target.length,&address);
    if(status==noErr)status=AEDeterminePermissionToAutomateTarget(&address,'icht','send',request);
    AEDisposeDesc(&address);return status;
#endif
}

#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static NSDictionary *AutomationResult(OSStatus status, BOOL requested) {
    NSString *state=status==noErr?@"pass":status==errAEEventWouldRequireUserConsent?@"not_checked":
        status==errAEEventNotPermitted?@"denied":@"error";
    return @{@"operation":@"messages-automation",@"target":@"com.apple.MobileSMS",@"status":state,
             @"osstatus":@(status),@"requested_prompt":@(requested),@"checked_at":UTC()};
}

#endif
static BOOL InstallOutputConfirmed(NSString *root, NSError **error) {
    NSArray *siblings=[[NSFileManager defaultManager] contentsOfDirectoryAtPath:root.stringByDeletingLastPathComponent error:error];
    if(!siblings)return NO;
    for(NSString *name in siblings)if([name hasPrefix:@".ZeroSpace.install-output-unconfirmed."]){
        ZSSetError(error,@"NATIVE_RECOVERY_REQUIRED");return NO;
    }
    return YES;
}

static NSString *LifecycleExecutable(NSString *root, NSString *bundle) {
#ifdef ZS_PRODUCT_LIFECYCLE
    (void)bundle;
    return [root stringByAppendingPathComponent:@"app/libexec/zerospace-service"];
#else
    (void)root;
    return [bundle stringByAppendingPathComponent:@"Contents/MacOS/ZeroSpace"];
#endif
}

NSString *ZSSelectMode(NSArray<NSString *> *arguments) {
    if (!arguments.count) return @"resident";
    if([arguments isEqual:@[@"--resident"]])return @"resident";
    if (arguments.count>=2 && [arguments[0] isEqual:@"--installed-cli"] && [arguments[1] isEqual:@"--"])
        return @"cli";
    if (arguments.count==2 && [arguments[0] isEqual:@"--service"] &&
        [@[@"imessage",@"whatsapp_bridge",@"mail"] containsObject:arguments[1]]) return arguments[1];
    return @"usage";
}

static NSDictionary *ReadReceipt(NSString *root, NSString *bundle, NSError **error) {
    if (!Canonical(root) || !Canonical(bundle) || !ZSPrivateDirectory(root,NO,error)) return nil;
    NSDictionary *receipt=ZSReadObject([root stringByAppendingPathComponent:@"config/native-app.json"],65536,error);
    NSArray *keys=@[@"schema_version",@"bundle_id",@"launch_mode",@"host_version",@"host_source_sha256",
                    @"host_tree_sha256",@"status",@"product_release_id",@"product_manifest_sha256",
                    @"transaction_id",@"source_directory",@"expected_manifest_sha256"];
    NSDictionary *info=[NSDictionary dictionaryWithContentsOfFile:[bundle stringByAppendingPathComponent:@"Contents/Info.plist"]];
    if (!Keys(receipt,keys) || !One(receipt[@"schema_version"]) ||
        ![receipt[@"bundle_id"] isEqual:@"com.alohapeople.zerospace"] ||
        ![receipt[@"launch_mode"] isEqual:@"native_wrapper_v1"] ||
        ![receipt[@"host_version"] isEqual:ZS_HOST_VERSION] ||
        !Hash(receipt[@"host_source_sha256"]) || !Hash(receipt[@"host_tree_sha256"]) ||
        !Hash(receipt[@"expected_manifest_sha256"]) || !Text(receipt[@"transaction_id"]) ||
        !Canonical(receipt[@"source_directory"]) ||
        ![@[@"prepared",@"installed"] containsObject:receipt[@"status"]] ||
        ([receipt[@"status"] isEqual:@"prepared"] &&
         (receipt[@"product_release_id"]!=NSNull.null || receipt[@"product_manifest_sha256"]!=NSNull.null)) ||
        ![info[@"CFBundleIdentifier"] isEqual:receipt[@"bundle_id"]] ||
        ![info[@"CFBundleVersion"] isEqual:ZS_HOST_VERSION] ||
        ![info[@"CFBundleExecutable"] isEqual:@"ZeroSpace"] ||
        ![ZSTreeDigest(bundle,error) isEqual:receipt[@"host_tree_sha256"]]) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
    }
    return receipt;
}

static NSDictionary *Receipt(NSString *root, NSString *bundle, NSError **error) {
    NSError *failure=nil;
    NSDictionary *receipt;
    @autoreleasepool { receipt=ReadReceipt(root,bundle,&failure); }
    if (!receipt && error) *error=failure;
    return receipt;
}

static NSDictionary *ValidateLocalPair(NSString *root, NSString *bundle, BOOL preparedLegacy, NSError **error) {
    NSDictionary *receipt=Receipt(root,bundle,error);
    NSDictionary *metadata=ZSReadObject([root stringByAppendingPathComponent:@"config/installed-release.json"],1048576,error);
    if (!receipt || !Object(metadata) || ![receipt[@"status"] isEqual:preparedLegacy?@"prepared":@"installed"] ||
        !One(metadata[@"schema_version"]) || !One(metadata[@"manifest_schema"]) ||
        !Text(metadata[@"release_id"]) || !Text(metadata[@"transaction_id"]) ||
        !Hash(metadata[@"manifest_sha256"]) ||
        (!preparedLegacy && (![receipt[@"product_release_id"] isEqual:metadata[@"release_id"]] ||
        ![receipt[@"product_manifest_sha256"] isEqual:metadata[@"manifest_sha256"]] ||
        ![receipt[@"expected_manifest_sha256"] isEqual:metadata[@"manifest_sha256"]] ||
        ![receipt[@"transaction_id"] isEqual:metadata[@"transaction_id"]])) ||
        !Object(metadata[@"toolchain"]) || !Text(metadata[@"toolchain"][@"python"]) ||
        ![metadata[@"release_assets"] isKindOfClass:NSArray.class] ||
        !Object(metadata[@"installed_components"])) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
    }
    NSString *pythonVersion=metadata[@"toolchain"][@"python"];
    if ([[NSRegularExpression regularExpressionWithPattern:@"^3\\.13\\.[0-9]+$" options:0 error:NULL]
         numberOfMatchesInString:pythonVersion options:0 range:NSMakeRange(0,pythonVersion.length)]!=1) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
    }
    NSMutableDictionary *assets=[NSMutableDictionary dictionary], *versions=[NSMutableDictionary dictionary];
    for (id asset in metadata[@"release_assets"]) {
        if (!Object(asset) || !Text(asset[@"id"]) || !Hash(asset[@"sha256"]) || assets[asset[@"id"]]) {
            ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
        }
        assets[asset[@"id"]]=asset[@"sha256"];
        if (Text(asset[@"version"])) versions[asset[@"id"]]=asset[@"version"];
    }
    if (![versions[@"python"] isEqual:pythonVersion] ||
        (!preparedLegacy && ![assets[@"native-host-source"] isEqual:receipt[@"host_source_sha256"]]) ||
        ![ZSFileDigest([root stringByAppendingPathComponent:@"app/zerospace_installer.pyz"],error) isEqual:assets[@"installer"]]) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
    }
    for (NSString *name in @[@"app",@"bin",@"toolchain"]) {
        id component=metadata[@"installed_components"][name];
        if (!Object(component) || ![component[@"path"] isEqual:name] || !Hash(component[@"sha256"]) ||
            !ZSProductTreeMatches([root stringByAppendingPathComponent:name],name,component[@"sha256"],error)) {
            ZSSetError(error,@"HOST_PRODUCT_MISMATCH"); return nil;
        }
    }
    NSString *launcher=[root stringByAppendingPathComponent:@"bin/zerospace"];struct stat info;
    if(lstat(launcher.fileSystemRepresentation,&info) || !S_ISREG(info.st_mode) || info.st_uid!=getuid()
       || ((info.st_mode&0777)!=0700 && (info.st_mode&0777)!=0755)) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH");return nil;
    }
    NSData *bytes=ZSReadData(launcher,65536,NO,error);
    NSString *text=bytes?[[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding]:nil;
    NSRegularExpression *profile=[NSRegularExpression regularExpressionWithPattern:@"^if \\[ '(legacy|native_wrapper_v1)' = native_wrapper_v1 \\]; then$" options:NSRegularExpressionAnchorsMatchLines error:NULL];
    NSArray *matches=text?[profile matchesInString:text options:0 range:NSMakeRange(0,text.length)]:@[];
    if(matches.count!=1 || ![[text substringWithRange:[matches[0] rangeAtIndex:1]] isEqual:preparedLegacy?@"legacy":@"native_wrapper_v1"]) {
        ZSSetError(error,@"HOST_PRODUCT_MISMATCH");return nil;
    }
    return receipt;
}
NSDictionary *ZSValidateInstalled(NSString *root, NSString *bundle, NSError **error) {
    NSError *failure=nil;
    NSDictionary *receipt;
    @autoreleasepool { receipt=ValidateLocalPair(root,bundle,NO,&failure); }
    if (!receipt && error) *error=failure;
    return receipt;
}

static BOOL NoPendingLifecycleTransactions(NSString *root, NSError **error) {
    // With L free, a leftover grant is recovery evidence, never authority.
    // Inspect existence only; grant contents are read only on actual contention.
    struct stat permitInfo;
    if (!lstat([root stringByAppendingPathComponent:@"state/native-app/start-permit.json"].fileSystemRepresentation,&permitInfo)
        || errno!=ENOENT) {
        ZSSetError(error,@"NATIVE_RECOVERY_REQUIRED"); return NO;
    }
    NSArray *siblings=[[NSFileManager defaultManager] contentsOfDirectoryAtPath:root.stringByDeletingLastPathComponent error:error];
    if (!siblings) return NO;
    for (NSString *name in siblings) if ([name hasPrefix:@".ZeroSpace.transaction."] && [name hasSuffix:@".json"]) {
        ZSSetError(error,@"NATIVE_RECOVERY_REQUIRED"); return NO;
    }
    // This existing journal also blocks admission; no implicit recovery here.
    if ([[NSFileManager defaultManager] fileExistsAtPath:[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.skill-repair.json"]]) {
        ZSSetError(error,@"NATIVE_RECOVERY_REQUIRED"); return NO;
    }
    return YES;
}

static BOOL NoPendingTransactions(NSString *root, NSError **error) {
    return InstallOutputConfirmed(root,error) && NoPendingLifecycleTransactions(root,error);
}

static BOOL PairMatches(NSDictionary *pair, NSDictionary *metadata, NSDictionary *receipt) {
    return Keys(pair,@[@"launch_mode",@"release_id",@"manifest_sha256",@"transaction_id",@"host_source_sha256",@"host_tree_sha256",@"installed_components"])
        && [pair[@"launch_mode"] isEqual:@"native_wrapper_v1"]
        && [pair[@"release_id"] isEqual:metadata[@"release_id"]]
        && [pair[@"manifest_sha256"] isEqual:metadata[@"manifest_sha256"]]
        && [pair[@"transaction_id"] isEqual:metadata[@"transaction_id"]]
        && [pair[@"host_source_sha256"] isEqual:receipt[@"host_source_sha256"]]
        && [pair[@"host_tree_sha256"] isEqual:receipt[@"host_tree_sha256"]]
        && [pair[@"installed_components"] isEqual:metadata[@"installed_components"]];
}

static BOOL IdentityShape(NSDictionary *identity) {
    if (!Keys(identity,@[@"pid",@"ppid",@"uid",@"started_sec",@"started_usec",@"executable"])) return NO;
    for (NSString *key in @[@"pid",@"ppid",@"uid",@"started_sec",@"started_usec"]) {
        id value=identity[key];
        if (![value isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)value)==CFBooleanGetTypeID()
            || [value doubleValue]<0 || [value doubleValue]!=[value unsignedLongLongValue]) return NO;
    }
    // Foundation abbreviates /private/tmp to /tmp; process identities must
    // instead use the same physical path as Python's strict Path.resolve().
    NSString *path=identity[@"executable"];
    NSString *physical=PhysicalPath(path);
    BOOL canonical=physical && [path isEqual:physical];
    return [identity[@"pid"] intValue]>0 && [identity[@"started_sec"] unsignedLongLongValue]>0
        && [identity[@"started_usec"] unsignedLongLongValue]<1000000 && canonical;
}

static BOOL RemovalRollbackMatches(NSDictionary *journal, NSString *root, NSDictionary *metadata, NSDictionary *receipt,
                                   NSArray *managedLabels) {
    NSDictionary *previous=journal[@"removal_predecessor"],*digests=journal[@"predecessor_receipt_sha256"];
    NSString *tx=journal[@"transaction_id"];
    if(!Keys(previous,@[@"kind",@"pair",@"prepared_receipt"]) || ![previous[@"kind"] isEqual:@"installed"]
       || previous[@"prepared_receipt"]!=NSNull.null || ![previous[@"pair"] isEqual:journal[@"previous_pair"]]
       || !Keys(digests,@[@"installed_metadata",@"native_receipt"])
       || ![digests[@"installed_metadata"] isEqual:ZSFileDigest([root stringByAppendingPathComponent:@"config/installed-release.json"],NULL)]
       || ![digests[@"native_receipt"] isEqual:ZSFileDigest([root stringByAppendingPathComponent:@"config/native-app.json"],NULL)]
       || journal[@"target_pair"]!=NSNull.null || ![journal[@"target_running_labels"] isEqual:@[]]
       || ![journal[@"external_files"] isEqual:@[]] || ![journal[@"temporary_paths"] isEqual:@[]]
       || ![journal[@"retired_backups"] isEqual:@[]] || journal[@"removal_cleanup"]!=NSNull.null || journal[@"cleanup_inventory_sha256"]!=NSNull.null
       || Present([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:
           [NSString stringWithFormat:@".ZeroSpace.uninstall-receipt.%@.json",tx]]))return NO;
    NSArray *rows=journal[@"removed_entries"],*labels=journal[@"managed_labels"];
    NSArray *required=@[@"APP",@"app",@"bin",@"toolchain",@"installed_metadata",@"native_receipt"];
    if(![labels isKindOfClass:NSArray.class] || [NSSet setWithArray:labels].count!=labels.count ||
       ![[NSSet setWithArray:labels] isSubsetOfSet:[NSSet setWithArray:managedLabels]] ||
       ![rows isKindOfClass:NSArray.class] || rows.count<required.count || rows.count>required.count+labels.count+1)return NO;
    NSMutableSet *seen=[NSMutableSet set];
    NSString *home=root.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent;
    for(NSDictionary *row in rows) {
        if(!Object(row))return NO;
        NSString *role=row[@"role"],*destination=nil,*backup=nil,*digest=nil,*kind=@"file";
        if(!Keys(row,@[@"role",@"destination",@"backup",@"kind",@"sha256"]) || !Text(role) || !Hash(row[@"sha256"]) || [seen containsObject:role])return NO;
        [seen addObject:role];
        if([role isEqual:@"APP"]) {
            destination=[home stringByAppendingPathComponent:@"Applications/ZeroSpace.app"];kind=@"directory";digest=receipt[@"host_tree_sha256"];
        } else if([@[@"app",@"bin",@"toolchain"] containsObject:role]) {
            destination=[root stringByAppendingPathComponent:role];kind=@"directory";digest=metadata[@"installed_components"][role][@"sha256"];
            backup=[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".%@.previous.%@",role,tx]];
        } else if([role isEqual:@"installed_metadata"]) {
            destination=[root stringByAppendingPathComponent:@"config/installed-release.json"];digest=digests[role];
            backup=[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".installed-release.previous.%@",tx]];
        } else if([role isEqual:@"native_receipt"]) {
            destination=[root stringByAppendingPathComponent:@"config/native-app.json"];digest=digests[role];
        } else if([role hasPrefix:@"plist:"]) {
            NSString *label=[role substringFromIndex:6];
            // The installer preserves this plist without managing it as a service.
            if(![labels containsObject:label] && ![label isEqual:@"com.alohapeople.zerospace.caffeinate"])return NO;
            destination=[[home stringByAppendingPathComponent:@"Library/LaunchAgents"] stringByAppendingPathComponent:
                [label stringByAppendingString:@".plist"]];digest=ZSFileDigest(destination,NULL);
        } else return NO;
        if(!backup)backup=[destination.stringByDeletingLastPathComponent stringByAppendingPathComponent:
            [NSString stringWithFormat:@".%@.previous.%@",destination.lastPathComponent,tx]];
        if(![row[@"destination"] isEqual:destination] || ![row[@"backup"] isEqual:backup]
           || ![row[@"kind"] isEqual:kind] || ![row[@"sha256"] isEqual:digest] || Present(backup))return NO;
    }
    return [[NSSet setWithArray:required] isSubsetOfSet:seen];
}

static BOOL StartPermit(NSString *root, NSString *role, NSDictionary *receipt, NSError **error) {
    // Called only after an actual nonblocking service-L SH attempt found EX busy.
    NSDictionary *permit=ZSReadObject([root stringByAppendingPathComponent:@"state/native-app/start-permit.json"],65536,error);
    NSDictionary *projection=ZSReadObject([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],65536,error);
    NSDictionary *metadata=ZSReadObject([root stringByAppendingPathComponent:@"config/installed-release.json"],1048576,error);
    NSString *label=@{@"imessage":@"com.alohapeople.zerospace.imessage",@"whatsapp_bridge":@"com.alohapeople.zerospace.whatsapp-bridge",@"mail":@"com.alohapeople.zerospace.mail",@"resident":@"com.alohapeople.zerospace.resident"}[role];
    NSArray *fixed=@[@"com.alohapeople.zerospace.imessage",@"com.alohapeople.zerospace.whatsapp-bridge",@"com.alohapeople.zerospace.whatsapp-baileys",@"com.alohapeople.zerospace.mail",@"com.alohapeople.zerospace.resident"];
    id owner=permit[@"owner_identity"],labels=permit[@"labels"];
    NSString *operation=permit[@"operation_id"], *reason=permit[@"reason"];
    NSUUID *uuid=Text(operation)?[[NSUUID alloc] initWithUUIDString:operation]:nil;
    BOOL valid=Keys(permit,@[@"schema_version",@"operation_id",@"owner_identity",@"reason",@"transaction_id",@"release_id",@"manifest_sha256",@"host_source_sha256",@"labels",@"created_at"])
        && One(permit[@"schema_version"]) && uuid && [uuid.UUIDString.lowercaseString isEqual:operation]
        && IdentityShape(owner)
        && [owner[@"uid"] unsignedIntValue]==getuid() && ZSSameProcess(owner)
        && Keys(projection,@[@"schema_version",@"owner_identity"]) && One(projection[@"schema_version"])
        && [projection[@"owner_identity"] isEqual:owner]
        && [labels isKindOfClass:NSArray.class] && [labels count]>0 && [labels count]<=fixed.count
        && [[NSSet setWithArray:labels] count]==[labels count] && [labels containsObject:label]
        && [[NSSet setWithArray:labels] isSubsetOfSet:[NSSet setWithArray:fixed]]
        && [permit[@"release_id"] isEqual:metadata[@"release_id"]]
        && [permit[@"manifest_sha256"] isEqual:metadata[@"manifest_sha256"]]
        && [permit[@"host_source_sha256"] isEqual:receipt[@"host_source_sha256"]]
        && Text(permit[@"created_at"]) && [[NSISO8601DateFormatter new] dateFromString:permit[@"created_at"]];
    NSArray *siblings=[[NSFileManager defaultManager] contentsOfDirectoryAtPath:root.stringByDeletingLastPathComponent error:error];
    NSMutableArray *journals=[NSMutableArray array];
    for (NSString *name in siblings) if ([name hasPrefix:@".ZeroSpace.transaction."] && [name hasSuffix:@".json"]) [journals addObject:name];
    valid=valid && siblings && ![[NSFileManager defaultManager] fileExistsAtPath:[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.skill-repair.json"]];
    if (valid && [@[@"resume",@"channel_enable"] containsObject:reason]) {
        valid=permit[@"transaction_id"]==NSNull.null && journals.count==0;
    } else if (valid && [@[@"committed",@"rolled_back"] containsObject:reason]) {
        NSString *tx=permit[@"transaction_id"];
        NSString *name=Text(tx)?[NSString stringWithFormat:@".ZeroSpace.transaction.%@.json",tx]:@"";
        NSDictionary *journal=journals.count==1 && [journals.firstObject isEqual:name]
            ? ZSReadObject([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:name],65536,error):nil;
        NSString *terminal=[reason isEqual:@"committed"]?@"COMMITTED":@"ROLLED_BACK";
        id steps=journal[@"completed_steps"];
        NSMutableArray *journalKeys=[@[@"transaction_id",@"target_release_id",@"old_present",@"previously_running_labels",@"target_running_labels",@"managed_labels",@"completed_steps",@"external_files",@"temporary_paths",@"schema_version",@"operation",@"operation_id",@"target_manifest_sha256",@"target_pair",@"previous_pair"] mutableCopy];
        BOOL removal=[journal[@"operation"] isEqual:@"native_uninstall"];
        if(removal)[journalKeys addObjectsFromArray:@[@"removal_predecessor",@"removed_entries",@"predecessor_receipt_sha256",@"removal_commit_payload",@"removal_cleanup",@"retired_backups",@"cleanup_inventory_sha256"]];
        valid=Keys(journal,journalKeys)
            && One(journal[@"schema_version"]) && (removal?([reason isEqual:@"rolled_back"] && RemovalRollbackMatches(journal,root,metadata,receipt,fixed)):
                [@[@"product",@"host_product"] containsObject:journal[@"operation"]])
            && [journal[@"transaction_id"] isEqual:tx] && [journal[@"operation_id"] isEqual:operation]
            && [steps isKindOfClass:NSArray.class] && [steps containsObject:terminal]
            && !([steps containsObject:@"COMMITTED"] && [steps containsObject:@"ROLLED_BACK"])
            && PairMatches(journal[[reason isEqual:@"committed"]?@"target_pair":@"previous_pair"],metadata,receipt);
        if(removal)valid=valid && [journal[@"previously_running_labels"] isKindOfClass:NSArray.class]
            && [[NSSet setWithArray:labels] isSubsetOfSet:[NSSet setWithArray:journal[@"previously_running_labels"]]];
        if ([reason isEqual:@"committed"])
            valid=valid && [metadata[@"transaction_id"] isEqual:tx]
                && [journal[@"target_release_id"] isEqual:metadata[@"release_id"]]
                && [journal[@"target_manifest_sha256"] isEqual:metadata[@"manifest_sha256"]];
    } else valid=NO;
    if (valid) {
        // A released owner cannot turn a stale file into admission authority.
        NSError *probeError=nil;
        int probe=ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,&probeError);
        if (probe>=0) { close(probe);valid=NO; }
        else valid=[probeError.localizedDescription isEqual:@"NATIVE_BUSY"] && ZSSameProcess(owner)
            && [ZSReadObject([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],65536,NULL) isEqual:projection];
    }
    if (!valid) ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN");
    return valid;
}

// Same evidence as Doctor: ESRCH or a different process birth, never an exec
// or a failed identity lookup. Only called for a mismatching CLI record.
static BOOL RecordedProcessGone(NSDictionary *owner) {
    if (!IdentityShape(owner) || [owner[@"pid"] unsignedLongLongValue]>INT_MAX) return NO;
    for (NSString *key in @[@"pid",@"ppid",@"uid",@"started_sec",@"started_usec"])
        if (CFNumberIsFloatType((__bridge CFNumberRef)owner[key])) return NO;
    pid_t pid=[owner[@"pid"] intValue];
    if (kill(pid,0)<0) return errno==ESRCH;
    NSDictionary *current=ZSProcessIdentity(pid);
    return current && !ZSSameBirth(current,owner);
}

static BOOL ArchiveDeadRun(NSString *path, NSDictionary *record, NSError **error) {
    NSString *archive=[[path.stringByDeletingLastPathComponent stringByDeletingLastPathComponent]
                       stringByAppendingPathComponent:@"recovered-runs"];
    if (!ZSPrivateDirectory(archive,YES,error)) return NO;
    NSString *target=[archive stringByAppendingPathComponent:[record[@"run_id"] stringByAppendingString:@".record"]];
    if (record[@"lease"]) {
        NSString *certificate=[target stringByAppendingString:@".json"];
        NSString *digest=ZSFileDigest(path,error);
        if (!digest && [ZSReadObject(target,65536,NULL) isEqual:record]) return YES;
        if (!digest || !ZSWriteObject(certificate,@{@"kind":@"abandoned_run",@"sha256":digest,
            @"run_id":record[@"run_id"],@"child_exit":record[@"child_exit"],@"archived_at":UTC()},error)) return NO;
        if ([ZSReadObject(target,65536,NULL) isEqual:record] && [ZSFileDigest(target,NULL) isEqual:digest] &&
            [ZSReadObject(path,65536,NULL) isEqual:record] && !unlink(path.fileSystemRepresentation)) return YES;
    }
    if (!renamex_np(path.fileSystemRepresentation,target.fileSystemRepresentation,RENAME_EXCL)) return YES;
    // Another shared admission may already have archived the same record.
    struct stat st;
    return lstat(path.fileSystemRepresentation,&st)<0 && errno==ENOENT && [ZSReadObject(target,65536,NULL) isEqual:record];
}

static NSString *RunLeasePath(NSString *root, NSString *run) {
    return [[root stringByAppendingPathComponent:@"state/native-app/run-leases"]
        stringByAppendingPathComponent:[run stringByAppendingString:@".lock"]];
}

// st_dev can change across restarts, so it only identifies a lease of the current boot.
static BOOL RunLeaseIdentity(int fd, NSDictionary *lease, BOOL earlierBoot) {
    struct stat st; struct statfs volume;
    return !fstat(fd,&st) && S_ISREG(st.st_mode) && st.st_uid==getuid() && (st.st_mode&07777)==0600 &&
        !fstatfs(fd,&volume) && (volume.f_flags&MNT_LOCAL) &&
        (!lease || ((earlierBoot || [lease[@"device"] isEqual:@(st.st_dev)]) && [lease[@"inode"] isEqual:@(st.st_ino)]));
}

// Return -1 for missing/unproved evidence, 0 for a live execution, 1 for an
// exclusive descriptor the caller must hold until it finishes recovery.
static int ProbeRunLease(NSString *root, NSDictionary *record, int *descriptor) {
    NSDictionary *lease=record[@"lease"];
    if (!Keys(lease,@[@"run_id",@"device",@"inode"]) || !Text(lease[@"run_id"]) ||
        ![[[[NSUUID alloc] initWithUUIDString:lease[@"run_id"]] UUIDString].lowercaseString isEqual:lease[@"run_id"]] ||
        (![record[@"role"] isEqual:@"channel_control"] && ![lease[@"run_id"] isEqual:record[@"run_id"]])) return -1;
    NSString *path=RunLeasePath(root,lease[@"run_id"]);
    if (!ZSPrivateDirectory(path.stringByDeletingLastPathComponent,NO,NULL)) return -1;
    int fd=open(path.fileSystemRepresentation,O_RDWR|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);
    if (fd<0) return -1;
    // A later boot session ended every process of the record. The lock must still be free.
    NSString *boot=ZSBootID();
    if (!RunLeaseIdentity(fd,lease,boot.length && ![record[@"boot_id"] isEqual:boot])) { close(fd);return -1; }
    if (flock(fd,LOCK_EX|LOCK_NB)) {
        int saved=errno;
        close(fd);
        return saved==EWOULDBLOCK ? 0 : -1;
    }
    struct stat observed, opened;
    if (lstat(path.fileSystemRepresentation,&observed) || fstat(fd,&opened) ||
        observed.st_dev!=opened.st_dev || observed.st_ino!=opened.st_ino) { close(fd);return -1; }
    *descriptor=fd;
    return 1;
}

static BOOL RunWriteTemporary(NSString *name) {
    if (![name hasPrefix:@"."]) return NO;
    NSArray *parts=[name componentsSeparatedByString:@"."];
    if (parts.count!=5 || ![parts[2] isEqual:@"json"] || ![parts[4] isEqual:@"tmp"]) return NO;
    NSUUID *run=[[NSUUID alloc] initWithUUIDString:parts[1]], *write=[[NSUUID alloc] initWithUUIDString:parts[3]];
    return [run.UUIDString.lowercaseString isEqual:parts[1]] && [write.UUIDString isEqual:parts[3]];
}

static void RetireReleasedLeases(NSString *root, NSSet *referenced) {
    NSString *directory=[root stringByAppendingPathComponent:@"state/native-app/run-leases"];
    if (!ZSPrivateDirectory(directory,NO,NULL)) return;
    NSUInteger retired=0;
    for (NSString *name in [[NSFileManager defaultManager] contentsOfDirectoryAtPath:directory error:NULL]) {
        if (retired>=64) break;
        if (![name.pathExtension isEqual:@"lock"]) continue;
        NSString *run=name.stringByDeletingPathExtension;
        if ([referenced containsObject:run] || ![[[[NSUUID alloc] initWithUUIDString:run] UUIDString].lowercaseString isEqual:run]) continue;
        NSString *path=[directory stringByAppendingPathComponent:name];
        int fd=open(path.fileSystemRepresentation,O_RDWR|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);
        if (fd<0) continue;
        struct stat opened, observed;
        if (RunLeaseIdentity(fd,nil,NO) && !fstat(fd,&opened) && (time(NULL)-opened.st_mtime)>86400 &&
            !flock(fd,LOCK_EX|LOCK_NB) && !lstat(path.fileSystemRepresentation,&observed) &&
            opened.st_dev==observed.st_dev && opened.st_ino==observed.st_ino && !unlink(path.fileSystemRepresentation)) retired++;
        close(fd);
    }
}

static BOOL RunsPermitAdmission(NSString *root, NSString *bundle, NSString *role, NSString *lockMode, NSDictionary *receipt, NSError **error) {
    NSString *directory=[root stringByAppendingPathComponent:@"state/native-app/runs"];
    if (!ZSPrivateDirectory(directory,YES,error)) return NO;
    NSArray *names=[[NSFileManager defaultManager] contentsOfDirectoryAtPath:directory error:error];
    if (!names) { ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN"); return NO; }
    NSMutableArray *active=[NSMutableArray array], *clean=[NSMutableArray array];
    NSMutableSet *referenced=[NSMutableSet set];
    NSUInteger count=0;
    for (NSString *name in names) {
        if (RunWriteTemporary(name)) continue;
        if (++count>8192) { ZSSetError(error,@"RUN_RECORD_UNREADABLE"); return NO; }
        NSString *path=[directory stringByAppendingPathComponent:name];
        NSDictionary *record=ZSReadObject(path,65536,NULL);
        struct stat st;
        // A concurrent command may have completed or archived this entry since enumeration.
        if (!record && lstat(path.fileSystemRepresentation,&st)<0 && errno==ENOENT) continue;
        NSArray *keys=@[@"schema_version",@"run_id",@"boot_id",@"role",@"host_identity",@"child_identity",
                        @"host_source_sha256",@"phase",@"cleanup_confirmed",@"child_exit",@"updated_at"];
        BOOL leased=[record[@"schema_version"] isEqual:@2] && Keys(record,[keys arrayByAddingObject:@"lease"]);
        if ((!leased && !(Keys(record,keys) && One(record[@"schema_version"]))) || !Text(record[@"run_id"]) ||
            ![[record[@"run_id"] stringByAppendingString:@".json"] isEqual:name] ||
            ![[NSUUID alloc] initWithUUIDString:record[@"run_id"]] || !Text(record[@"boot_id"]) ||
            ![@[@"cli",@"imessage",@"whatsapp_bridge",@"mail",@"channel_control"] containsObject:record[@"role"]]) {
            ZSSetError(error,@"RUN_RECORD_UNREADABLE"); return NO;
        }
        BOOL completed=[record[@"phase"] isEqual:@"clean"] && [record[@"cleanup_confirmed"] isEqual:@YES];
        if (leased && !Object(record[@"lease"])) { ZSSetError(error,@"RUN_RECORD_UNREADABLE");return NO; }
        if (leased && Text(record[@"lease"][@"run_id"])) [referenced addObject:record[@"lease"][@"run_id"]];
        if (completed && (!leased || [record[@"role"] isEqual:@"channel_control"])) {
            [clean addObject:record];continue;
        }
        if (leased) {
            if (![record[@"host_source_sha256"] isEqual:receipt[@"host_source_sha256"]]) {
                ZSSetError(error,@"HOST_PRODUCT_MISMATCH");return NO;
            }
            int leaseFD=-1;
            int alive=ProbeRunLease(root,record,&leaseFD);
            if (alive==1) {
                BOOL moved=completed || ArchiveDeadRun(path,record,error);
                close(leaseFD);
                if (!moved) { ZSSetError(error,@"STATE_UNWRITABLE");return NO; }
                if (completed) [clean addObject:record];
                continue;
            }
            if (alive==0) {
                if (![role isEqual:@"cli"] && [record[@"role"] isEqual:role]) {
                    ZSSetError(error,@"NATIVE_BUSY");return NO;
                }
                continue;
            }
            if (lstat(path.fileSystemRepresentation,&st)<0 && errno==ENOENT) continue;
            ZSSetError(error,@"RUN_RECORD_UNREADABLE");return NO;
        }
        NSDictionary *host=record[@"host_identity"], *child=record[@"child_identity"];
        if (![record[@"boot_id"] isEqual:ZSBootID()] ||
            ![record[@"host_source_sha256"] isEqual:receipt[@"host_source_sha256"]] ||
            !Object(host) || ![host[@"uid"] isEqual:@(getuid())] ||
            ![host[@"executable"] isEqual:LifecycleExecutable(root,bundle)]) {
            ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN"); return NO;
        }
        BOOL unfinishedCLI=[record[@"role"] isEqual:@"cli"] && record[@"child_exit"]==NSNull.null &&
            record[@"cleanup_confirmed"]==(__bridge id)kCFBooleanFalse;
        if (unfinishedCLI && [role isEqual:@"cli"] && [lockMode isEqual:@"SH"] && [record[@"phase"] isEqual:@"starting"] &&
            record[@"child_identity"]==NSNull.null && IdentityShape(host) && ZSSameProcess(host)) continue;
        if (![record[@"phase"] isEqual:@"running"] || !Object(child) || ![child[@"uid"] isEqual:@(getuid())] ||
            ![child[@"executable"] isEqual:PhysicalPath([root stringByAppendingPathComponent:@"toolchain/python/bin/python3.13"])]) {
            ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN"); return NO;
        }
        if (!ZSSameProcess(host) || !ZSSameProcess(child)) {
            if (lockMode && unfinishedCLI && [child[@"ppid"] isEqual:host[@"pid"]] &&
                ![host[@"pid"] isEqual:child[@"pid"]] && RecordedProcessGone(host) && RecordedProcessGone(child) &&
                ArchiveDeadRun(path,record,error)) continue;
            ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN"); return NO;
        }
        if (![role isEqual:@"cli"] && [record[@"role"] isEqual:role]) {
            ZSSetError(error,@"NATIVE_BUSY"); return NO;
        }
        [active addObject:record];
    }
    for (NSDictionary *record in active) {
        if ([record[@"child_identity"][@"ppid"] isEqual:record[@"host_identity"][@"pid"]]) continue;
        BOOL parentFound=NO;
        for (NSDictionary *parent in active) {
            if ([record[@"role"] isEqual:@"channel_control"] &&
                [record[@"host_identity"] isEqual:parent[@"host_identity"]] &&
                [record[@"child_identity"][@"ppid"] isEqual:parent[@"child_identity"][@"pid"]] &&
                [parent[@"child_identity"][@"ppid"] isEqual:parent[@"host_identity"][@"pid"]]) parentFound=YES;
        }
        if (!parentFound) { ZSSetError(error,@"NATIVE_OWNER_UNCERTAIN"); return NO; }
    }
    [clean sortUsingDescriptors:@[[NSSortDescriptor sortDescriptorWithKey:@"updated_at" ascending:NO]]];
    NSString *cutoff=[[[NSISO8601DateFormatter alloc] init] stringFromDate:[NSDate dateWithTimeIntervalSinceNow:-604800]];
    for (NSUInteger index=0; index<clean.count; index++) {
        NSDictionary *record=clean[index];
        if (index<64 && (!Text(record[@"updated_at"]) || [record[@"updated_at"] compare:cutoff]!=NSOrderedAscending)) continue;
        NSString *path=[directory stringByAppendingPathComponent:[record[@"run_id"] stringByAppendingString:@".json"]];
        if ([ZSReadObject(path,65536,NULL) isEqual:record]) unlink(path.fileSystemRepresentation);
    }
    RetireReleasedLeases(root,referenced);
    return YES;
}

static NSDictionary *ChildEnvironment(NSString *root) {
    NSMutableDictionary *env=[NSMutableDictionary dictionaryWithDictionary:@{
        @"HOME":NSHomeDirectory(), @"PATH":[NSString stringWithFormat:@"%@/toolchain/ffmpeg/bin:%@/toolchain/python/bin:%@/toolchain/node/bin:/usr/bin:/bin:/usr/sbin:/sbin",root,root,root],
        @"ZEROSPACE_ROOT":root,@"PYTHONDONTWRITEBYTECODE":@"1",@"LANG":@"en_US.UTF-8",@"LC_ALL":@"en_US.UTF-8",
        @"ZEROSPACE_MESSAGING_CONFIG_PATH":[root stringByAppendingPathComponent:@"config/messaging.toml"],
        @"ZEROSPACE_ASR_LOCAL_MODEL_PATH":[root stringByAppendingPathComponent:@"models/mlx-community--whisper-large-v3-turbo"],
        @"HF_HUB_OFFLINE":@"1",@"TRANSFORMERS_OFFLINE":@"1",@"HF_HUB_DISABLE_TELEMETRY":@"1"}];
    NSDictionary *incoming=NSProcessInfo.processInfo.environment;
    for (NSString *key in @[@"CODEX_HOME",@"CODEX_THREAD_ID",@"TYPESAFE_API_KEY",@"ZEROSPACE_ASR_LANGUAGE",@"ZEROSPACE_STT_LANGUAGE",@"ZEROSPACE_ASR_DEBUG"])
        if (incoming[key]) env[key]=incoming[key];
    return env;
}

static volatile sig_atomic_t RequestedSignal=0;
static void RequestStop(int number) { RequestedSignal=number; }
static void CloseFD(int *fd) { if (*fd>=0) { close(*fd); *fd=-1; } }

static void AnnounceServiceIncident(NSDictionary *incident) {
    BOOL recovered=[incident[@"state"] isEqual:@"recovered"];
    os_log_error(OS_LOG_DEFAULT,"ZeroSpace recovery: %{public}@ %{public}@",incident[@"state"],incident[@"reason"]);
    @try {
        NSUserNotification *note=[NSUserNotification new];
        note.title=@"ZeroSpace";
        note.informativeText=recovered?@"The ZeroSpace supervisor has recovered. Check services in Doctor.":
            @"ZeroSpace needs attention. Open Doctor for details.";
        [NSUserNotificationCenter.defaultUserNotificationCenter deliverNotification:note];
    } @catch (NSException *exception) {
        os_log_error(OS_LOG_DEFAULT,"ZeroSpace recovery: local notification unavailable");
    }
}

static NSDictionary *PendingServiceIncident=nil;
static NSTimeInterval LastIncidentWrite=0;

static int OpenIncidentLock(NSString *directory) {
    return ZSPrivateDirectory(directory,NO,NULL)?
        ZSOpenLock([directory stringByAppendingPathComponent:@".incident.lock"],YES,NULL):-1;
}

static void FlushServiceIncident(NSString *root) {
    NSTimeInterval now=NSProcessInfo.processInfo.systemUptime;
    if (!PendingServiceIncident || now-LastIncidentWrite<30) return;
    LastIncidentWrite=now;
    NSString *directory=[root stringByAppendingPathComponent:@"state/native-app"];
    int lock=OpenIncidentLock(directory);
    if (lock<0) return;
    if (ZSWriteObject([directory stringByAppendingPathComponent:@"service-incident.json"],PendingServiceIncident,NULL))
        PendingServiceIncident=nil;
    CloseFD(&lock);
}

static NSUInteger ServiceIncident(NSString *root, NSString *reason, BOOL recovered) {
    // Keep the first cause when the product's volume cannot store a record.
    // The launcher bounds fallback attempts across launches via ThrottleInterval.
    static NSString *announced=nil;
    NSArray *known=@[@"STATE_UNWRITABLE",@"STATE_SPACE_EXHAUSTED",@"STATE_PERMISSION_DENIED",@"STATE_READ_ONLY",
        @"RUN_RECORD_UNREADABLE",@"NATIVE_OWNER_UNCERTAIN",
        @"HOST_PRODUCT_MISMATCH",@"UPDATE_IN_PROGRESS",@"supervisor_failed",@"service_retrying"];
    if (!recovered && ![known containsObject:reason?:@""]) reason=@"supervisor_failed";
    NSString *directory=[root stringByAppendingPathComponent:@"state/native-app"];
    NSString *path=[directory stringByAppendingPathComponent:@"service-incident.json"];
    int lock=OpenIncidentLock(directory);
    NSDictionary *old=PendingServiceIncident ?: (lock>=0?ZSReadObject(path,8192,NULL):nil);
    BOOL open=[old[@"state"] isEqual:@"blocked"];
    if (recovered && !old) { CloseFD(&lock);return 0; }
    if (recovered && !open && !PendingServiceIncident) { CloseFD(&lock);return 0; }
    BOOL change=recovered || !open || ![old[@"reason"] isEqual:reason];
    NSUInteger prior=[old[@"count"] isKindOfClass:NSNumber.class]?MIN(1000000,[old[@"count"] unsignedIntegerValue]):0;
    NSUInteger count=recovered?prior:(change?1:MIN(1000000,prior+1));
    NSDictionary *next=@{@"version":@1,@"state":recovered?@"recovered":@"blocked",
        @"reason":recovered?(old[@"reason"]?:@"supervisor_failed"):reason,
        @"first":change && !recovered?UTC():(old[@"first"]?:UTC()),@"last":UTC(),
        @"count":@(count)};
    BOOL durable=lock>=0 && ZSWriteObject(path,next,NULL);
    CloseFD(&lock);
    PendingServiceIncident=durable?nil:next;
    LastIncidentWrite=NSProcessInfo.processInfo.systemUptime;
    NSString *event=[NSString stringWithFormat:@"%@/%@",next[@"state"],next[@"reason"]];
    if ((change || !durable) && ![event isEqual:announced]) {
        announced=event;
        AnnounceServiceIncident(next);
    }
    return count;
}
static int ControlFD(int fd) {
    if (fd<0 || fd>=3) return fd;
    int replacement=fcntl(fd,F_DUPFD_CLOEXEC,3);close(fd);return replacement;
}
static BOOL Pipe(int ends[2]) {
    if (pipe(ends)) return NO;
    for (int i=0;i<2;i++) {
        ends[i]=ControlFD(ends[i]);
        if (ends[i]<0 || fcntl(ends[i],F_SETFD,FD_CLOEXEC)) { CloseFD(&ends[0]);CloseFD(&ends[1]);return NO; }
    }
    return YES;
}
static char **Vector(NSArray<NSString *> *strings) {
    char **result=calloc(strings.count+1,sizeof(char *));
    if (!result) return NULL;
    for (NSUInteger i=0;i<strings.count;i++) {
        result[i]=strdup(strings[i].UTF8String);
        if (!result[i]) { for (NSUInteger j=0;j<i;j++) free(result[j]);free(result);return NULL; }
    }
    return result;
}
static void FreeVector(char **values) { if (values) { for (NSUInteger i=0;values[i];i++) free(values[i]);free(values); } }
static int Spawn(NSArray *command, NSDictionary *environment, int life, int status, int lock, int lease,
                 NSString *cwd, int output, int errors, pid_t *child) {
    NSMutableArray *entries=[NSMutableArray array];
    for (NSString *key in [[environment allKeys] sortedArrayUsingSelector:@selector(compare:)])
        [entries addObject:[NSString stringWithFormat:@"%@=%@",key,environment[key]]];
    char **argv=Vector(command), **env=Vector(entries);
    if (!argv || !env) { FreeVector(argv);FreeVector(env);return ENOMEM; }
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attributes;
    int code=posix_spawn_file_actions_init(&actions);
    if (code) { FreeVector(argv);FreeVector(env);return code; }
    code=posix_spawnattr_init(&attributes);
    if (code) { posix_spawn_file_actions_destroy(&actions);FreeVector(argv);FreeVector(env);return code; }
    for (int fd=0;fd<3 && !code;fd++) if (fcntl(fd,F_GETFD)>=0) code=posix_spawn_file_actions_addinherit_np(&actions,fd);
    if(!code && output>=0)code=posix_spawn_file_actions_adddup2(&actions,output,STDOUT_FILENO);
    if(!code && errors>=0)code=posix_spawn_file_actions_adddup2(&actions,errors,STDERR_FILENO);
    if (!code) code=posix_spawn_file_actions_addinherit_np(&actions,life);
    if (!code) code=posix_spawn_file_actions_addinherit_np(&actions,status);
    if (!code && lock>=0) code=posix_spawn_file_actions_addinherit_np(&actions,lock);
    if (!code && lease>=0) code=posix_spawn_file_actions_addinherit_np(&actions,lease);
    if (!code && cwd) code=posix_spawn_file_actions_addchdir_np(&actions,cwd.fileSystemRepresentation);
    sigset_t defaults,mask;sigemptyset(&defaults);sigemptyset(&mask);
    sigaddset(&defaults,SIGINT);sigaddset(&defaults,SIGTERM);sigaddset(&defaults,SIGPIPE);
    if (!code) code=posix_spawnattr_setsigdefault(&attributes,&defaults);
    if (!code) code=posix_spawnattr_setsigmask(&attributes,&mask);
    if (!code) code=posix_spawnattr_setflags(&attributes,POSIX_SPAWN_CLOEXEC_DEFAULT|POSIX_SPAWN_SETSIGDEF|POSIX_SPAWN_SETSIGMASK);
    if (!code) code=posix_spawn(child,argv[0],&actions,&attributes,argv,env);
    posix_spawn_file_actions_destroy(&actions);posix_spawnattr_destroy(&attributes);
    FreeVector(argv);FreeVector(env);return code;
}

static BOOL RemoveRecord(NSString *path, NSDictionary *record) {
    if (![ZSReadObject(path,65536,NULL) isEqual:record] || unlink(path.fileSystemRepresentation)) return NO;
    int fd=open(path.stringByDeletingLastPathComponent.fileSystemRepresentation,O_RDONLY|O_CLOEXEC);
    BOOL ok=fd>=0 && !fsync(fd);if(fd>=0)close(fd);return ok;
}

static int RunChildTo(NSArray *arguments, NSString *root, NSString *bundle, NSString *role,
                    NSString *mode, NSDictionary *receipt, int *operationLock, int output, int errors) {
    BOOL service=![role isEqual:@"cli"], wait=[mode isEqual:@"WAIT"];
    NSString *python=[root stringByAppendingPathComponent:service?@"app/venv/bin/python":@"toolchain/python/bin/python3.13"];
    NSString *expectedPython=PhysicalPath([root stringByAppendingPathComponent:@"toolchain/python/bin/python3.13"]);
    if (![PhysicalPath(python) isEqual:expectedPython] || access(python.fileSystemRepresentation,X_OK))
        return Failure(@"HOST_PRODUCT_MISMATCH",8);
    NSMutableArray *command=[NSMutableArray arrayWithArray:@[python,@"-B",@"-X",@"pycache_prefix=/dev/null",@"-I",@"-s",@"-E",@"-u"]];
    if (service) {
        NSString *module=@{@"imessage":@"zerospace_messaging.imessage_service",@"whatsapp_bridge":@"zerospace_messaging.whatsapp_service",@"mail":@"zerospace_messaging.service_supervisor"}[role];
        [command addObjectsFromArray:@[@"-m",module,@"--config",[root stringByAppendingPathComponent:@"config/messaging.toml"]]];
        if (![role isEqual:@"mail"]) [command addObject:@"--simple-channels"];
    }
    else { [command addObjectsFromArray:@[[root stringByAppendingPathComponent:@"app/zerospace_installer.pyz"],@"cli",@"--root-internal",root]];
           [command addObjectsFromArray:arguments]; }
    NSDictionary *host=ZSProcessIdentity(getpid());NSString *boot=ZSBootID();
    if (!host || !boot.length || ![host[@"executable"] isEqual:LifecycleExecutable(root,bundle)])
        return Failure(@"NATIVE_IDENTITY_UNVERIFIED",5);
    NSString *run=[NSUUID.UUID.UUIDString lowercaseString];
    NSString *path=[[root stringByAppendingPathComponent:@"state/native-app/runs"] stringByAppendingPathComponent:[run stringByAppendingString:@".json"]];
    NSMutableDictionary *record=[@{@"schema_version":@1,@"run_id":run,@"boot_id":boot,@"role":role,
         @"host_identity":host,@"child_identity":NSNull.null,@"host_source_sha256":receipt[@"host_source_sha256"],
         @"phase":@"starting",@"cleanup_confirmed":@NO,@"child_exit":NSNull.null,@"updated_at":UTC()} mutableCopy];
    int leaseFD=-1;
#ifdef ZS_PRODUCT_LIFECYCLE
    NSString *leasePath=RunLeasePath(root,run);
    if (!ZSPrivateDirectory(leasePath.stringByDeletingLastPathComponent,YES,NULL)) return Failure(@"STATE_UNWRITABLE",75);
    leaseFD=ControlFD(open(leasePath.fileSystemRepresentation,O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600));
    struct stat leaseInfo;
    if (leaseFD<0 || !RunLeaseIdentity(leaseFD,nil,NO) || fstat(leaseFD,&leaseInfo) || flock(leaseFD,LOCK_EX|LOCK_NB)) {
        CloseFD(&leaseFD);return Failure(@"STATE_UNWRITABLE",75);
    }
    record[@"schema_version"]=@2;
    record[@"lease"]=@{@"run_id":run,@"device":@(leaseInfo.st_dev),@"inode":@(leaseInfo.st_ino)};
#endif
    if (!ZSWriteObject(path,record,NULL)) { CloseFD(&leaseFD);return Failure(@"NATIVE_RECORD_WRITE_FAILED",8); }
    int life[2]={-1,-1},status[2]={-1,-1};
    if (!Pipe(life) || !Pipe(status)) {
        CloseFD(&life[0]);CloseFD(&life[1]);CloseFD(&status[0]);CloseFD(&status[1]);
        record[@"phase"]=@"unclean";record[@"updated_at"]=UTC();ZSWriteObject(path,record,NULL);
        CloseFD(&leaseFD);
        return Failure(@"NATIVE_CLEANUP_UNCONFIRMED",8);
    }
    int borrowed=(!service && !wait)?*operationLock:-1;
    NSMutableDictionary *context=[@{@"v":@1,@"root":root,@"run_id":run,@"parent_pid":@(getpid()),@"parent_run_id":NSNull.null,
                            @"lifetime_fd":@(life[0]),@"status_fd":@(status[1]),@"lock_fd":borrowed>=0?@(borrowed):NSNull.null,
                            @"lock_mode":borrowed>=0?mode:NSNull.null} mutableCopy];
    if (leaseFD>=0) context[@"lease_fd"]=@(leaseFD);
    NSMutableDictionary *env=[ChildEnvironment(root) mutableCopy];
    env[@"ZEROSPACE_NATIVE_CONTEXT"]=[[NSString alloc] initWithData:[NSJSONSerialization dataWithJSONObject:context options:0 error:NULL] encoding:NSUTF8StringEncoding];
    struct sigaction action={0},oldInt,oldTerm,oldPipe,ignore={0};
    action.sa_handler=RequestStop;sigemptyset(&action.sa_mask);ignore.sa_handler=SIG_IGN;sigemptyset(&ignore.sa_mask);
    RequestedSignal=0;sigaction(SIGINT,&action,&oldInt);sigaction(SIGTERM,&action,&oldTerm);sigaction(SIGPIPE,&ignore,&oldPipe);
    pid_t child=0;int spawnCode=Spawn(command,env,life[0],status[1],borrowed,leaseFD,service?root:nil,output,errors,&child);
    CloseFD(&life[0]);CloseFD(&status[1]);
    BOOL valid=spawnCode==0,reaped=NO,gone=NO,eof=NO,ready=NO,terminal=NO,terminalClean=NO,stopSent=NO;
    int exitStatus=0;double began=Monotonic(),exitAt=0,stopAt=0;
    if (valid) {
        NSDictionary *identity=ZSProcessIdentity(child);
        valid=identity && [identity[@"ppid"] intValue]==getpid() && [identity[@"uid"] unsignedIntValue]==getuid()
            && [identity[@"executable"] isEqual:expectedPython];
        if (valid) {
            record[@"child_identity"]=identity;record[@"phase"]=service?@"starting":@"running";record[@"updated_at"]=UTC();
            valid=ZSWriteObject(path,record,NULL);
        }
        // A WAIT record protects code, while cancel remains free to acquire L EX.
        if (valid && wait) CloseFD(operationLock);
        NSData *start=[[NSString stringWithFormat:@"START %@\n",run] dataUsingEncoding:NSUTF8StringEncoding];
        if (valid && !RequestedSignal) valid=ZSWriteAll(life[1],start.bytes,start.length);
        else valid=NO;
    }
    if (fcntl(status[0],F_SETFL,O_NONBLOCK)) valid=NO;
    NSMutableData *buffer=[NSMutableData data];
    while (spawnCode==0 && ((!reaped && !gone) || !eof)) @autoreleasepool {
        double now=Monotonic();
#ifdef ZS_PRODUCT_LIFECYCLE
        if (service && getppid()!=[host[@"ppid"] intValue] && !RequestedSignal) RequestedSignal=SIGTERM;
#endif
        if (!ready && now-began>5) valid=NO;
        if ((RequestedSignal || !valid) && !stopSent) {
            CloseFD(&life[1]);stopSent=YES;stopAt=now;
            record[@"phase"]=valid?@"stopping":@"unclean";record[@"updated_at"]=UTC();
            if (!ZSWriteObject(path,record,NULL)) valid=NO;
        }
        // Never kill a worker or release H/L while the known child is still live.
        if (stopSent && now-stopAt>120) valid=NO;
        if (!reaped && !gone) {
            pid_t observed=ZSWaitpid(child,&exitStatus,WNOHANG);
            if (observed==child) { reaped=YES;exitAt=now; }
            else if (observed<0 && errno!=EINTR) {
                valid=NO;
                // Observation failure is not reaping. Only separate kernel evidence
                // of absence/reuse can prove that this recorded child is gone.
                if (kill(child,0)<0 && errno==ESRCH) gone=YES;
                else {
                    NSDictionary *current=ZSProcessIdentity(child);
                    if (current && Object(record[@"child_identity"]) && !ZSSameBirth(current,record[@"child_identity"])) gone=YES;
                }
                if (gone) exitAt=now;
            }
        }
        if ((reaped || gone) && !eof && now-exitAt>10) { valid=NO;eof=YES; }
        struct pollfd fd={eof?-1:status[0],POLLIN|POLLHUP,0};
        int count=poll(&fd,1,50);
        if (PendingServiceIncident) FlushServiceIncident(root);
        if (count<0 && errno!=EINTR) { valid=NO;eof=YES; }
        if (count>0 && (fd.revents&(POLLIN|POLLHUP|POLLERR))) {
            unsigned char bytes[4096];ssize_t n=read(status[0],bytes,sizeof bytes);
            if (!n) eof=YES;
            else if (n<0 && errno!=EAGAIN && errno!=EINTR) { valid=NO;eof=YES; }
            else if (n>0) {
                [buffer appendBytes:bytes length:(NSUInteger)n];
                if (buffer.length>4096) { valid=NO;[buffer setLength:0]; }
                while (buffer.length) {
                    const unsigned char *raw=buffer.bytes;const unsigned char *end=memchr(raw,'\n',buffer.length);
                    if (!end) break;
                    NSUInteger length=(NSUInteger)(end-raw);
                    NSString *frame=[[NSString alloc] initWithBytes:raw length:length encoding:NSUTF8StringEncoding];
                    [buffer replaceBytesInRange:NSMakeRange(0,length+1) withBytes:NULL length:0];
                    NSString *event=nil;
                    for (NSString *candidate in @[@"READY",@"CLEAN",@"UNCLEAN",@"DISK_BLOCKED",@"SERVICE_BLOCKED",@"SERVICE_RECOVERED",
                                                    @"STATE_SPACE_EXHAUSTED",@"STATE_PERMISSION_DENIED",@"STATE_READ_ONLY"])
                        if ([frame isEqual:[NSString stringWithFormat:@"{\"v\":1,\"run_id\":\"%@\",\"event\":\"%@\"}",run,candidate]]) event=candidate;
                    if (!ready && [event isEqual:@"READY"]) {
                        ready=YES;
                        if (service) {
                            record[@"phase"]=@"running";record[@"updated_at"]=UTC();
                            if (!ZSWriteObject(path,record,NULL)) valid=NO;
                            CloseFD(operationLock);
                        }
                    } else if (ready && !terminal && leaseFD>=0 && [role isEqual:@"mail"] &&
                               [@[@"DISK_BLOCKED",@"SERVICE_BLOCKED",@"SERVICE_RECOVERED",
                                  @"STATE_SPACE_EXHAUSTED",@"STATE_PERMISSION_DENIED",@"STATE_READ_ONLY"] containsObject:event?:@""]) {
                        NSString *reason=[event isEqual:@"DISK_BLOCKED"]?@"STATE_UNWRITABLE":
                            [event isEqual:@"SERVICE_BLOCKED"]?@"service_retrying":event;
                        ServiceIncident(root,reason,[event isEqual:@"SERVICE_RECOVERED"]);
                    } else if (ready && !terminal && [@[@"CLEAN",@"UNCLEAN"] containsObject:event?:@""]) {
                        terminal=YES;terminalClean=[event isEqual:@"CLEAN"];if (!terminalClean) valid=NO;
                    } else valid=NO;
                }
            }
        }
    }
    BOOL clean=valid && reaped && eof && ready && terminal && terminalClean && !buffer.length;
    CloseFD(&life[1]);CloseFD(&status[0]);
    int publicExit=reaped?(WIFEXITED(exitStatus)?WEXITSTATUS(exitStatus):128+WTERMSIG(exitStatus)):8;
    record[@"phase"]=clean?@"clean":@"unclean";record[@"cleanup_confirmed"]=@(clean);
    record[@"child_exit"]=reaped?@(publicExit):NSNull.null;record[@"updated_at"]=UTC();
    if (!ZSWriteObject(path,record,NULL)) clean=NO;
    if (clean && leaseFD<0) {
        if (!service && !RemoveRecord(path,record)) clean=NO;
        NSString *directory=path.stringByDeletingLastPathComponent;
        for (NSString *name in [[NSFileManager defaultManager] contentsOfDirectoryAtPath:directory error:NULL]) {
            NSString *other=[directory stringByAppendingPathComponent:name];
            if ([other isEqual:path]) continue;
            NSDictionary *old=ZSReadObject(other,65536,NULL);
            if (One(old[@"schema_version"]) && [old[@"phase"] isEqual:@"clean"] && [old[@"cleanup_confirmed"] isEqual:@YES] &&
                ((service && [old[@"role"] isEqual:role]) || (!service && [old[@"host_identity"] isEqual:host])))
                if (!RemoveRecord(other,old)) clean=NO;
        }
    }
    if (!clean) {
        record[@"phase"]=@"unclean";record[@"cleanup_confirmed"]=@NO;record[@"updated_at"]=UTC();ZSWriteObject(path,record,NULL);
    }
    sigaction(SIGINT,&oldInt,NULL);sigaction(SIGTERM,&oldTerm,NULL);sigaction(SIGPIPE,&oldPipe,NULL);
    CloseFD(&leaseFD);
    if (clean && !service && record[@"lease"]) {
        int probe=-1;
        if (ProbeRunLease(root,record,&probe)==1) {
            NSString *directory=path.stringByDeletingLastPathComponent;
            BOOL removable=YES;
            for (NSString *name in [[NSFileManager defaultManager] contentsOfDirectoryAtPath:directory error:NULL]) {
                NSString *other=[directory stringByAppendingPathComponent:name];
                NSDictionary *row=ZSReadObject(other,65536,NULL);
                if (![row[@"lease"] isEqual:record[@"lease"]]) continue;
                if (![row[@"phase"] isEqual:@"clean"] || !RemoveRecord(other,row)) removable=NO;
            }
            if (removable) unlink(RunLeasePath(root,run).fileSystemRepresentation);
            close(probe);
        }
    }
    if (!clean) return Failure(@"NATIVE_CLEANUP_UNCONFIRMED",8);
    if (RequestedSignal) return service?0:128+RequestedSignal;
    return publicExit;
}

static int RunChild(NSArray *arguments, NSString *root, NSString *bundle, NSString *role,
                    NSString *mode, NSDictionary *receipt, int *operationLock) {
    NSArray *childArguments=arguments;
#ifdef ZS_PRODUCT_LIFECYCLE
    if ([role isEqual:@"imessage"]) {
        OSStatus status=MessagesAutomation(root,NO);
        if (status!=noErr) return Failure([NSString stringWithFormat:@"NATIVE_PERMISSION_REQUIRED OSStatus=%d target=com.apple.MobileSMS",(int)status],5);
    }
#else
    BOOL channel=arguments.count>=3 && [arguments[0] isEqual:@"channel"] && [arguments[2] isEqual:@"imessage"];
    if([role isEqual:@"imessage"] || channel) {
        OSStatus status=MessagesAutomation(root,NO);
        if(channel) {
            NSMutableArray *wrapped=[@[@"__messages_automation",[NSString stringWithFormat:@"%d",(int)status]] mutableCopy];
            [wrapped addObjectsFromArray:arguments];childArguments=wrapped;
        } else if(status!=noErr)return Failure([NSString stringWithFormat:@"NATIVE_PERMISSION_REQUIRED OSStatus=%d target=com.apple.MobileSMS",(int)status],5);
    }
#endif
    return RunChildTo(childArguments,root,bundle,role,mode,receipt,operationLock,-1,-1);
}

static BOOL WriteOperationOwner(int fd, NSError **error) {
    NSDictionary *identity=ZSProcessIdentity(getpid());
    NSDictionary *owner=identity?@{@"schema_version":@1,@"owner_identity":identity}:nil;
    NSData *bytes=owner?[NSJSONSerialization dataWithJSONObject:owner options:NSJSONWritingSortedKeys error:NULL]:nil;
    BOOL ok=bytes && !ftruncate(fd,0) && lseek(fd,0,SEEK_SET)>=0 && ZSWriteAll(fd,bytes.bytes,bytes.length)
        && ZSWriteAll(fd,"\n",1) && !fsync(fd);
    if(!ok)ZSSetError(error,@"NATIVE_RECORD_WRITE_FAILED");return ok;
}

#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static BOOL CopyRegular(NSString *source, NSString *destination, NSUInteger limit, NSError **error) {
    int input=open(source.fileSystemRepresentation,O_RDONLY|O_NOFOLLOW|O_CLOEXEC);
    int output=-1; struct stat before,after,current; NSUInteger total=0;
    BOOL ok=input>=0 && !fstat(input,&before) && S_ISREG(before.st_mode) && before.st_size>0 && (uint64_t)before.st_size<=limit;
    if(ok) { output=open(destination.fileSystemRepresentation,O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,0600);ok=output>=0; }
    unsigned char buffer[32768];
    while(ok) {
        ssize_t count=read(input,buffer,sizeof buffer);
        if(count<0 && errno==EINTR)continue;
        if(count<0){ok=NO;break;} if(!count)break;
        total+=(NSUInteger)count;
        if(total>limit || !ZSWriteAll(output,buffer,(size_t)count)){ok=NO;break;}
    }
    ok=ok && !fstat(input,&after) && !lstat(source.fileSystemRepresentation,&current)
        && S_ISREG(current.st_mode) && before.st_dev==after.st_dev && before.st_ino==after.st_ino
        && after.st_dev==current.st_dev && after.st_ino==current.st_ino && total==(NSUInteger)before.st_size
        && before.st_size==after.st_size && after.st_size==current.st_size
        && before.st_mtimespec.tv_sec==after.st_mtimespec.tv_sec && before.st_mtimespec.tv_nsec==after.st_mtimespec.tv_nsec
        && after.st_mtimespec.tv_sec==current.st_mtimespec.tv_sec && after.st_mtimespec.tv_nsec==current.st_mtimespec.tv_nsec
        && !fsync(output);
    if(input>=0)close(input); if(output>=0 && close(output))ok=NO;
    if(!ok){unlink(destination.fileSystemRepresentation);ZSSetError(error,@"RELEASE_COPY_INVALID");}return ok;
}

static NSDictionary *CopyAuthorizedBootstrap(NSString *root, NSString *source, NSString *pin, NSError **error) {
    if(!Canonical(source) || !Hash(pin)){ZSSetError(error,@"RELEASE_TRUST_REQUIRED");return nil;}
    NSString *directory=[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:
        [@".ZeroSpace.executor.handoff." stringByAppendingString:NSUUID.UUID.UUIDString]];
    if(mkdir(directory.fileSystemRepresentation,0700)){ZSSetError(error,@"NATIVE_DIRECTORY_FAILED");return nil;}
    NSString *snapshot=[directory stringByAppendingPathComponent:@"authorized-manifest.json"];
    NSString *bootstrap=[directory stringByAppendingPathComponent:@"zerospace-bootstrap.sh"];
    NSDictionary *answer=nil;
    if(CopyRegular([source stringByAppendingPathComponent:@"manifest.json"],snapshot,1048576,error)
       && [ZSFileDigest(snapshot,error) isEqual:pin]) {
        // No source JSON is interpreted until the private snapshot matches
        // the separate authorization pin.
        NSDictionary *manifest=ZSReadObject(snapshot,1048576,error);
        NSDictionary *descriptor=manifest[@"bootstrap"]; NSArray *assets=manifest[@"assets"];
        NSDictionary *asset=nil; NSUInteger matches=0;
        if(One(manifest[@"schema_version"]) && Object(descriptor) && Text(descriptor[@"asset"])
           && [assets isKindOfClass:NSArray.class]) {
            for(id row in assets)if(Object(row) && [row[@"id"] isEqual:descriptor[@"asset"]]){asset=row;matches++;}
        }
        NSDictionary *location=Object(asset[@"source"])?asset[@"source"]:nil; NSString *relative=location[@"path"]; id size=asset[@"size"];
        BOOL valid=matches==1 && Object(location) && [location[@"kind"] isEqual:@"release-relative"]
            && Text(relative) && [relative isEqual:relative.lastPathComponent] && ![@[@".",@".."] containsObject:relative]
            && [asset[@"compression"] isEqual:@"none"] && [asset[@"destination"] isEqual:@"staging/bootstrap"]
            && [asset[@"version"] isEqual:descriptor[@"version"]] && Hash(asset[@"sha256"])
            && [size isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)size)!=CFBooleanGetTypeID()
            && [size unsignedLongLongValue]>0 && [size unsignedLongLongValue]<=524288
            && [size isEqual:@([size unsignedLongLongValue])];
        if(valid && CopyRegular([source stringByAppendingPathComponent:relative],bootstrap,524288,error)) {
            struct stat info;
            if(!lstat(bootstrap.fileSystemRepresentation,&info) && info.st_size==[size longLongValue]
               && [ZSFileDigest(bootstrap,error) isEqual:asset[@"sha256"]])
                answer=@{@"directory":directory,@"bootstrap":bootstrap,@"snapshot":snapshot,@"source":source,@"pin":pin};
        }
    }
    if(!answer){[[NSFileManager defaultManager] removeItemAtPath:directory error:NULL];if(!error || !*error)ZSSetError(error,@"RELEASE_TRUST_REQUIRED");}
    return answer;
}

static NSArray *BootstrapArguments(NSDictionary *copy, NSString *root, BOOL human, BOOL repair, BOOL replace) {
    NSMutableArray *args=[@[@"/bin/sh",copy[@"bootstrap"],@"--source",copy[@"source"],@"--expected-manifest-sha256",copy[@"pin"],
                           @"--manifest-snapshot",copy[@"snapshot"]] mutableCopy];
    if(human)[args addObject:@"--human"];if(repair)[args addObject:@"--repair-skills"];if(replace)[args addObject:@"--replace-host-and-update"];
#ifdef ZS_ENTRY_FIXTURE
    if(getenv("ZEROSPACE_INSTALL_TEST_MODE") && !strcmp(getenv("ZEROSPACE_INSTALL_TEST_MODE"),"1")){[args addObject:@"--root"];[args addObject:root];}
#else
    (void)root;
#endif
    return args;
}


#endif
static BOOL Match(NSString *text, NSString *pattern) {
    if(!Text(text))return NO;
    return [[NSRegularExpression regularExpressionWithPattern:pattern options:0 error:NULL]
        numberOfMatchesInString:text options:0 range:NSMakeRange(0,text.length)]==1;
}
#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static NSString *RemovalPayloadDigest(NSDictionary *payload) {
    // Match the existing Python canonical_json: sorted, ASCII, no slash escape,
    // compact separators, one terminal newline. No new receipt format.
    NSData *bytes=[NSJSONSerialization dataWithJSONObject:payload options:NSJSONWritingSortedKeys|NSJSONWritingWithoutEscapingSlashes error:NULL];
    NSString *json=bytes?[[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding]:nil;
    if(!json)return nil;
    NSMutableString *ascii=[NSMutableString string];
    for(NSUInteger i=0;i<json.length;i++) {
        unichar c=[json characterAtIndex:i];
        if(c>127)[ascii appendFormat:@"\\u%04x",c];else [ascii appendFormat:@"%C",c];
    }
    [ascii appendString:@"\n"];return ZSDataDigest([ascii dataUsingEncoding:NSUTF8StringEncoding]);
}
static BOOL CheckInteger(id value, double low, double high);
static NSArray *InspectRetirement(NSString *root, NSString *bundle, NSArray *siblings, NSError **error) {
    for(NSString *path in @[bundle,[root stringByAppendingPathComponent:@"app"],[root stringByAppendingPathComponent:@"bin"],
        [root stringByAppendingPathComponent:@"toolchain"],[root stringByAppendingPathComponent:@"config/installed-release.json"],
        [root stringByAppendingPathComponent:@"config/native-app.json"]])
        if(Present(path)){ZSSetError(error,@"RESIDUE_CONFLICT");return nil;}
    NSArray *fields=@[@"schema_version",@"operation",@"transaction_id",@"operation_id",@"root",@"bundle",
        @"executor_manifest_sha256",@"predecessor",@"removed_entries",@"stopped_labels",@"cleanup_evidence",@"preserved_paths",@"terminal_state"];
    NSMutableArray *keys=[fields mutableCopy];[keys addObjectsFromArray:@[@"commit_payload_sha256",@"committed_at"]];
    NSArray *fixed=@[@"com.alohapeople.zerospace.imessage",@"com.alohapeople.zerospace.whatsapp-bridge",@"com.alohapeople.zerospace.whatsapp-baileys",@"com.alohapeople.zerospace.mail"];
    NSMutableArray *verified=[NSMutableArray array];NSUInteger count=0;
    NSString *home=root.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent;
    for(NSString *name in [siblings sortedArrayUsingSelector:@selector(compare:)]) {
        if(![name hasPrefix:@".ZeroSpace.uninstall-receipt."] || ![name hasSuffix:@".json"])continue;
        if(++count>32)goto invalid;
        NSDictionary *r=ZSReadObject([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:name],1048576,NULL);
        NSString *tx=r[@"transaction_id"];
        if(!Keys(r,keys) || !CheckInteger(r[@"schema_version"],1,1) || ![r[@"operation"] isEqual:@"native_uninstall"]
           || ![r[@"terminal_state"] isEqual:@"removed"] || ![r[@"root"] isEqual:root] || ![r[@"bundle"] isEqual:bundle]
           || !Match(tx,@"^[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}$") || !Text(r[@"operation_id"])
           || ![[[[NSUUID alloc] initWithUUIDString:r[@"operation_id"]] UUIDString].lowercaseString isEqual:r[@"operation_id"]]
           || !Hash(r[@"executor_manifest_sha256"]) || !Hash(r[@"commit_payload_sha256"])
           || !Text(r[@"committed_at"]) || ![r[@"committed_at"] hasSuffix:@"Z"]
           || ![name isEqual:[NSString stringWithFormat:@".ZeroSpace.uninstall-receipt.%@.json",tx]]
           || ![r[@"preserved_paths"] isEqual:@[[root stringByAppendingPathComponent:@"config"],[root stringByAppendingPathComponent:@"state"],[root stringByAppendingPathComponent:@"models"]]]
           || ![RemovalPayloadDigest([r dictionaryWithValuesForKeys:fields]) isEqual:r[@"commit_payload_sha256"]])goto invalid;
        NSDictionary *previous=r[@"predecessor"];
        if(!Keys(previous,@[@"kind",@"pair",@"prepared_receipt"]))goto invalid;
        NSDictionary *pair=previous[@"pair"],*prepared=previous[@"prepared_receipt"];
        NSString *kind=previous[@"kind"];
        if(![@[@"installed",@"prepared_first",@"prepared_over_legacy"] containsObject:kind])goto invalid;
        BOOL first=[kind isEqual:@"prepared_first"],legacy=[kind isEqual:@"prepared_over_legacy"];
        if(first){if(pair!=(id)NSNull.null)goto invalid;}
        else {
            if(!Keys(pair,@[@"launch_mode",@"release_id",@"manifest_sha256",@"transaction_id",@"installed_components",@"host_source_sha256",@"host_tree_sha256"])
               || ![pair[@"launch_mode"] isEqual:legacy?@"legacy":@"native_wrapper_v1"]
               || !Match(pair[@"release_id"],@"^zerospace-[0-9A-Za-z.+-]+-darwin-arm64\\.[0-9]+\\+[0-9a-f]{12}$")
               || !Hash(pair[@"manifest_sha256"]) || !Match(pair[@"transaction_id"],@"^[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}$")
               || !Keys(pair[@"installed_components"],@[@"app",@"bin",@"toolchain",@"critical_files"])
               || ![pair[@"installed_components"][@"critical_files"] isKindOfClass:NSArray.class])goto invalid;
            for(NSString *component in @[@"app",@"bin",@"toolchain"])
                if(!Keys(pair[@"installed_components"][component],@[@"path",@"sha256"])
                   || ![pair[@"installed_components"][component][@"path"] isEqual:component] || !Hash(pair[@"installed_components"][component][@"sha256"]))goto invalid;
            if(legacy){if(pair[@"host_source_sha256"]!=NSNull.null || pair[@"host_tree_sha256"]!=NSNull.null)goto invalid;}
            else if(!Hash(pair[@"host_source_sha256"]) || !Hash(pair[@"host_tree_sha256"]))goto invalid;
        }
        if([kind isEqual:@"installed"]){if(prepared!=(id)NSNull.null)goto invalid;}
        else if(!Keys(prepared,@[@"schema_version",@"bundle_id",@"launch_mode",@"host_version",@"host_source_sha256",@"host_tree_sha256",
            @"status",@"product_release_id",@"product_manifest_sha256",@"transaction_id",@"source_directory",@"expected_manifest_sha256"])
            || !CheckInteger(prepared[@"schema_version"],1,1) || ![prepared[@"status"] isEqual:@"prepared"]
            || ![prepared[@"bundle_id"] isEqual:@"com.alohapeople.zerospace"] || ![prepared[@"launch_mode"] isEqual:@"native_wrapper_v1"]
            || ![prepared[@"host_version"] isEqual:ZS_HOST_VERSION] || !Hash(prepared[@"host_source_sha256"]) || !Hash(prepared[@"host_tree_sha256"])
            || !Hash(prepared[@"expected_manifest_sha256"]) || !Canonical(prepared[@"source_directory"])
            || prepared[@"product_release_id"]!=NSNull.null || prepared[@"product_manifest_sha256"]!=NSNull.null
            || !Match(prepared[@"transaction_id"],@"^[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}$"))goto invalid;
        NSArray *labels=r[@"stopped_labels"],*rows=r[@"removed_entries"],*evidence=r[@"cleanup_evidence"];
        if(![labels isKindOfClass:NSArray.class] || labels.count>4 || [NSSet setWithArray:labels].count!=labels.count
           || (first?labels.count!=0:(![[NSSet setWithArray:labels] isEqual:[NSSet setWithArray:fixed]] && ![[NSSet setWithArray:labels] isEqual:[NSSet setWithArray:[fixed subarrayWithRange:NSMakeRange(0,3)]]]))
           || ![rows isKindOfClass:NSArray.class] || rows.count<2 || rows.count>11
           || ![evidence isKindOfClass:NSArray.class] || evidence.count>1024)goto invalid;
        NSMutableSet *roles=[NSMutableSet set];NSString *last=@"";
        for(NSDictionary *row in rows) {
            if(!Keys(row,@[@"role",@"destination",@"backup",@"kind",@"sha256"]) || !Text(row[@"role"]) || !Hash(row[@"sha256"]))goto invalid;
            NSString *role=row[@"role"],*destination=nil,*backup=nil,*digest=nil,*entryKind=@"file";
            if([roles containsObject:role] || [last compare:role]==NSOrderedDescending)goto invalid;last=role;[roles addObject:role];
            if([role isEqual:@"APP"]){destination=bundle;entryKind=@"directory";digest=first||legacy?prepared[@"host_tree_sha256"]:pair[@"host_tree_sha256"];}
            else if([@[@"app",@"bin",@"toolchain"] containsObject:role]) {
                if(first)goto invalid;destination=[root stringByAppendingPathComponent:role];entryKind=@"directory";
                digest=pair[@"installed_components"][role][@"sha256"];
                backup=[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".%@.previous.%@",role,tx]];
            } else if([role isEqual:@"installed_metadata"]) {
                if(first)goto invalid;destination=[root stringByAppendingPathComponent:@"config/installed-release.json"];
                backup=[root.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".installed-release.previous.%@",tx]];
            } else if([role isEqual:@"native_receipt"])destination=[root stringByAppendingPathComponent:@"config/native-app.json"];
            else if([role hasPrefix:@"plist:"] && [labels containsObject:[role substringFromIndex:6]])
                destination=[[home stringByAppendingPathComponent:@"Library/LaunchAgents"] stringByAppendingPathComponent:[[role substringFromIndex:6] stringByAppendingString:@".plist"]];
            else goto invalid;
            if(!backup)backup=[destination.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".%@.previous.%@",destination.lastPathComponent,tx]];
            if(![row[@"destination"] isEqual:destination] || ![row[@"backup"] isEqual:backup] || ![row[@"kind"] isEqual:entryKind]
               || !Canonical(destination.stringByDeletingLastPathComponent) || !Canonical(backup.stringByDeletingLastPathComponent)
               || (digest && ![digest isEqual:row[@"sha256"]]))goto invalid;
            if(Present(destination) || Present(backup)){ZSSetError(error,@"RESIDUE_CONFLICT");return nil;}
        }
        NSMutableSet *required=[NSMutableSet setWithArray:first?@[@"APP",@"native_receipt"]:@[@"APP",@"app",@"bin",@"toolchain",@"installed_metadata",@"native_receipt"]];
        for(NSString *role in roles)if([role hasPrefix:@"plist:"])[required addObject:role];
        if(![roles isEqual:required])goto invalid;
        if(Present([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:[NSString stringWithFormat:@".ZeroSpace.uninstall-inventory.%@.json",tx]]))goto invalid;
        NSMutableDictionary *observed=[NSMutableDictionary dictionary];
        NSString *runs=[root stringByAppendingPathComponent:@"state/native-app/runs"];
        if(Present(runs) && !ZSPrivateDirectory(runs,NO,NULL))goto invalid;
        NSArray *names=Present(runs)?[NSFileManager.defaultManager contentsOfDirectoryAtPath:runs error:NULL]:@[];
        if(!names || names.count>512)goto invalid;
        for(NSString *run in names) {
            NSDictionary *record=ZSReadObject([runs stringByAppendingPathComponent:run],65536,NULL);
            if(!Keys(record,@[@"schema_version",@"run_id",@"boot_id",@"role",@"host_identity",@"child_identity",@"host_source_sha256",@"phase",@"cleanup_confirmed",@"child_exit",@"updated_at"])
               || !CheckInteger(record[@"schema_version"],1,1) || !Text(record[@"run_id"]) || !Text(record[@"boot_id"])
               || ![[[[NSUUID alloc] initWithUUIDString:record[@"run_id"]] UUIDString].lowercaseString isEqual:record[@"run_id"]]
               || ![[[[NSUUID alloc] initWithUUIDString:record[@"boot_id"]] UUIDString].lowercaseString isEqual:record[@"boot_id"]]
               || ![[record[@"run_id"] stringByAppendingString:@".json"] isEqual:run]
               || ![@[@"cli",@"imessage",@"whatsapp_bridge",@"mail",@"channel_control"] containsObject:record[@"role"]]
               || ![@[@"starting",@"running",@"stopping",@"clean",@"unclean"] containsObject:record[@"phase"]]
               || ![record[@"cleanup_confirmed"] isKindOfClass:NSNumber.class]
               || CFGetTypeID((__bridge CFTypeRef)record[@"cleanup_confirmed"])!=CFBooleanGetTypeID()
               || [record[@"cleanup_confirmed"] boolValue]!=[record[@"phase"] isEqual:@"clean"]
               || !IdentityShape(record[@"host_identity"]) || !Hash(record[@"host_source_sha256"])
               || (record[@"child_identity"]!=NSNull.null && !IdentityShape(record[@"child_identity"]))
               || ([@[@"running",@"stopping",@"clean"] containsObject:record[@"phase"]] && record[@"child_identity"]==NSNull.null)
               || (record[@"child_exit"]!=NSNull.null && !CheckInteger(record[@"child_exit"],0,255))
               || ([record[@"phase"] isEqual:@"clean"] && record[@"child_exit"]==NSNull.null)
               || !Text(record[@"updated_at"]) || ![record[@"updated_at"] hasSuffix:@"Z"]
               || ![[NSISO8601DateFormatter new] dateFromString:record[@"updated_at"]])goto invalid;
            if(![@[@"imessage",@"whatsapp_bridge",@"mail"] containsObject:record[@"role"]])continue;
            if(![record[@"phase"] isEqual:@"clean"] || ![record[@"cleanup_confirmed"] isEqual:@YES] || !Text(record[@"run_id"])
               || ![[record[@"run_id"] stringByAppendingString:@".json"] isEqual:run])goto invalid;
            observed[record[@"run_id"]]=@{@"role":record[@"role"],@"run_id":record[@"run_id"],@"boot_id":record[@"boot_id"],@"sha256":ZSFileDigest([runs stringByAppendingPathComponent:run],NULL)};
        }
        NSMutableSet *ids=[NSMutableSet set];BOOL matches=evidence.count==observed.count;
        for(NSDictionary *row in evidence) {
            if(!Keys(row,@[@"role",@"run_id",@"boot_id",@"sha256"]) || ![@[@"imessage",@"whatsapp_bridge",@"mail"] containsObject:row[@"role"]]
               || !Hash(row[@"sha256"]) || !Text(row[@"run_id"]) || !Text(row[@"boot_id"])
               || ![[[[NSUUID alloc] initWithUUIDString:row[@"run_id"]] UUIDString].lowercaseString isEqual:row[@"run_id"]]
               || ![[[[NSUUID alloc] initWithUUIDString:row[@"boot_id"]] UUIDString].lowercaseString isEqual:row[@"boot_id"]]
               || [ids containsObject:row[@"run_id"]])goto invalid;
            [ids addObject:row[@"run_id"]];if(![observed[row[@"run_id"]] isEqual:row])matches=NO;
        }
        if(matches)[verified addObject:name];
    }
    if(verified.count)return verified;
invalid:
    ZSSetError(error,@"UNINSTALL_INCOMPLETE");return nil;
}
#endif
static BOOL CheckNumber(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value)!=CFBooleanGetTypeID()
        && isfinite([value doubleValue]);
}
static BOOL CheckInteger(id value, double low, double high) {
    return CheckNumber(value) && !CFNumberIsFloatType((__bridge CFNumberRef)value)
        && [value doubleValue]>=low && [value doubleValue]<=high;
}
static BOOL CheckBoolean(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value)==CFBooleanGetTypeID();
}
static BOOL ObservationStamp(id value) {
    if(!Match(value,@"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(Z|\\+00:00)$"))return NO;
    // Round-trip rejects normalized invalid dates as well as malformed text.
    NSISO8601DateFormatter *format=[NSISO8601DateFormatter new];
    NSDate *date=[format dateFromString:value];
    NSString *canonical=[value hasSuffix:@"Z"]?value:[[value substringToIndex:[value length]-6] stringByAppendingString:@"Z"];
    return date && [[format stringFromDate:date] isEqual:canonical];
}
static BOOL VersionDescriptor(id value) {
    if(!Keys(value,@[@"schema_version",@"release_id",@"version",@"source_commit",@"manifest_sha256",@"notes"])
       || !CheckInteger(value[@"schema_version"],1,1) || !Text(value[@"version"])
       || !Match(value[@"source_commit"],@"^[0-9a-f]{40}$") || !Hash(value[@"manifest_sha256"])
       || ![value[@"notes"] isKindOfClass:NSString.class])return NO;
    NSString *release=value[@"release_id"];
    if(!Match(release,@"^zerospace-[0-9A-Za-z.+-]+-darwin-arm64\\.[0-9]+\\+[0-9a-f]{12}$"))return NO;
    NSRegularExpression *pattern=[NSRegularExpression regularExpressionWithPattern:@"^zerospace-([0-9A-Za-z.+-]+)-darwin-arm64\\.[0-9]+\\+([0-9a-f]{12})$" options:0 error:NULL];
    NSTextCheckingResult *match=[pattern firstMatchInString:release options:0 range:NSMakeRange(0,release.length)];
    if(![[release substringWithRange:[match rangeAtIndex:1]] isEqual:value[@"version"]]
       || ![[release substringWithRange:[match rangeAtIndex:2]] isEqual:[value[@"source_commit"] substringToIndex:12]])return NO;
    NSString *notes=value[@"notes"];NSData *bytes=[notes dataUsingEncoding:NSUTF8StringEncoding];
    if(!bytes || bytes.length>8192)return NO;
    for(NSUInteger i=0;i<notes.length;i++){unichar c=[notes characterAtIndex:i];if(c<32 && c!='\n' && c!='\r' && c!='\t')return NO;}
    return YES;
}
static NSDictionary *EmptyCheckState(void) {
    return @{@"schema_version":@1,@"source_ref":NSNull.null,@"last_attempt":NSNull.null,@"last_success":NSNull.null,
        @"next_due":NSNull.null,@"last_status":@"not_checked",@"available":NSNull.null};
}
static BOOL CheckState(id value) {
    if(!Keys(value,@[@"schema_version",@"source_ref",@"last_attempt",@"last_success",@"next_due",@"last_status",@"available"])
       || !CheckInteger(value[@"schema_version"],1,1)
       || ![@[@"not_checked",@"UP_TO_DATE",@"UPDATE_AVAILABLE",@"CURRENT_NEWER",@"CHECK_CONFLICT",@"CHECK_UNSUPPORTED",@"CHECK_UNAVAILABLE",@"CHECK_NOT_CONFIGURED"] containsObject:value[@"last_status"]])return NO;
    id source=value[@"source_ref"];
    if(source!=NSNull.null) {
        if(!Text(source) || ![source isAbsolutePath])return NO;
        for(NSUInteger i=0;i<[source length];i++){unichar c=[source characterAtIndex:i];if(c<32 || c==127)return NO;}
    }
    for(NSString *key in @[@"last_attempt",@"last_success",@"next_due"])
        if(value[key]!=NSNull.null && (!CheckNumber(value[key]) || [value[key] doubleValue]<0))return NO;
    return value[@"available"]==NSNull.null || VersionDescriptor(value[@"available"]);
}
static NSDictionary *ReadCachedObject(NSString *path) {
    NSData *bytes=ZSReadData(path,65536,YES,NULL);
    id value=bytes?[NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL]:nil;
    NSString *json=bytes?[[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding]:nil;
    if(!Object(value) || !json)return nil;
    // Foundation validates JSON syntax. This small lexical pass additionally
    // rejects duplicate decoded keys, as Python's existing private reader does.
    NSMutableArray<NSMutableSet *> *objects=[NSMutableArray array];
    for(NSUInteger i=0;i<json.length;i++) {
        unichar c=[json characterAtIndex:i];
        if(c=='{'){[objects addObject:[NSMutableSet set]];continue;}
        if(c=='}'){if(objects.count)[objects removeLastObject];continue;}
        if(c!='"')continue;
        NSUInteger begin=i++;
        while(i<json.length){c=[json characterAtIndex:i];if(c=='\\')i++;else if(c=='"')break;i++;}
        if(i>=json.length)return nil;
        NSUInteger after=i+1;
        while(after<json.length && [[NSCharacterSet whitespaceAndNewlineCharacterSet] characterIsMember:[json characterAtIndex:after]])after++;
        if(after<json.length && [json characterAtIndex:after]==':') {
            NSData *token=[[json substringWithRange:NSMakeRange(begin,i-begin+1)] dataUsingEncoding:NSUTF8StringEncoding];
            id key=[NSJSONSerialization JSONObjectWithData:token options:NSJSONReadingFragmentsAllowed error:NULL];
            NSMutableSet *seen=objects.lastObject;
            if(!Text(key) || !seen || [seen containsObject:key])return nil;
            [seen addObject:key];
        }
    }
    return value;
}
static NSDictionary *ReadCheckState(NSString *root) {
    NSDictionary *state=ReadCachedObject([root stringByAppendingPathComponent:@"state/native-app/update_check.json"]);
    return CheckState(state)?state:nil;
}
static BOOL StartDiagnostic(id value) {
    if(!Keys(value,@[@"schema_version",@"component",@"phase",@"stage",@"cause",@"budget_ms",@"elapsed_ms",@"child_exit"])
       || !CheckInteger(value[@"schema_version"],1,1))return NO;
    for(NSString *key in @[@"component",@"phase",@"stage",@"cause"])if(![value[key] isKindOfClass:NSString.class])return NO;
    NSArray *pair=@[value[@"component"],value[@"phase"]];
    if(![@[@[@"imessage",@"inspect"],@[@"imessage",@"gui-start"],
           @[@"imessage",@"config"],@[@"imessage",@"drift"],@[@"whatsapp",@"gui-start"],
           @[@"messaging.toml",@"config"],@[@"messaging.toml",@"drift"]] containsObject:pair]
       || ![@[@"preflight",@"confirmation",@"unknown"] containsObject:value[@"stage"]]
       || ![@[@"timeout",@"invalid_timeout",@"child_exit",@"process_unavailable",@"invalid_json",@"invalid_response",@"output_limit",@"unclassified"] containsObject:value[@"cause"]])return NO;
    if([value[@"stage"] isEqual:@"unknown"])
        return [value[@"cause"] isEqual:@"unclassified"] && value[@"budget_ms"]==NSNull.null
            && value[@"elapsed_ms"]==NSNull.null && value[@"child_exit"]==NSNull.null;
    if(![@[@[@"imessage",@"inspect"]] containsObject:pair]
       || !CheckInteger(value[@"budget_ms"],0,20000) || !CheckInteger(value[@"elapsed_ms"],0,120000))return NO;
    return [value[@"cause"] isEqual:@"child_exit"]?
        (CheckInteger(value[@"child_exit"],-255,255) && [value[@"child_exit"] intValue]!=0):value[@"child_exit"]==NSNull.null;
}
static BOOL Observations(id value) {
    if(!Keys(value,@[@"schema_version",@"automation",@"paths",@"startup",@"stopped"]) || !CheckInteger(value[@"schema_version"],1,1))return NO;
    NSArray *labels=@[@"com.alohapeople.zerospace.imessage",@"com.alohapeople.zerospace.whatsapp-bridge",@"com.alohapeople.zerospace.whatsapp-baileys",@"com.alohapeople.zerospace.mail"];
    for(NSString *key in @[@"automation",@"paths",@"startup",@"stopped"]) {
        NSDictionary *row=value[key];if(row==(id)NSNull.null)continue;
        if([key isEqual:@"automation"]) {
            if(!Keys(row,@[@"operation",@"target",@"status",@"osstatus",@"requested_prompt",@"checked_at"])
               || ![row[@"operation"] isEqual:@"messages-automation"] || ![row[@"target"] isEqual:@"com.apple.MobileSMS"]
               || !CheckInteger(row[@"osstatus"],INT32_MIN,INT32_MAX) || !CheckBoolean(row[@"requested_prompt"])
               || !ObservationStamp(row[@"checked_at"]))return NO;
            int status=[row[@"osstatus"] intValue];
            if(![row[@"status"] isEqual:status==0?@"pass":status==-1744?@"not_checked":status==-1743?@"denied":@"error"])return NO;
            continue;
        }
        BOOL paths=[key isEqual:@"paths"];
        NSArray *fields=paths?@[@"checked_at",@"exit_code",@"status",@"error_codes",@"results"]:
            @[@"checked_at",@"exit_code",@"status",@"error_codes",@"services",@"roles",@"jobs",@"jobs_status"];
        BOOL diagnostic=[key isEqual:@"startup"] && Object(row) && row[@"diagnostic"]!=nil;
        if(diagnostic)fields=[fields arrayByAddingObject:@"diagnostic"];
        if(!Keys(row,fields) || !ObservationStamp(row[@"checked_at"]) || !CheckInteger(row[@"exit_code"],0,255)
           || ![@[@"ready",@"stopped",@"checked",@"attention_required",@"error"] containsObject:row[@"status"]]
           || ![row[@"error_codes"] isKindOfClass:NSArray.class] || [row[@"error_codes"] count]>32)return NO;
        for(id code in row[@"error_codes"])if(!Match(code,@"^[A-Za-z0-9_-]{1,96}$"))return NO;
        if(diagnostic && (!CheckInteger(row[@"exit_code"],30,30) || ![row[@"status"] isEqual:@"error"]
           || ![row[@"error_codes"] isEqual:@[@"preflight_failed"]] || !StartDiagnostic(row[@"diagnostic"])))return NO;
        if(paths) {
            if(![row[@"results"] isKindOfClass:NSArray.class] || [row[@"results"] count]>16)return NO;
            NSMutableSet *seen=[NSMutableSet set];
            for(NSDictionary *probe in row[@"results"]) {
                if(!Keys(probe,@[@"operation",@"status",@"code",@"errno",@"osstatus",@"checked_at"])
                   || ![@[@"configured-paths",@"messages-schema",@"own-state",@"own-logs",@"imessage-inbox",@"imessage-outbox",@"whatsapp-inbox",@"whatsapp-outbox",@"messages-own-staging",@"selected-attachment"] containsObject:probe[@"operation"]]
                   || [seen containsObject:probe[@"operation"]]
                   || ![@[@"pass",@"denied",@"missing",@"error",@"not_checked"] containsObject:probe[@"status"]]
                   || ![@[@"OK",@"PATH_DENIED",@"PATH_MISSING",@"PATH_ERROR",@"PATH_PROBE_INVALID",@"EXPLICIT_ACTION_REQUIRED"] containsObject:probe[@"code"]]
                   || (probe[@"errno"]!=NSNull.null && !CheckInteger(probe[@"errno"],0,INT32_MAX))
                   || (probe[@"osstatus"]!=NSNull.null && !CheckInteger(probe[@"osstatus"],INT32_MIN,INT32_MAX))
                   || ([probe[@"status"] isEqual:@"not_checked"]?probe[@"checked_at"]!=NSNull.null:!ObservationStamp(probe[@"checked_at"])))return NO;
                [seen addObject:probe[@"operation"]];
            }
        } else {
            if(![@[@"running",@"disabled",@"stopped",@"not_checked"] containsObject:row[@"services"]]
               || ![row[@"roles"] isKindOfClass:NSArray.class] || [row[@"roles"] count]>4
               || [NSSet setWithArray:row[@"roles"]].count!=[row[@"roles"] count]
               || ![@[@"observed",@"not_checked"] containsObject:row[@"jobs_status"]]
               || ![row[@"jobs"] isKindOfClass:NSArray.class] || [row[@"jobs"] count]>4
               || ([row[@"jobs_status"] isEqual:@"not_checked"] && [row[@"jobs"] count]))return NO;
            for(id role in row[@"roles"])if(![@[@"imessage",@"whatsapp_bridge",@"mail",@"node"] containsObject:role])return NO;
            NSMutableSet *seen=[NSMutableSet set];
            for(NSDictionary *job in row[@"jobs"]) {
                if(!Keys(job,@[@"label",@"launcher_pid",@"worker_pid",@"present",@"launcher_verified",@"verified",@"healthy",@"state",@"reason"])
                   || ![labels containsObject:job[@"label"]] || [seen containsObject:job[@"label"]]
                   || !CheckInteger(job[@"launcher_pid"],0,INT32_MAX) || !CheckInteger(job[@"worker_pid"],0,INT32_MAX)
                   || ![@[@"absent",@"pending",@"unhealthy",@"running"] containsObject:job[@"state"]]
                   || (job[@"reason"]!=NSNull.null && ![job[@"reason"] isEqual:@"NATIVE_OWNER_UNCERTAIN"]))return NO;
                for(NSString *field in @[@"present",@"launcher_verified",@"verified",@"healthy"])if(!CheckBoolean(job[field]))return NO;
                [seen addObject:job[@"label"]];
            }
        }
    }
    return YES;
}
static NSDictionary *ObservedDiagnostics(NSString *root) {
    NSMutableDictionary *result=[@{@"scope":@"last_observed",@"automation":@{@"status":@"not_checked"},
        @"paths":@{@"status":@"not_checked"},@"startup":@{@"status":@"not_checked"},
        @"stopped":@{@"status":@"not_checked"},@"version_check":EmptyCheckState()} mutableCopy];
    NSString *directory=[root stringByAppendingPathComponent:@"state/native-app"];
    NSString *path=[directory stringByAppendingPathComponent:@"observations.json"];
    if(Present(path)) {
        NSDictionary *rows=ReadCachedObject(path);
        if(Observations(rows)) {
            for(NSString *key in @[@"automation",@"paths",@"startup",@"stopped"])
                if(rows[key]!=(id)NSNull.null)result[key]=rows[key];
        } else result[@"observation_code"]=@"OBSERVATION_INVALID";
    }
    path=[directory stringByAppendingPathComponent:@"update_check.json"];
    if(Present(path)) {
        NSDictionary *check=ReadCachedObject(path);
        if(CheckState(check))result[@"version_check"]=check;
        else result[@"version_check"]=@{@"last_status":@"not_checked",@"code":@"CHECK_STATE_INVALID"};
    }
    return result;
}

// Local inspection never starts installed Python or creates locks/run records.
#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static NSDictionary *InspectLocalPayload(NSArray *cli, NSString *root, NSString *bundle, int *exitCode, BOOL *asJSON) {
    NSString *command=cli.firstObject,*source=nil,*pin=nil; BOOL json=NO;
    BOOL check=[command isEqual:@"check"] || [command isEqual:@"update"];
    NSMutableSet *seen=[NSMutableSet set];
    for(NSUInteger i=1;i<cli.count;i++) {
        NSString *option=cli[i]; if([seen containsObject:option]){*exitCode=2;return nil;}[seen addObject:option];
        if([option isEqual:@"--json"])json=YES;
        else if(check && [command isEqual:@"update"] && [option isEqual:@"--check"])continue;
        else if(check && [@[@"--source",@"--expected-manifest-sha256"] containsObject:option]) {
            if(++i>=cli.count){*exitCode=2;return nil;}
            if([option isEqual:@"--source"])source=cli[i];else pin=cli[i];
        } else {*exitCode=2;return nil;}
    }
    NSError *error=nil; int h=-1,l=-1,code=8; NSString *status=@"incomplete";
    NSFileManager *fm=NSFileManager.defaultManager;
    NSMutableDictionary *data=[@{@"inspection":@"local",@"complete":@NO,
        @"checks":@[],@"channels":@{@"imessage":NSNull.null,@"whatsapp":NSNull.null},
        @"channel_state_scope":@"configuration",@"channel_health":@"not_checked",
        @"routing":@{@"status":@"unavailable",@"code":@"not_checked",@"reason":@"not_checked"},
        @"state":[fm fileExistsAtPath:root]?@"unverified":@"root_absent"} mutableCopy];
    data[@"observations"]=ObservedDiagnostics(root);
    do {
        if(!Canonical(root) || !Canonical(bundle)){ZSSetError(&error,@"NATIVE_PATH_UNSAFE");break;}
        h=ZSOpenExistingLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.native-host.lock"],&error);
        if(h<0)break;
        l=ZSOpenExistingLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],&error);
        if(l<0)break; // Nonblocking; release H even if a writer already owns L.
        NSArray *siblings=[fm contentsOfDirectoryAtPath:root.stringByDeletingLastPathComponent error:&error];
        if(!siblings)break;
        NSMutableArray *pending=[NSMutableArray array],*diagnostics=[NSMutableArray array];
        for(NSString *name in siblings) {
            if([name hasPrefix:@".ZeroSpace.transaction."] && [name hasSuffix:@".json"])[pending addObject:name];
            if([name hasPrefix:@".ZeroSpace.install-output-unconfirmed."])[diagnostics addObject:name];
        }
        data[@"pending_journals"]=[pending sortedArrayUsingSelector:@selector(compare:)];
        data[@"output_diagnostics"]=[diagnostics sortedArrayUsingSelector:@selector(compare:)];
        if(pending.count || diagnostics.count || Present([root stringByAppendingPathComponent:@"state/native-app/start-permit.json"])
           || Present([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.skill-repair.json"])) {
            status=@"recovery_required";data[@"state"]=status;ZSSetError(&error,@"NATIVE_RECOVERY_REQUIRED");break;
        }
        BOOL removal=NO;
        for(NSString *name in siblings)if([name hasPrefix:@".ZeroSpace.uninstall-receipt."] && [name hasSuffix:@".json"])removal=YES;
        if(removal && !Present([root stringByAppendingPathComponent:@"config/installed-release.json"])
           && !Present([root stringByAppendingPathComponent:@"config/native-app.json"])) {
            data[@"state"]=@"removal_unverified";
            NSArray *receipts=InspectRetirement(root,bundle,siblings,&error);if(!receipts)break;
            data[@"removal_receipts"]=receipts;status=@"uninstalled";data[@"state"]=status;
        } else if(!Present(root) && !Present(bundle)) {status=@"not_installed";data[@"state"]=status;}
        else {
            NSDictionary *receipt=Receipt(root,bundle,&error);if(!receipt){data[@"state"]=@"damaged";break;}
            if([receipt[@"status"] isEqual:@"prepared"]) {
                if(Present([root stringByAppendingPathComponent:@"config/installed-release.json"])) {
                    if(!ValidateLocalPair(root,bundle,YES,&error)){data[@"state"]=@"damaged";break;}
                    status=@"prepared_over_legacy";
                } else {
                    BOOL codePresent=NO;
                    for(NSString *name in @[@"app",@"bin",@"toolchain"])if(Present([root stringByAppendingPathComponent:name]))codePresent=YES;
                    if(codePresent){data[@"state"]=@"damaged";ZSSetError(&error,@"HOST_PRODUCT_MISMATCH");break;}
                    status=@"prepared";
                }
            } else {
                if(!ZSValidateInstalled(root,bundle,&error)){data[@"state"]=@"damaged";break;}
                status=@"installed";
            }
            data[@"state"]=status;
            if(check) {
                if(!source)source=receipt[@"source_directory"];
                if(!pin && [source isEqual:receipt[@"source_directory"]])pin=receipt[@"expected_manifest_sha256"];
            }
        }
        if(check) {
            if(!Canonical(source) || !Hash(pin)){ZSSetError(&error,@"RELEASE_TRUST_REQUIRED");break;}
            NSData *snapshot=ZSReadData([source stringByAppendingPathComponent:@"manifest.json"],1048576,NO,&error);
            if(!snapshot)break;
            if(![ZSDataDigest(snapshot) isEqual:pin]){ZSSetError(&error,@"RELEASE_TRUST_MISMATCH");break;}
            NSDictionary *manifest=[NSJSONSerialization JSONObjectWithData:snapshot options:0 error:&error];
            if(!Object(manifest) || !One(manifest[@"schema_version"]) || !Text(manifest[@"release_id"])) {
                ZSSetError(&error,@"manifest_invalid");break;
            }
            BOOL hasProduct=[@[@"installed",@"prepared_over_legacy"] containsObject:status];
            NSDictionary *metadata=hasProduct?ZSReadObject([root stringByAppendingPathComponent:@"config/installed-release.json"],1048576,&error):nil;
            if(hasProduct && !metadata)break;
            if(metadata && [metadata[@"release_id"] isEqual:manifest[@"release_id"]] && ![metadata[@"manifest_sha256"] isEqual:pin]) {
                ZSSetError(&error,@"manifest_invalid");break;
            }
            // Compatibility is a local comparison of the authenticated snapshot.
            NSDictionary *compatibility=manifest[@"compatibility"];
            if(!Object(compatibility) || ![compatibility[@"from_release"] isKindOfClass:NSArray.class]
               || [compatibility[@"migration"] isEqual:@"required-unsupported"]
               || (metadata && ![metadata[@"release_id"] isEqual:manifest[@"release_id"]]
                   && ![compatibility[@"from_release"] containsObject:metadata[@"release_id"]])) {
                ZSSetError(&error,@"update_incompatible");break;
            }
            data[@"release_id"]=manifest[@"release_id"];
            data[@"release_validation"]=@"authorization_and_local_comparison";
            status=metadata && [metadata[@"manifest_sha256"] isEqual:pin]?@"UP_TO_DATE":@"UPDATE_AVAILABLE";
        }
        data[@"checks"]=@[@{@"check":@"installed-pair",@"status":@"pass",@"code":@"OK",@"detail":@"local_integrity_only"},
            @{@"check":@"skill-copies",@"status":@"warning",@"code":@"not_checked",@"detail":@"not_observed"},
            @{@"check":@"task-v1-registry",@"status":@"warning",@"code":@"not_checked",@"detail":@"not_observed"}];
        data[@"complete"]=@YES;code=0;
    } while(NO);
    CloseFD(&l);CloseFD(&h);
    if(error){status=[error.localizedDescription isEqual:@"NATIVE_BUSY"]?@"busy":([status isEqual:@"recovery_required"]?status:@"incomplete");code=[status isEqual:@"busy"]?3:8;}
    NSArray *errors=error?@[@{@"code":error.localizedDescription,@"component":@"local_state",@"phase":@"inspection",@"detail":@""}]:@[];
    if([@[@"status",@"doctor"] containsObject:command] && error)errors=@[error.localizedDescription];
    NSDictionary *payload=@{@"schema_version":@1,@"command":command,@"ok":code==0?@YES:@NO,@"status":status,@"data":data,@"warnings":@[@"not_checked"],@"errors":errors};
    *exitCode=code;*asJSON=json;return payload;
}
static int InspectLocal(NSArray *cli, NSString *root, NSString *bundle) {
    int code=2;BOOL json=NO;
    NSDictionary *payload=InspectLocalPayload(cli,root,bundle,&code,&json);
    if(!payload)return Failure(@"USAGE",2);
    if(json){NSData *bytes=[NSJSONSerialization dataWithJSONObject:payload options:NSJSONWritingSortedKeys error:NULL];
        if(!bytes || !ZSWriteAll(STDOUT_FILENO,bytes.bytes,bytes.length) || !ZSWriteAll(STDOUT_FILENO,"\n",1))return 8;}
    else printf("%s\n",[payload[@"status"] UTF8String]);
    return code;
}

#endif
// The exact queries 'channel status imessage|whatsapp [--json]' only. Returns the channel name or nil.
static NSString *ChannelStatusQuery(NSArray *cli, BOOL *json) {
    if(cli.count<3 || cli.count>4 || ![cli[0] isEqual:@"channel"] || ![cli[1] isEqual:@"status"]
       || ![@[@"imessage",@"whatsapp"] containsObject:cli[2]])return nil;
    if(cli.count==4 && ![cli[3] isEqual:@"--json"])return nil;
    *json=cli.count==4;return cli[2];
}
// Last recorded observation of the services of one channel, with its date; never a current state.
static NSDictionary *ChannelObservation(NSDictionary *row, NSArray *roles) {
    if(![row isKindOfClass:NSDictionary.class] || ![row[@"checked_at"] isKindOfClass:NSString.class])return @{@"status":@"not_checked"};
    NSMutableArray *mine=[NSMutableArray array];
    for(NSString *role in row[@"roles"])if([roles containsObject:role])[mine addObject:role];
    NSMutableArray *jobs=[NSMutableArray array];
    for(NSDictionary *job in row[@"jobs"])for(NSString *role in roles)
        if([job[@"label"] hasSuffix:[@"." stringByAppendingString:[role stringByReplacingOccurrencesOfString:@"_" withString:@"-"]]]
           || ([role isEqual:@"node"] && [job[@"label"] hasSuffix:@".whatsapp-baileys"]))[jobs addObject:job];
    return @{@"checked_at":row[@"checked_at"],@"applies":mine.count>0?@YES:@NO,@"observed_status":row[@"status"],@"services":row[@"services"],
             @"roles":mine,@"jobs":jobs,@"jobs_status":row[@"jobs_status"]};
}
// Product integrity failed but the host is verified: report what is known, dated, without starting installed code.
static int PartialChannelStatus(NSString *channel, BOOL json, NSString *root) {
    NSDictionary *observed=ObservedDiagnostics(root);
    NSArray *roles=[channel isEqual:@"imessage"]?@[@"imessage"]:@[@"whatsapp_bridge",@"node"];
    NSDictionary *startup=ChannelObservation(observed[@"startup"],roles),*stopped=ChannelObservation(observed[@"stopped"],roles);
    NSDictionary *data=@{@"inspection":@"native_partial",@"complete":@NO,@"channel":channel,
        @"product_integrity":@{@"status":@"mismatch",@"code":@"HOST_PRODUCT_MISMATCH"},@"host_integrity":@{@"status":@"verified"},
        @"current_state":@"unknown",@"channel_state_scope":@"last_observed",
        @"observations":@{@"scope":@"last_observed",@"startup":startup,@"stopped":stopped},
        @"not_observed":@[@"configuration",@"enabled",@"connection",@"queue",@"routing"]};
    NSDictionary *payload=@{@"schema_version":@1,@"command":[@"channel status " stringByAppendingString:channel],@"ok":@NO,@"status":@"product_mismatch_partial",
        @"data":data,@"warnings":@[@"not_checked"],@"errors":@[@{@"code":@"HOST_PRODUCT_MISMATCH",@"component":@"product",@"phase":@"inspection",@"detail":@""}]};
    if(json){NSData *bytes=[NSJSONSerialization dataWithJSONObject:payload options:NSJSONWritingSortedKeys error:NULL];
        if(!bytes || !ZSWriteAll(STDOUT_FILENO,bytes.bytes,bytes.length) || !ZSWriteAll(STDOUT_FILENO,"\n",1))return 8;}
    else printf("product_mismatch_partial\n");
    fprintf(stderr,"HOST_PRODUCT_MISMATCH\n");
    return 8;
}

#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static int MaintenanceHandoffTo(NSArray *cli, NSString *root, NSString *bundle, int *hostLock, BOOL privateLog) {
    BOOL uninstall=[cli.firstObject isEqual:@"uninstall"];
    if(!uninstall && ![cli.firstObject isEqual:@"update"])return Failure(@"HOST_UPDATE_REQUIRED",5);
    NSError *error=nil;if(!InstallOutputConfirmed(root,&error))return Failure(@"NATIVE_RECOVERY_REQUIRED",8);
    NSDictionary *receipt=Receipt(root,bundle,&error);
    if(!receipt || (!uninstall && ![receipt[@"status"] isEqual:@"installed"]))return Failure(error.localizedDescription?:@"HOST_PRODUCT_MISMATCH",8);
    error=nil;
    NSString *source=receipt[@"source_directory"],*pin=nil; BOOL json=NO,repair=NO,replace=NO;
    NSMutableSet *seen=[NSMutableSet set];
    for(NSUInteger i=1;i<cli.count;i++) {
        NSString *option=cli[i];if([seen containsObject:option])return Failure(@"USAGE",2);[seen addObject:option];
        if([@[@"--source",@"--expected-manifest-sha256"] containsObject:option]) {
            if(++i>=cli.count)return Failure(@"USAGE",2);
            if([option isEqual:@"--source"])source=cli[i];else pin=cli[i];
        } else if([option isEqual:@"--json"])json=YES;
        else if(!uninstall && [option isEqual:@"--repair-skills"])repair=YES;
        else if(!uninstall && [option isEqual:@"--replace-host-and-update"])replace=YES;
        else return Failure(@"USAGE",2);
    }
    if(!pin && [source isEqual:receipt[@"source_directory"]])pin=receipt[@"expected_manifest_sha256"];
    NSDictionary *copy=CopyAuthorizedBootstrap(root,source,pin,&error);
    if(!copy)return Failure(error.localizedDescription?:@"RELEASE_TRUST_REQUIRED",5);
    NSMutableArray *arguments=[BootstrapArguments(copy,root,!json,repair,replace) mutableCopy];
    if(uninstall)[arguments addObject:@"--uninstall"];
    if(privateLog) {
        NSString *path=[copy[@"directory"] stringByAppendingString:@".operation.log"];
        int log=open(path.fileSystemRepresentation,O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,0600);
        if(log<0 || dup2(log,STDOUT_FILENO)<0 || dup2(log,STDERR_FILENO)<0){if(log>=0)close(log);return Failure(@"NATIVE_LOG_FAILED",8);}
        close(log);
    }
    char **values=calloc(arguments.count+1,sizeof(char *));if(!values)return Failure(@"NATIVE_SPAWN_FAILED",8);
    for(NSUInteger i=0;i<arguments.count;i++)values[i]=strdup([arguments[i] UTF8String]);
    CloseFD(hostLock); // No H/L or installed interpreter survives the exec.
    ZSExecv("/bin/sh",values);
    for(NSUInteger i=0;i<arguments.count;i++)free(values[i]);free(values);
    [[NSFileManager defaultManager] removeItemAtPath:copy[@"directory"] error:NULL];
    if(privateLog) {
        // exec failed after releasing H: do not return to an operable GUI.
        Failure(@"NATIVE_SPAWN_FAILED",8);fflush(stderr);_exit(8);
    }
    return Failure(@"NATIVE_SPAWN_FAILED",8);
}

static int MaintenanceHandoff(NSArray *cli, NSString *root, NSString *bundle, int *hostLock) {
    return MaintenanceHandoffTo(cli,root,bundle,hostLock,NO);
}
#endif


#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
static NSString *const ResidentShow=@"com.alohapeople.zerospace.show";
#endif
static NSString *const ResidentQuit=@"com.alohapeople.zerospace.quit";
static NSString *const ResidentMaintenance=@"com.alohapeople.zerospace.maintenance";
static NSString *ResidentLock(NSString *root) {return [root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.resident.lock"];}
static NSString *ResidentRecord(NSString *root) {return [root stringByAppendingPathComponent:@"state/native-app/resident.json"];}
static NSNumber *ResidentSession(void) {
    SecuritySessionId session=0;SessionAttributeBits attributes=0;
    return @(SessionGetInfo(callerSecuritySession,&session,&attributes)==errSecSuccess?session:0);
}
static BOOL ResidentSuppressed(NSString *root) {
    if(!NoPendingTransactions(root,NULL))return YES;
    NSString *path=[root stringByAppendingPathComponent:@"state/native-app/session-ending.json"];
    if(!Present(path))return NO;
    NSDictionary *stamp=ZSReadObject(path,4096,NULL);if(!stamp)return YES;
    if(![stamp[@"boot_id"] isEqual:ZSBootID()])return NO;
    NSNumber *session=ResidentSession();
    return ![session unsignedIntValue] || ![stamp[@"session"] unsignedIntValue] || [stamp[@"session"] isEqual:session];
}
static BOOL ResidentReady(NSString *root, NSString *bundle) {
    NSDictionary *record=ZSReadObject(ResidentRecord(root),65536,NULL);
    return Object(record) && IdentityShape(record[@"identity"]) && [record[@"boot_id"] isEqual:ZSBootID()] &&
        [record[@"identity"][@"executable"] isEqual:LifecycleExecutable(root,bundle)] &&
        ZSSameProcess(record[@"identity"]);
}
static BOOL ResidentMaintenanceHeld(NSString *root) {
    NSError *error=nil;int fd=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,&error));
    if(fd>=0){CloseFD(&fd);return NO;}return [error.localizedDescription isEqual:@"NATIVE_BUSY"];
}
int ZSRequestResidentExit(NSString *root, NSString *bundle) {
    if(!ResidentMaintenanceHeld(root) || !Receipt(root,bundle,NULL))return 3;
    double deadline=Monotonic()+5;
    do {
        NSError *error=nil;int fd=ControlFD(ZSOpenLock(ResidentLock(root),YES,&error));
        if(fd>=0){CloseFD(&fd);if(!ResidentReady(root,bundle))return 0;}
        else if(![error.localizedDescription isEqual:@"NATIVE_BUSY"])return 3;
        [NSDistributedNotificationCenter.defaultCenter postNotificationName:ResidentMaintenance object:root userInfo:nil deliverImmediately:YES];
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
    } while(Monotonic()<deadline);
    return 3;
}
int ZSRunAuxiliary(NSString *directory, NSString *root, NSString *bundle, int (^operation)(void)) {
    NSError *error=nil;int h=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.native-host.lock"],NO,&error));
    int l=h>=0?ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,&error)):-1;
    int result=3;
    NSDictionary *receipt=l>=0?ZSValidateInstalled(root,bundle,&error):nil;
    if(receipt && NoPendingTransactions(root,&error) && RunsPermitAdmission(root,bundle,@"cli",@"SH",receipt,&error)) {
        result=operation();
    } else if(ZSPrivateDirectory(directory,NO,NULL) && !Present([directory stringByAppendingPathComponent:@"response.json"]))
        ZSWriteObject([directory stringByAppendingPathComponent:@"response.json"],@{@"ok":@NO,@"error":@"native_busy"},NULL);
    CloseFD(&l);CloseFD(&h);return result;
}

#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
#import "../../../../tests/installer/native_legacy_window.inc"
#endif
#ifdef ZS_ENTRY_FIXTURE
int ZSRunResidentFixture(NSString *root, NSString *bundle, NSString *directory) {
    pid_t front=NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier;
    return ZSRunAuxiliary(directory,root,bundle,^int{
        return ZSWriteObject([directory stringByAppendingPathComponent:@"response.json"],
            @{@"ok":@YES,@"policy":@(NSApp.activationPolicy),@"front_before":@(front),
              @"front_after":@(NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier)},NULL)?0:3;
    });
}
#endif

#ifndef ZS_WATCH_SECONDS
#define ZS_WATCH_SECONDS 60
#endif
#ifndef ZS_SCHEDULER_STALE_SECONDS
#define ZS_SCHEDULER_STALE_SECONDS 600
#endif
#ifndef ZS_RESIDENT_CHECKED
#define ZS_RESIDENT_CHECKED(delay)
#endif

@interface ZSResident : NSObject <NSApplicationDelegate>
@property(copy) NSString *root;
@property(copy) NSString *bundle;
@property(strong) NSTimer *timer;
@property BOOL checking;
@property double clockAnomaly;
@property double retryAfter;
@property NSUInteger refusals;
#ifdef ZS_PRODUCT_LIFECYCLE
@property(strong) NSTask *watcher;
@property double watchSince;
@property double watchTick;
@property pid_t launcherPID;
@property BOOL recorded;
#endif
@end

@implementation ZSResident
- (void)quit:(NSNotification *)note {
    if ([note.name isEqual:ResidentMaintenance] && !ResidentMaintenanceHeld(self.root)) return;
    if (!self.checking) [NSApp terminate:nil];
}
- (void)logout:(NSNotification *)note {
    (void)note;
    ZSWriteObject([self.root stringByAppendingPathComponent:@"state/native-app/session-ending.json"],
                  @{@"boot_id":ZSBootID()?:@"", @"session":ResidentSession()},NULL);
}
- (void)scheduleCheck:(NSTimeInterval)minimum {
    [self.timer invalidate];
    NSDictionary *state=ReadCheckState(self.root);
    double now=VersionClock(self.root,YES);
    double due=[state[@"next_due"] isKindOfClass:NSNumber.class] ? [state[@"next_due"] doubleValue]-now : 0;
    if ([state[@"last_attempt"] isKindOfClass:NSNumber.class] && [state[@"last_attempt"] doubleValue]>now) {
        if (!self.clockAnomaly) self.clockAnomaly=Monotonic();
        due=3600-(Monotonic()-self.clockAnomaly);
    }
    self.timer=[NSTimer scheduledTimerWithTimeInterval:MAX(MAX(minimum,due),self.retryAfter-Monotonic()) target:self selector:@selector(check:) userInfo:nil repeats:NO];
}
- (void)wake:(NSNotification *)note {
    (void)note;
#ifdef ZS_PRODUCT_LIFECYCLE
    self.watchSince=self.watchTick=time(NULL);
#endif
    if (!self.checking) [self scheduleCheck:1];
}
#ifdef ZS_PRODUCT_LIFECYCLE
// The stopped-scheduler notice uses neither the scheduler, the channels nor the run records, so no admission here.
// It only reads the heartbeat and leaves the decision and the single send to a child that is never waited for.
- (void)watch:(NSTimer *)timer {
    (void)timer;
    double now=time(NULL);
    // A gap between ticks means the Mac slept. Installation and maintenance also restart the count.
    if (now-self.watchTick>3*ZS_WATCH_SECONDS || ResidentMaintenanceHeld(self.root)) self.watchSince=now;
    self.watchTick=now;
    if (self.watcher.running) return;
    NSDictionary *heartbeat=ZSReadObject([self.root stringByAppendingPathComponent:@"state/mail-classification/service-status.json"],65536,NULL);
    // Only a completed poll advances progress. Older services lack last_success_at.
    double observed=NSDate.date.timeIntervalSince1970;
    id stamp=heartbeat[@"heartbeat_at"], progress=heartbeat[@"last_success_at"];
    if (!progress && [heartbeat[@"status"] isEqual:@"running"]) progress=stamp;
    BOOL fresh=CheckNumber(stamp) && CheckNumber(progress) && [progress doubleValue]>0
        && [progress doubleValue]<=[stamp doubleValue] && [stamp doubleValue]<=observed
        && observed-[progress doubleValue]<ZS_SCHEDULER_STALE_SECONDS;
    BOOL stale=(!fresh || [heartbeat[@"status"] isEqual:@"stopped"]
        || [heartbeat[@"status"] isEqual:@"stopping_incomplete"]) &&
        now-self.watchSince>=ZS_SCHEDULER_STALE_SECONDS;
    // An open outage is also checked so that a recovery rearms the notice.
    if (!stale && !Present([self.root stringByAppendingPathComponent:@"state/native-app/scheduler-outage.json"])) return;
    NSString *python=[self.root stringByAppendingPathComponent:@"app/venv/bin/python"];
    if (![PhysicalPath(python) isEqual:PhysicalPath([self.root stringByAppendingPathComponent:@"toolchain/python/bin/python3.13"])]) return;
    NSTask *child=[NSTask new];
    child.executableURL=[NSURL fileURLWithPath:python];
    child.arguments=@[@"-B",@"-X",@"pycache_prefix=/dev/null",@"-I",@"-s",@"-E",@"-m",@"zerospace_automation.watchdog",
        @"--root",self.root,@"--since",[NSString stringWithFormat:@"%.0f",self.watchSince]];
    child.environment=ChildEnvironment(self.root);
    child.standardInput=child.standardOutput=child.standardError=NSFileHandle.fileHandleWithNullDevice;
    if ([child launchAndReturnError:NULL]) self.watcher=child;
}
#endif
- (void)check:(NSTimer *)timer {
    (void)timer;
    self.checking=YES;
    NSString *argument=self.clockAnomaly ? @"{\"manual\":false,\"source_ref\":null,\"clock_retry\":true}" :
                                          @"{\"manual\":false,\"source_ref\":null,\"clock_retry\":false}";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0),^{
        int lock=ControlFD(ZSOpenLock([self.root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,NULL));
        BOOL validated=lock>=0;
        NSDictionary *receipt=lock>=0?ZSValidateInstalled(self.root,self.bundle,NULL):nil;
        BOOL admitted=receipt && NoPendingTransactions(self.root,NULL) && RunsPermitAdmission(self.root,self.bundle,@"cli",@"SH",receipt,NULL);
        if (admitted) {
            NSFileHandle *sink=NSFileHandle.fileHandleWithNullDevice;
            RunChildTo(@[@"__native_gui",@"versioncheck",argument],self.root,self.bundle,@"cli",@"SH",receipt,&lock,sink.fileDescriptor,sink.fileDescriptor);
        }
        CloseFD(&lock);
        dispatch_async(dispatch_get_main_queue(),^{
            // A blocked admission repeats the whole validation, so it backs off like the supervisor's retries.
            // A busy install lock validated nothing and is retried soon.
            self.refusals=admitted?0:self.refusals+(validated?1:0);
            NSTimeInterval delay=admitted?3600:validated?MIN(600,5U<<MIN(7,self.refusals-1)):5;
            ZS_RESIDENT_CHECKED(delay);
            self.checking=NO; self.clockAnomaly=0; self.retryAfter=Monotonic()+delay; [self scheduleCheck:1];
        });
    });
}
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    (void)note;
    NSDistributedNotificationCenter *center=NSDistributedNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(quit:) name:ResidentQuit object:self.root];
    [center addObserver:self selector:@selector(quit:) name:ResidentMaintenance object:self.root];
    NSNotificationCenter *workspace=NSWorkspace.sharedWorkspace.notificationCenter;
    [workspace addObserver:self selector:@selector(logout:) name:NSWorkspaceWillPowerOffNotification object:nil];
    NSDictionary *identity=ZSProcessIdentity(getpid());
    BOOL recorded=identity && ZSWriteObject(ResidentRecord(self.root),@{@"identity":identity,@"boot_id":ZSBootID()?:@""},NULL);
#ifdef ZS_PRODUCT_LIFECYCLE
    self.recorded=recorded;
    if (!recorded) { [NSApp stop:nil]; return; }
    [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:YES block:^(NSTimer *timer){
        if (getppid()!=self.launcherPID && !self.checking) { [timer invalidate]; [NSApp terminate:nil]; }
    }];
    [workspace addObserver:self selector:@selector(wake:) name:NSWorkspaceDidWakeNotification object:nil];
    self.watchSince=self.watchTick=time(NULL);
    [NSTimer scheduledTimerWithTimeInterval:ZS_WATCH_SECONDS target:self selector:@selector(watch:) userInfo:nil repeats:YES];
    [self scheduleCheck:1];
#else
    (void)recorded;
    if (ZSValidateInstalled(self.root,self.bundle,NULL) && NoPendingTransactions(self.root,NULL)) {
        [workspace addObserver:self selector:@selector(wake:) name:NSWorkspaceDidWakeNotification object:nil];
        [self scheduleCheck:1];
    }
#endif
}
- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)visible {
    (void)sender; (void)visible; return NO;
}
@end

#ifdef ZS_ENTRY_FIXTURE
#import "../../../../tests/installer/native_resident_fixture.inc"
#define ResidentDelegate ZSTestResident
#else
#define ResidentDelegate ZSResident
#endif

static int PendingOriginRetry(NSString *reference, NSString *reason, BOOL confirm) {
    NSDictionary *output=@{@"ok":@NO,@"command":@"messaging send",@"data":@{@"reference":reference,
        @"state":@"origin_retry_required",@"detail":reason,@"automatic_retry":@NO,@"pre_admission":@YES,
        @"next":confirm?[@"Repeat send --confirm from the originating conversation with reference " stringByAppendingString:reference]:
            [@"Repeat the original send from the same real session with reference " stringByAppendingString:reference]}};
    NSData *data=[NSJSONSerialization dataWithJSONObject:output options:0 error:NULL];
    ZSWriteAll(STDOUT_FILENO,data.bytes,data.length);ZSWriteAll(STDOUT_FILENO,"\n",1);
    return 3;
}

static int PendingMessage(NSArray<NSString *> *requested, NSString *root, NSString *bundle, NSString *reason) {
    // This is native data persistence only: never run replaceable Python behind a maintenance lock.
    NSString *sender=NSProcessInfo.processInfo.environment[@"CODEX_THREAD_ID"];
    NSString *retryRef=nil;BOOL confirm=NO,shortInternal=YES;
    for(NSUInteger i=0;i<requested.count;i++) {
        NSString *option=[requested[i] componentsSeparatedByString:@"="].firstObject;
        if([@[@"--intent",@"--kind",@"--subject",@"--forward-file",@"--in-reply-to"] containsObject:option])shortInternal=NO;
        if([@[@"--reference",@"--confirm"] containsObject:option]) {
            retryRef=[requested[i] containsString:@"="]?[requested[i] substringFromIndex:option.length+1]:
                (i+1<requested.count?requested[i+1]:nil);
            if([option isEqual:@"--confirm"])confirm=YES;
        }
    }
    if(!Text(sender) && !shortInternal)return Failure(reason,3);
    if(confirm || !Text(sender))return PendingOriginRetry(Text(retryRef)?retryRef:[@"IN-" stringByAppendingString:NSUUID.UUID.UUIDString],reason,confirm);
    if(![Receipt(root,bundle,NULL)[@"status"] isEqual:@"installed"])return Failure(reason,3);
    NSMutableArray *args=[NSMutableArray array];NSString *reference=nil,*literal=nil;BOOL internal=YES;
    NSMutableDictionary *files=[NSMutableDictionary dictionary];
    for(NSUInteger i=0;i<requested.count;i++) {
        NSString *arg=requested[i],*option=[arg componentsSeparatedByString:@"="].firstObject;
        if([@[@"--intent",@"--kind",@"--subject",@"--forward-file",@"--in-reply-to"] containsObject:option])internal=NO;
        BOOL inlineValue=[arg containsString:@"="];
        NSString *value=inlineValue?[arg substringFromIndex:option.length+1]:(i+1<requested.count?requested[i+1]:nil);
        if([@[@"--reference",@"--confirm"] containsObject:option])reference=value;
        if([@[@"--message-file",@"--forward-file",@"--attachment"] containsObject:option]) {
            NSData *data=value?ZSReadData(value,32*1024*1024,NO,NULL):nil;
            if(!data)return Failure(@"message_file_unreadable",3);
            if([option isEqual:@"--attachment"]) {
                files[value]=ZSDataDigest(data);[args addObject:option];[args addObject:value];
            } else {
                NSString *text=[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
                if(!text)return Failure(@"message_file_unreadable",3);
                [args addObject:[option isEqual:@"--message-file"]?@"--message":option];
                [args addObject:[option isEqual:@"--message-file"]?text:@"__pending_forward__"];
                if([option isEqual:@"--forward-file"])literal=text;
            }
            if(!inlineValue)i++;
        } else [args addObject:arg];
    }
    if(!Text(reference)) {
        reference=[@"IN-" stringByAppendingString:NSUUID.UUID.UUIDString];
        [args addObjectsFromArray:@[@"--reference",reference]];
    }
    if(internal && ![reference hasPrefix:@"IN-"])reference=[@"IN-" stringByAppendingString:reference];
    NSString *key=ZSDataDigest([[NSString stringWithFormat:@"%@\n%@",sender,reference] dataUsingEncoding:NSUTF8StringEncoding]);
    NSString *directory=[root stringByAppendingPathComponent:@"state/messaging-pending"];
    if(!ZSPrivateDirectory(directory,YES,NULL))return Failure(@"pending_store_unavailable",3);
    NSString *path=[directory stringByAppendingPathComponent:[key stringByAppendingString:@".json"]];
    NSError *error=nil;int guard=ZSOpenLock([directory stringByAppendingPathComponent:[key stringByAppendingString:@".enqueue.guard"]],YES,&error);
    for(int retry=0;guard<0 && [error.localizedDescription isEqual:@"NATIVE_BUSY"] && retry<50;retry++) {
        usleep(10000);error=nil;
        guard=ZSOpenLock([directory stringByAppendingPathComponent:[key stringByAppendingString:@".enqueue.guard"]],YES,&error);
    }
    if(guard<0)return Failure(@"pending_store_busy",3);
    NSMutableDictionary *frozenFiles=[NSMutableDictionary dictionary];NSUInteger fileIndex=0;
    for(NSUInteger i=0;i+1<args.count;i++) {
        if(![args[i] isEqual:@"--attachment"])continue;
        NSString *source=args[i+1];
        NSString *folder=[[directory stringByAppendingPathComponent:[key stringByAppendingString:@".files"]]
                          stringByAppendingPathComponent:[NSString stringWithFormat:@"%lu",(unsigned long)fileIndex++]];
        if(!ZSPrivateDirectory(folder,YES,NULL)){close(guard);return Failure(@"pending_store_unavailable",3);}
        NSString *target=[folder stringByAppendingPathComponent:source.lastPathComponent];
        NSData *data=ZSReadData(source,32*1024*1024,NO,NULL);
        if(!data || ![ZSDataDigest(data) isEqual:files[source]]){close(guard);return Failure(@"attachment_changed",3);}
        if(Present(target)) {
            NSData *old=ZSReadData(target,32*1024*1024,YES,NULL);
            if(!old || ![ZSDataDigest(old) isEqual:files[source]]){close(guard);return Failure(@"reference_conflict",3);}
        } else {
            NSString *temporary=[folder stringByAppendingPathComponent:[@".pending-" stringByAppendingString:NSUUID.UUID.UUIDString]];
            int fd=open(temporary.fileSystemRepresentation,O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,0600);
            BOOL saved=fd>=0 && ZSWriteAll(fd,data.bytes,data.length) && !fsync(fd);
            if(fd>=0 && close(fd))saved=NO;
            if(saved)saved=rename(temporary.fileSystemRepresentation,target.fileSystemRepresentation)==0;
            unlink(temporary.fileSystemRepresentation);
            int parent=open(folder.fileSystemRepresentation,O_RDONLY|O_CLOEXEC);
            if(parent>=0){if(fsync(parent))saved=NO;close(parent);}else saved=NO;
            if(!saved){close(guard);return Failure(@"pending_store_unavailable",3);}
        }
        args[i+1]=target;frozenFiles[target]=files[source];i++;
    }
    files=frozenFiles;
    NSDictionary *intent=@{@"sender":sender,@"reference":reference,@"args":args,@"files":files,@"literal":literal?:NSNull.null};
    if([NSJSONSerialization dataWithJSONObject:intent options:0 error:NULL].length>900000){close(guard);return Failure(@"message_too_large",3);}
    NSDictionary *old=Present(path)?ZSReadObject(path,1024*1024,NULL):nil;
    if(Present(path) && (!old || ![old[@"intent"] isEqual:intent])){close(guard);return Failure(@"reference_conflict",3);}
    NSDictionary *row=old?:@{@"intent":intent,@"state":@"pending",@"reason":reason,@"created":@(NSDate.date.timeIntervalSince1970)};
    BOOL saved=old || ZSWriteObject(path,row,NULL);close(guard);
    if(!saved)return Failure(@"pending_store_unavailable",3);
    NSDictionary *output=@{@"ok":@YES,@"command":@"messaging send",@"data":@{@"reference":reference,@"state":@"pending",@"detail":reason,@"automatic_retry":@YES,@"pre_admission":@YES}};
    NSData *data=[NSJSONSerialization dataWithJSONObject:output options:0 error:NULL];
    ZSWriteAll(STDOUT_FILENO,data.bytes,data.length);ZSWriteAll(STDOUT_FILENO,"\n",1);
    return 0;
}

int ZSRunNative(NSArray<NSString *> *arguments, NSString *root, NSString *bundle) {
    NSString *role=ZSSelectMode(arguments);
#ifdef ZS_PRODUCT_LIFECYCLE
    SupervisorCommand=[role isEqual:@"mail"];
#endif
    NSArray *requested=[role isEqual:@"cli"]?[arguments subarrayWithRange:NSMakeRange(2,arguments.count-2)]:@[];
    BOOL message=requested.count>=2 && [requested[0] isEqual:@"messaging"] && [requested[1] isEqual:@"send"];
    BOOL messageRetry=NO;
    for(NSString *argument in requested)if([[argument componentsSeparatedByString:@"="].firstObject isEqual:@"--automation"])message=NO;
    if ([role isEqual:@"usage"]) return Failure(@"USAGE",2);
    if([role isEqual:@"cli"]) {
        NSArray *cli=[arguments subarrayWithRange:NSMakeRange(2,arguments.count-2)];
#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
        BOOL doctorOperation=[cli.firstObject isEqual:@"doctor"] && cli.count>1 &&
            [@[@"status",@"route",@"repair",@"add-host",@"relay"] containsObject:cli[1]];
        if(([@[@"status",@"doctor",@"check"] containsObject:cli.firstObject] && !doctorOperation)
           || ([cli.firstObject isEqual:@"update"] && [cli containsObject:@"--check"]))return InspectLocal(cli,root,bundle);
#endif
        if ([cli.firstObject isEqual:@"recover"]) {
            fprintf(stderr,"Run the authenticated external ZeroSpace installer with --recover.\n");
            return Failure(@"EXTERNAL_INSTALLER_REQUIRED",5);
        }
#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
        if ([cli.firstObject isEqual:@"uninstall"]) {int held=-1;return MaintenanceHandoff(cli,root,bundle,&held);}
#endif
    }
    NSError *error=nil;int hostLock=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.native-host.lock"],NO,&error));
    for(int retry=0;message && hostLock<0 && [error.localizedDescription isEqual:@"NATIVE_BUSY"] && retry<3;retry++) {
        messageRetry=YES;
        usleep((1U<<retry)*1000000U);error=nil;
        hostLock=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.native-host.lock"],NO,&error));
    }
    if (hostLock<0) return message && [error.localizedDescription isEqual:@"NATIVE_BUSY"]?PendingMessage(requested,root,bundle,@"native_host_busy"):Failure(error.localizedDescription?:@"NATIVE_BUSY",3);
    int result=8,operationLock=-1;
    if ([role isEqual:@"resident"]) {
#ifdef ZS_PRODUCT_LIFECYCLE
        NSDictionary *receipt=ZSValidateInstalled(root,bundle,&error);
        if (receipt) {
            int startup=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,&error));
            BOOL mayStart=startup>=0 ? !ResidentSuppressed(root) :
                ([error.localizedDescription isEqual:@"NATIVE_BUSY"] && StartPermit(root,role,receipt,&error));
            if (!mayStart) { CloseFD(&startup);CloseFD(&hostLock);return 3; }
#else
        NSDictionary *receipt=Receipt(root,bundle,&error);
        if (receipt && [@[@"prepared",@"installed"] containsObject:receipt[@"status"]]) {
            int startup=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],NO,&error));
            if(startup<0 || ResidentSuppressed(root)){CloseFD(&startup);CloseFD(&hostLock);return 3;}
#endif
            int resident=ControlFD(ZSOpenLock(ResidentLock(root),YES,&error));
            CloseFD(&startup);
            if(resident<0) {
                CloseFD(&hostLock);
#ifdef ZS_PRODUCT_LIFECYCLE
                return 3;  // KeepAlive may retry after a previous instance finishes shutting down.
#else
                return [error.localizedDescription isEqual:@"NATIVE_BUSY"]?0:3;
#endif
            }
            NSApplication *application=NSApplication.sharedApplication;
            __attribute__((objc_precise_lifetime)) ZSResident *delegate=[ResidentDelegate new];
            delegate.root=root; delegate.bundle=bundle;
#ifdef ZS_PRODUCT_LIFECYCLE
            delegate.launcherPID=getppid();
#endif
            application.delegate=delegate;
            [application setActivationPolicy:NSApplicationActivationPolicyAccessory];
            [application run]; result=0;
#ifdef ZS_PRODUCT_LIFECYCLE
            if (!delegate.recorded) result=8;
#endif
            CloseFD(&resident);
        } else result=Failure(@"HOST_PRODUCT_MISMATCH",8);
    } else {
        BOOL service=![role isEqual:@"cli"];
#ifdef ZS_PRODUCT_LIFECYCLE
        int refusedService=3;
#else
        int refusedService=0;
#endif
        NSArray *cli=service?@[]:[arguments subarrayWithRange:NSMakeRange(2,arguments.count-2)];
        NSString *mode=service?@"SH":ZSClassify(cli);
        if ([mode isEqual:@"USAGE"]) result=Failure(@"USAGE",2);
#if defined(ZS_ENTRY_FIXTURE) || defined(ZS_LEGACY_WINDOW_FIXTURE)
        else if ([mode isEqual:@"MAINTENANCE"]) result=MaintenanceHandoff(cli,root,bundle,&hostLock);
#else
        else if ([mode isEqual:@"MAINTENANCE"]) result=Failure(@"EXTERNAL_INSTALLER_REQUIRED",5);
#endif
        else if ([cli.firstObject isEqual:@"pair"] &&
                 ([cli containsObject:@"--json"] || !isatty(0) || !isatty(1) || !isatty(2))) result=Failure(@"USAGE",2);
        else {
            operationLock=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],[mode isEqual:@"EX"],&error));
            // Nothing has reached the circuit yet. Brief exclusive contention
            // may clear; the admitted CLI checks this exact reference before send.
            for(int retry=0;message && operationLock<0 && [error.localizedDescription isEqual:@"NATIVE_BUSY"] && retry<3;retry++) {
                messageRetry=YES;
                usleep((1U<<retry)*1000000U);error=nil;
                operationLock=ControlFD(ZSOpenLock([root.stringByDeletingLastPathComponent stringByAppendingPathComponent:@".ZeroSpace.install.lock"],[mode isEqual:@"EX"],&error));
            }
            if (operationLock<0) {
                if (service && [error.localizedDescription isEqual:@"NATIVE_BUSY"]) {
                    error=nil;
                    NSDictionary *receipt=ZSValidateInstalled(root,bundle,&error);
                    if (receipt && StartPermit(root,role,receipt,&error) && RunsPermitAdmission(root,bundle,role,nil,receipt,&error))
                        result=RunChild(cli,root,bundle,role,mode,receipt,&operationLock);
                    else result=Failure(error.localizedDescription?:@"NATIVE_OWNER_UNCERTAIN",refusedService);
                } else result=message && [error.localizedDescription isEqual:@"NATIVE_BUSY"]?PendingMessage(requested,root,bundle,@"installation_busy"):Failure(error.localizedDescription?:@"NATIVE_BUSY",service?refusedService:3);
            } else {
                if ([mode isEqual:@"EX"]) {
                    WriteOperationOwner(operationLock,&error);
                }
                NSDictionary *receipt=error?nil:ZSValidateInstalled(root,bundle,&error);
                if (receipt && NoPendingTransactions(root,&error) && RunsPermitAdmission(root,bundle,role,mode,receipt,&error))
                    result=RunChild(messageRetry?[@[@"__messaging_retry"] arrayByAddingObjectsFromArray:cli]:cli,root,bundle,role,mode,receipt,&operationLock);
                else {
                    // Only a product-integrity mismatch behind a verified host and no transaction in progress is answered
                    // in part, for the exact channel status queries. Every other failure and operation keeps its barrier.
                    BOOL partialJSON=NO;NSString *partialChannel=service?nil:ChannelStatusQuery(cli,&partialJSON);
                    NSError *host=nil;NSDictionary *hostReceipt=nil;
                    if(partialChannel && !receipt && [error.localizedDescription isEqual:@"HOST_PRODUCT_MISMATCH"]
                       && (hostReceipt=Receipt(root,bundle,&host)) && [hostReceipt[@"status"] isEqual:@"installed"]
                       && NoPendingTransactions(root,&host))result=PartialChannelStatus(partialChannel,partialJSON,root);
                    else result=Failure(error.localizedDescription?:@"HOST_PRODUCT_MISMATCH",service?refusedService:8);
                }
            }
        }
    }
    NSString *failure=LastFailure?:error.localizedDescription;
    NSUInteger retries=0;
    if (result && [role isEqual:@"mail"] && ![failure isEqual:@"NATIVE_BUSY"])
        retries=ServiceIncident(root,failure,NO);
    CloseFD(&operationLock);CloseFD(&hostLock);
    if (SupervisorCommand && retries>1) sleep((unsigned int)MIN(600,5U<<MIN(7,retries-1)));
    return result;
}
