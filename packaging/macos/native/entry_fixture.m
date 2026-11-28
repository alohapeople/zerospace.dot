// Isolated driver only. Never included in the production app target or source asset.
#import "ZSRuntime.h"
#import "ZSApp.h"
#import "ZSProductRuntime.h"
#import <Cocoa/Cocoa.h>
#import <Carbon/Carbon.h>
#import <Security/Security.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>

// Exercise the shipped entry routing with only its installation paths remapped.
static NSString *FixtureRoot;
#define main ZSFixtureProductMain
#define ZSRootPath() FixtureRoot
#include "main.m"
#undef ZSRootPath
#undef main

OSStatus AEDeterminePermissionToAutomateTarget(const AEAddressDesc *target, AEEventClass eventClass,
                                               AEEventID eventID, Boolean ask) {
    (void)target;(void)eventClass;(void)eventID;
    if (FixtureRoot) {
        NSString *path=[FixtureRoot stringByAppendingPathComponent:@"state/permission-calls"];
        int fd=open(path.fileSystemRepresentation,O_CREAT|O_APPEND|O_WRONLY|O_NOFOLLOW,0600);
        if(fd>=0){const char mode=ask?'A':'R';write(fd,&mode,1);close(fd);}
    }
    return errAEEventWouldRequireUserConsent;
}

static BOOL InjectWaitError=NO;
static BOOL FailExec=NO;
int ZSFixtureExecv(const char *path, char *const values[]) {
    if(FailExec){errno=EACCES;return -1;}return execv(path,values);
}
static NSString *FixtureProbePath=nil;
static NSString *FixtureErrorPath=nil;
pid_t ZSFixtureWaitpid(pid_t child, int *status, int options) {
    if (InjectWaitError && access(FixtureProbePath.fileSystemRepresentation,F_OK)==0) {
        InjectWaitError=NO;
        int marker=open(FixtureErrorPath.fileSystemRepresentation,O_WRONLY|O_CREAT|O_EXCL,0600);
        if(marker>=0)close(marker);
        errno=EIO;return -1;
    }
    return waitpid(child,status,options);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        umask(0077);
        if (argc<2) return 2; // The fixture never opens a GUI.
        NSString *first=[NSString stringWithUTF8String:argv[1]];
        BOOL reading=[@[@"--permission-read",@"--permission-request",@"--calendar-read",@"--local-service-read"] containsObject:first];
        BOOL installed=reading || [@[@"--installed-cli",@"--service",@"--resident",@"--resident-maintenance",@"--fixture-foreground"] containsObject:first];
        if (!installed && argc<4) return 2;
        NSString *bundle=installed?[[NSString stringWithUTF8String:argv[0]] stringByDeletingLastPathComponent].stringByDeletingLastPathComponent.stringByDeletingLastPathComponent:
                                   [NSString stringWithUTF8String:argv[2]];
        NSString *home=bundle.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent;
        NSString *root=installed?[home stringByAppendingPathComponent:@"Library/Application Support/ZeroSpace"]:
                                 [NSString stringWithUTF8String:argv[1]];
        if(reading) {
            if (argc!=3) return 2;
            FixtureRoot=root;
            return ZSRunAuxiliary(@(argv[2]),root,bundle,^int{return ZSFixtureProductMain(argc,argv);});
        }
        FixtureProbePath=[root stringByAppendingPathComponent:@"state/probe.json"];
        FixtureErrorPath=[root stringByAppendingPathComponent:@"state/wait-error-injected"];
        NSMutableArray *arguments=[NSMutableArray array];
        for (int i=installed?1:3;i<argc;i++) {
            NSString *argument=[NSString stringWithUTF8String:argv[i]];
            if (!argument) return 2;
            if (i==3 && [argument isEqual:@"--fixture-wait-error-once"]) { InjectWaitError=YES;continue; }
            [arguments addObject:argument];
        }
        if([arguments isEqual:@[@"--resident-maintenance"]])return ZSRequestResidentExit(root,bundle);
        if([arguments isEqual:@[@"--fixture-foreground"]])return ZSRunNative(@[],root,bundle);
        if(arguments.count==2 && [arguments[0] isEqual:@"--fixture-resident"])return ZSRunResidentFixture(root,bundle,arguments[1]);
        if([arguments isEqual:@[@"--fixture-install-controller"]])return ZSRunPreparationFixture(root,bundle);
        if([arguments isEqual:@[@"--fixture-install-controller-continuity"]])return ZSRunPreparationContinuityFixture(root,bundle);
        if([arguments isEqual:@[@"--fixture-stale-drain-timer"]])return ZSRunStaleDrainFixture(root,bundle);
        if(arguments.count==2 && [arguments[0] isEqual:@"--fixture-gui"]){
            if([arguments[1] isEqual:@"exec-failure"]){FailExec=YES;return ZSRunGUIFixture(root,bundle,@"update-handoff");}
            return ZSRunGUIFixture(root,bundle,arguments[1]);
        }
        return ZSRunNative(arguments,root,bundle);
    }
}
