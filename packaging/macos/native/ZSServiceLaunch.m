#import "ZSServiceLaunch.h"
#import "ZSRuntime.h"
#include <sys/stat.h>
#include <unistd.h>

static int Refuse(NSString *directory, NSDictionary *reason) {
    if (directory) {
        NSString *output=[directory stringByAppendingPathComponent:@"response.json"];
        if (ZSPrivateDirectory(directory,NO,NULL) && ![NSFileManager.defaultManager fileExistsAtPath:output])
            ZSWriteObject(output,reason,NULL);
    } else {
        NSData *diagnostic=[NSJSONSerialization dataWithJSONObject:reason options:0 error:NULL];
        fprintf(stderr,"%s\n",[[NSString alloc] initWithData:diagnostic encoding:NSUTF8StringEncoding].UTF8String);
    }
    return 2;
}

static int Launch(NSString *root, NSString *relative, NSArray<NSString *> *arguments, NSString *directory) {
    NSString *path=[root stringByAppendingPathComponent:relative];
    struct stat entry;
    if (lstat(path.fileSystemRepresentation,&entry) || !S_ISREG(entry.st_mode) ||
        entry.st_uid!=getuid() || (entry.st_mode & 0022) || !(entry.st_mode & 0100))
        return Refuse(directory,@{@"ok":@NO,@"error":@"native_helper_invalid"});
    NSTask *child=[NSTask new];
    child.executableURL=[NSURL fileURLWithPath:path];
    child.arguments=arguments;
    child.environment=@{@"PATH":@"/usr/bin:/bin"};
    NSError *error=nil;
    if (![child launchAndReturnError:&error]) {
        return Refuse(directory,@{@"ok":@NO,@"error":@"native_launch_failed",@"message":error.localizedDescription,
                                  @"code":@(error.code),@"domain":error.domain});
    }
    [child waitUntilExit];
    return child.terminationReason==NSTaskTerminationReasonExit ? child.terminationStatus : 128+child.terminationStatus;
}

int ZSLaunchInstalledService(NSString *root, NSString *flag, NSString *directory) {
    if (![@[@"--calendar-read",@"--calendar-request",@"--local-service-read",@"--local-service-request",
           @"--mail-body-request"] containsObject:flag]) return Refuse(directory,@{@"ok":@NO,@"error":@"invalid_request"});
    return Launch(root,@"app/libexec/zerospace-native-service",@[flag,directory],directory);
}

int ZSLaunchProductService(NSString *root, NSString *name) {
    return Launch(root,@"app/libexec/zerospace-service",@[name],nil);
}
