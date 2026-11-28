#import "ZSCalendar.h"
#import "ZSLocalServices.h"
#import "ZSServiceIO.h"
#import "lifecycle/ZSApp.h"
#import "lifecycle/ZSProductRuntime.h"
#include <sys/stat.h>

int ZSRunMailBodyRequest(NSString *directory, NSString *root);
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        umask(0077);
        if (argc != 3) return 2;
        NSString *flag=[NSString stringWithUTF8String:argv[1]], *directory=[NSString stringWithUTF8String:argv[2]];
        if (![directory isAbsolutePath]) return 2;
        NSString *root=ZSRootPath();
        return ZSRunAuxiliary(directory,root,ZSBundlePath(),^int{
            if ([flag isEqual:@"--calendar-read"]) return ZSRunCalendarRequest(directory,YES);
            if ([flag isEqual:@"--calendar-request"]) return ZSRunCalendarRequest(directory,NO);
            if ([flag isEqual:@"--local-service-read"]) return ZSRunLocalServiceRequest(directory,YES);
            if ([flag isEqual:@"--local-service-request"]) return ZSRunLocalServiceRequest(directory,NO);
            if ([flag isEqual:@"--mail-body-request"]) return ZSRunMailBodyRequest(directory,root);
            return 2;
        });
    }
}
