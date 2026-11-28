#import "ZSApp.h"
#import "ZSProductRuntime.h"
#include <sys/stat.h>
#include <unistd.h>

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
        if ([arguments.firstObject isEqual:@"--installed-cli"]) return ZSRunNative(arguments,root,bundle);
        if (arguments.count != 1 || ![@[@"resident",@"mail",@"imessage",@"whatsapp_bridge"] containsObject:arguments[0]]) return 2;
        NSDictionary *parent=ZSProcessIdentity(getppid());
        NSString *expected=[bundle stringByAppendingPathComponent:@"Contents/MacOS/ZeroSpace"];
        if (![parent[@"executable"] isEqual:expected] || ![parent[@"uid"] isEqual:@(getuid())]) return 5;
        if ([arguments[0] isEqual:@"resident"]) return ZSRunNative(@[@"--resident"],root,bundle);
        return ZSRunNative(@[@"--service",arguments[0]],root,bundle);
    }
}
