#import "ZSPermission.h"
#import "ZSRuntime.h"
#import "ZSServiceLaunch.h"
#include <sys/stat.h>
#include <signal.h>
#include <unistd.h>
#include <string.h>

extern int ZSLicenseMain(int argc, const char *argv[]);


int main(int argc, const char *argv[]) {
    @autoreleasepool {
        umask(0077);
        if (argc >= 2 && strcmp(argv[1], "--license-runtime") == 0) return ZSLicenseMain(argc, argv);

        if (argc != 3) return 2;
        NSString *flag = [NSString stringWithUTF8String:argv[1]];
        NSString *argument = [NSString stringWithUTF8String:argv[2]];
        if (!flag || !argument) return 2;
        if ([flag isEqual:@"--service"]) return ZSLaunchProductService(ZSRootPath(),argument);
        if (!argument.isAbsolutePath) return 2;
        if ([flag isEqual:@"--permission-read"]) {
            signal(SIGALRM,SIG_DFL);
            alarm(10);
            return ZSRunPermissionRequest(argument,YES);
        }
        if ([flag isEqual:@"--permission-request"]) return ZSRunPermissionRequest(argument,NO);
        return ZSLaunchInstalledService(ZSRootPath(),flag,argument);
    }
}
