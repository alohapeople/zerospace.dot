#import "ZSPermission.h"
#import "ZSRuntime.h"
#import <Cocoa/Cocoa.h>
#import <Carbon/Carbon.h>
#import <Contacts/Contacts.h>
#import <EventKit/EventKit.h>
#include <unistd.h>

// Closed targets; each row is {permission,state,requested,detail}. state is one of
// granted, not_determined, denied, restricted, unknown. A status query never prompts and never launches an app.
static NSArray<NSString *> *Targets(void) { return @[@"messages",@"mail",@"notes",@"calendar",@"contacts",@"reminders"]; }
static NSString *AutomationBundle(NSString *target) {
    if ([target isEqual:@"messages"]) return @"com.apple.MobileSMS";
    if ([target isEqual:@"mail"]) return @"com.apple.mail";
    if ([target isEqual:@"notes"]) return @"com.apple.Notes";
    return nil;
}
static NSDictionary *Row(NSString *target, NSString *state, BOOL requested, NSString *detail) {
    return @{@"permission":target,@"state":state,@"requested":@(requested),@"detail":detail};
}
static void Spin(BOOL (^done)(void), NSTimeInterval seconds) {
    NSDate *deadline=[NSDate dateWithTimeIntervalSinceNow:seconds];
    while (!done() && [deadline timeIntervalSinceNow]>0) [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
}

static NSDictionary *Automation(NSString *target, BOOL ask) {
    NSString *bundle=AutomationBundle(target);
    NSData *name=[bundle dataUsingEncoding:NSUTF8StringEncoding];
    AEAddressDesc address={typeNull,NULL};
    OSStatus status=AECreateDesc(typeApplicationBundleID,name.bytes,name.length,&address);
    if (status==noErr) status=AEDeterminePermissionToAutomateTarget(&address,typeWildCard,typeWildCard,ask);
    AEDisposeDesc(&address);
    if (status==noErr) return Row(target,@"granted",ask,@"ok");
    if (status==errAEEventWouldRequireUserConsent) return Row(target,@"not_determined",ask,@"user_consent_required");
    if (status==errAEEventNotPermitted) return Row(target,@"denied",ask,@"denied_by_user");
    if (status==procNotFound) return Row(target,@"unknown",NO,@"target_not_running");
    return Row(target,@"unknown",NO,[NSString stringWithFormat:@"osstatus_%d",(int)status]);
}
static BOOL Running(NSString *bundle) { return [NSRunningApplication runningApplicationsWithBundleIdentifier:bundle].count>0; }
static NSDictionary *AutomationRow(NSString *target, BOOL request) {
    NSDictionary *current=Automation(target,NO);
    BOOL needsConsent=[current[@"state"] isEqual:@"not_determined"];
    BOOL notRunning=[current[@"detail"] isEqual:@"target_not_running"];
    // Denied, restricted or granted rows are never prompted again. A not running target cannot be queried:
    // only an explicit request may start it hidden; a status never launches an app.
    if (!request || (!needsConsent && !notRunning)) return current;
    NSString *bundle=AutomationBundle(target);
    if (!Running(bundle)) {
        NSURL *url=[NSWorkspace.sharedWorkspace URLForApplicationWithBundleIdentifier:bundle];
        if (!url) return Row(target,@"unknown",NO,@"target_not_installed");
        NSWorkspaceOpenConfiguration *configuration=[NSWorkspaceOpenConfiguration configuration];
        configuration.activates=NO;configuration.hides=YES;
        __block BOOL launched=NO;
        [NSWorkspace.sharedWorkspace openApplicationAtURL:url configuration:configuration completionHandler:^(NSRunningApplication *app,NSError *error){
            (void)app;(void)error;launched=YES;}];
        Spin(^BOOL{return launched && Running(bundle);},15);
        if (!Running(bundle)) return Row(target,@"unknown",NO,@"target_not_running");
        current=Automation(target,NO);
        if (![current[@"state"] isEqual:@"not_determined"]) return current;
    }
    [NSApp activateIgnoringOtherApps:YES];
    return Automation(target,YES);
}

static NSDictionary *FromEventKit(NSString *target, EKAuthorizationStatus status, BOOL requested) {
    switch (status) {
        case EKAuthorizationStatusFullAccess: return Row(target,@"granted",requested,@"ok");
        case EKAuthorizationStatusNotDetermined: return Row(target,@"not_determined",requested,@"user_consent_required");
        case EKAuthorizationStatusRestricted: return Row(target,@"restricted",requested,@"restricted_by_policy");
        case EKAuthorizationStatusDenied: return Row(target,@"denied",requested,@"denied_by_user");
        case EKAuthorizationStatusWriteOnly: return Row(target,@"denied",requested,@"write_only");
        default: return Row(target,@"unknown",requested,@"unsupported_status");
    }
}
static NSDictionary *EventKitRow(NSString *target, EKEntityType type, BOOL request) {
    EKAuthorizationStatus status=[EKEventStore authorizationStatusForEntityType:type];
    if (!request || status!=EKAuthorizationStatusNotDetermined) return FromEventKit(target,status,NO);
    [NSApp activateIgnoringOtherApps:YES];
    __block BOOL finished=NO;
    EKEventStore *store=[EKEventStore new];
    void (^completion)(BOOL,NSError *)=^(BOOL granted,NSError *error){(void)granted;(void)error;finished=YES;};
    if (type==EKEntityTypeEvent) [store requestFullAccessToEventsWithCompletion:completion];
    else [store requestFullAccessToRemindersWithCompletion:completion];
    Spin(^BOOL{return finished;},100);
    if (!finished) return Row(target,@"unknown",YES,@"native_timeout");
    return FromEventKit(target,[EKEventStore authorizationStatusForEntityType:type],YES);
}

static NSDictionary *FromContacts(CNAuthorizationStatus status, BOOL requested) {
    switch (status) {
        case CNAuthorizationStatusAuthorized: return Row(@"contacts",@"granted",requested,@"ok");
        case CNAuthorizationStatusNotDetermined: return Row(@"contacts",@"not_determined",requested,@"user_consent_required");
        case CNAuthorizationStatusRestricted: return Row(@"contacts",@"restricted",requested,@"restricted_by_policy");
        case CNAuthorizationStatusDenied: return Row(@"contacts",@"denied",requested,@"denied_by_user");
        default: return Row(@"contacts",@"unknown",requested,@"unsupported_status");
    }
}
static NSDictionary *ContactsRow(BOOL request) {
    CNAuthorizationStatus status=[CNContactStore authorizationStatusForEntityType:CNEntityTypeContacts];
    if (!request || status!=CNAuthorizationStatusNotDetermined) return FromContacts(status,NO);
    [NSApp activateIgnoringOtherApps:YES];
    __block BOOL finished=NO;
    [[CNContactStore new] requestAccessForEntityType:CNEntityTypeContacts completionHandler:^(BOOL granted,NSError *error){
        (void)granted;(void)error;finished=YES;}];
    Spin(^BOOL{return finished;},100);
    if (!finished) return Row(@"contacts",@"unknown",YES,@"native_timeout");
    return FromContacts([CNContactStore authorizationStatusForEntityType:CNEntityTypeContacts],YES);
}

static NSDictionary *RowFor(NSString *target, BOOL request) {
    if (AutomationBundle(target)) return AutomationRow(target,request);
    if ([target isEqual:@"calendar"]) return EventKitRow(target,EKEntityTypeEvent,request);
    if ([target isEqual:@"reminders"]) return EventKitRow(target,EKEntityTypeReminder,request);
    return ContactsRow(request);
}
static NSDictionary *Run(NSDictionary *request) {
    NSString *operation=request[@"operation"];
    NSArray *targets=request[@"targets"];
    BOOL ask=[operation isEqual:@"request"];
    if (!([operation isEqual:@"status"] || ask) || ![targets isKindOfClass:NSArray.class] || !targets.count
        || (ask && targets.count!=1)) return @{@"ok":@NO,@"error":@"invalid_request"};
    NSMutableArray *rows=[NSMutableArray array];
    if ([NSSet setWithArray:targets].count != targets.count) return @{@"ok":@NO,@"error":@"invalid_request"};
    for (id target in targets) {
        if (![target isKindOfClass:NSString.class] || ![Targets() containsObject:target])
            return @{@"ok":@NO,@"error":@"invalid_request"};
    }
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    for (NSString *target in targets) [rows addObject:RowFor(target,ask)];
    return @{@"ok":@YES,@"permissions":rows};
}

int ZSRunPermissionRequest(NSString *directory, BOOL readOnly) {
    // LaunchServices owns this process, so TCC attributes every row to ZeroSpace, not to the CLI caller.
    NSError *error=nil;
    if (!ZSPrivateDirectory(directory,NO,&error)) return 2;
    NSString *output=[directory stringByAppendingPathComponent:@"response.json"];
    if ([[NSFileManager defaultManager] fileExistsAtPath:output]) return 2;
    NSDictionary *request=ZSReadObject([directory stringByAppendingPathComponent:@"request.json"],65536,&error);
    NSDictionary *result=request && (!readOnly || [request[@"operation"] isEqual:@"status"])?Run(request):@{@"ok":@NO,@"error":@"invalid_request"};
    if (!ZSWriteObject(output,result,&error)) return 2;
    return [result[@"ok"] boolValue]?0:1;
}
