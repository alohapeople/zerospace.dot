#import "ZSCalendar.h"
#import "ZSServiceIO.h"
#import <Cocoa/Cocoa.h>
#import <EventKit/EventKit.h>
#include <math.h>
#include <unistd.h>

static NSDictionary *Fail(NSString *code) { return @{@"ok":@NO,@"error":code}; }
static BOOL Text(id x) { return [x isKindOfClass:NSString.class] && [x length]>0; }
static BOOL Number(id x) { return [x isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)x)!=CFBooleanGetTypeID() && isfinite([x doubleValue]); }
static NSString *Access(void) {
    switch ([EKEventStore authorizationStatusForEntityType:EKEntityTypeEvent]) {
        case EKAuthorizationStatusNotDetermined:return @"not_determined";
        case EKAuthorizationStatusRestricted:return @"restricted";
        case EKAuthorizationStatusDenied:return @"denied";
        case EKAuthorizationStatusFullAccess:return @"full_access";
        case EKAuthorizationStatusWriteOnly:return @"write_only";
        default:return @"unknown";
    }
}
static NSDictionary *Calendar(EKCalendar *c) {
    static NSString *const types[]={@"local",@"calDAV",@"exchange",@"subscription",@"birthday"};
    NSString *type=(NSUInteger)c.type<5?types[c.type]:@"unknown";
    return @{@"id":c.calendarIdentifier,@"title":c.title?:@"",@"source":c.source.title?:@"",
             @"writable":@(c.allowsContentModifications),@"type":type};
}
static NSDictionary *Event(EKEvent *e) {
    return @{@"id":e.eventIdentifier?:@"",@"calendar_id":e.calendar.calendarIdentifier,
        @"title":e.title?:@"",@"notes":e.notes?:@"",@"location":e.location?:@"",
        @"start":@(e.startDate.timeIntervalSince1970),@"end":@(e.endDate.timeIntervalSince1970),
        @"occurrence_start":@((e.occurrenceDate?:e.startDate).timeIntervalSince1970),
        @"all_day":@(e.allDay),@"timezone":e.timeZone.name?:@"",
        @"recurring":@(e.hasRecurrenceRules || e.isDetached),@"has_attendees":@(e.attendees.count>0),
        @"url":e.URL.absoluteString?:@""};
}
static NSDictionary *Execute(NSDictionary *q, EKEventStore *store) {
    NSString *op=q[@"operation"];
    if ([op isEqual:@"status"])
        return @{@"ok":@YES,@"authorization":Access()};
    NSString *access=Access();
    if (![access isEqual:@"full_access"]) return @{@"ok":@NO,@"error":@"full_access_required",@"authorization":access};
    if ([op isEqual:@"calendars"]) {
        NSMutableArray *rows=[NSMutableArray array];
        for (EKCalendar *c in [store calendarsForEntityType:EKEntityTypeEvent]) [rows addObject:Calendar(c)];
        return @{@"ok":@YES,@"calendars":rows};
    }
    NSArray *ids=q[@"calendar_ids"];
    BOOL directGet=[op isEqual:@"get"] && !ids;
    if (!directGet && (![ids isKindOfClass:NSArray.class] || !ids.count || ids.count>100)) return Fail(@"selection_required");
    NSMutableArray *calendars=[NSMutableArray array];
    for (id identifier in ids) {
        if (!Text(identifier)) return Fail(@"invalid_calendar_id");
        EKCalendar *c=[store calendarWithIdentifier:identifier];
        if (!c) return Fail(@"calendar_unavailable");
        [calendars addObject:c];
    }
    if ([op isEqual:@"list"] || [op isEqual:@"reconcile"]) {
        if (!Number(q[@"start"]) || !Number(q[@"end"]) || [q[@"end"] doubleValue]<=[q[@"start"] doubleValue]
            || [q[@"end"] doubleValue]-[q[@"start"] doubleValue]>366*86400.) return Fail(@"invalid_range");
        if ([op isEqual:@"reconcile"] && !Text(q[@"url"])) return Fail(@"invalid_request");
        NSPredicate *p=[store predicateForEventsWithStartDate:[NSDate dateWithTimeIntervalSince1970:[q[@"start"] doubleValue]]
            endDate:[NSDate dateWithTimeIntervalSince1970:[q[@"end"] doubleValue]] calendars:calendars];
        NSArray *events=[[store eventsMatchingPredicate:p] sortedArrayUsingSelector:@selector(compareStartDateWithEvent:)];
        if (events.count>10000) return Fail(@"range_too_large");
        NSMutableArray *rows=[NSMutableArray array];
        for (EKEvent *e in events) if (![op isEqual:@"reconcile"] || [e.URL.absoluteString isEqual:q[@"url"]]) [rows addObject:Event(e)];
        return @{@"ok":@YES,@"events":rows};
    }
    BOOL creating=[op isEqual:@"create"], updating=[op isEqual:@"update"], deleting=[op isEqual:@"delete"];
    EKEvent *event=nil;
    if (creating) {
        if (![ids containsObject:q[@"calendar_id"]]) return Fail(@"calendar_not_selected");
        event=[EKEvent eventWithEventStore:store]; event.calendar=[store calendarWithIdentifier:q[@"calendar_id"]];
    } else {
        if (!Text(q[@"id"])) return Fail(@"event_id_required");
        event=[store eventWithIdentifier:q[@"id"]];
        if (!event) return Fail(@"event_not_found");
        if (!directGet && ![ids containsObject:event.calendar.calendarIdentifier]) return Fail(@"calendar_not_selected");
        if (q[@"occurrence_start"]) {
            if (!Number(q[@"occurrence_start"])) return Fail(@"invalid_occurrence");
            double t=[q[@"occurrence_start"] doubleValue];
            NSPredicate *p=[store predicateForEventsWithStartDate:[NSDate dateWithTimeIntervalSince1970:t-1]
                endDate:[NSDate dateWithTimeIntervalSince1970:t+1] calendars:@[event.calendar]];
            NSMutableArray *matches=[NSMutableArray array];
            for (EKEvent *e in [store eventsMatchingPredicate:p])
                if ([e.eventIdentifier isEqual:q[@"id"]] && fabs((e.occurrenceDate?:e.startDate).timeIntervalSince1970-t)<0.5) [matches addObject:e];
            if (matches.count!=1) return Fail(@"occurrence_not_found_or_ambiguous");
            event=matches[0];
        }
        if ([op isEqual:@"get"]) return @{@"ok":@YES,@"event":Event(event)};
    }
    if (!creating && !updating && !deleting) return Fail(@"unsupported_operation");
    if (!event.calendar.allowsContentModifications) return Fail(@"calendar_read_only");
    if (event.attendees.count || event.organizer) return Fail(@"invitations_not_supported");
    BOOL recurring=event.hasRecurrenceRules || event.isDetached;
    NSString *scope=q[@"scope"];
    if (scope && ![@[@"this",@"future"] containsObject:scope]) return Fail(@"invalid_scope");
    if (recurring && (!scope || !q[@"occurrence_start"])) return Fail(@"recurrence_scope_and_occurrence_required");
    EKSpan span=[scope isEqual:@"future"]?EKSpanFutureEvents:EKSpanThisEvent;
    if (!deleting) {
        if (!Text(q[@"title"]) || !Number(q[@"start"]) || !Number(q[@"end"]) || [q[@"end"] doubleValue]<=[q[@"start"] doubleValue]
            || ![q[@"timezone"] isKindOfClass:NSString.class]
            || (!Text(q[@"timezone"]) ? creating : ![NSTimeZone timeZoneWithName:q[@"timezone"]])
            || ![q[@"all_day"] isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)q[@"all_day"])!=CFBooleanGetTypeID()
            || ![q[@"notes"] isKindOfClass:NSString.class] || ![q[@"location"] isKindOfClass:NSString.class]) return Fail(@"invalid_event");
        event.title=q[@"title"];event.notes=q[@"notes"];event.location=q[@"location"];
        event.timeZone=[NSTimeZone timeZoneWithName:q[@"timezone"]];event.allDay=[q[@"all_day"] boolValue];
        event.startDate=[NSDate dateWithTimeIntervalSince1970:[q[@"start"] doubleValue]];
        event.endDate=[NSDate dateWithTimeIntervalSince1970:[q[@"end"] doubleValue]];
        if (creating) {
            NSUUID *uuid=Text(q[@"request_id"])?[[NSUUID alloc] initWithUUIDString:q[@"request_id"]]:nil;
            if (!uuid) return Fail(@"request_id_required");
            event.URL=[NSURL URLWithString:[@"zerospace-calendar://" stringByAppendingString:uuid.UUIDString.lowercaseString]];
            event.alarms=@[]; event.recurrenceRules=@[];
            if (event.calendar.supportedEventAvailabilities & EKCalendarEventAvailabilityFree) event.availability=EKEventAvailabilityFree;
        }
    }
    NSError *error=nil;
    BOOL ok=deleting?[store removeEvent:event span:span commit:YES error:&error]:[store saveEvent:event span:span commit:YES error:&error];
    if (!ok) return @{@"ok":@NO,@"error":@"eventkit_write_failed",@"domain":error.domain?:@"unknown",@"code":@(error.code)};
    return deleting?@{@"ok":@YES,@"deleted":q[@"id"]}:@{@"ok":@YES,@"event":Event(event)};
}
static NSDictionary *RunRequest(NSDictionary *request) {
    if (!request || ![@[@"status",@"calendars",@"list",@"get",@"create",@"update",@"delete",@"reconcile"] containsObject:request[@"operation"]])
        return Fail(@"invalid_request");
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    __block NSDictionary *result=nil;
    void (^finish)(NSDictionary *)=^(NSDictionary *data){if(!result)result=data;};
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,50*NSEC_PER_SEC),dispatch_get_main_queue(),^{finish(Fail(@"native_timeout"));});
    dispatch_async(dispatch_get_main_queue(),^{
        EKEventStore *store=[EKEventStore new];
        finish(Execute(request,store));
    });
    while(!result) [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
    return result;
}
int ZSRunCalendarRequest(NSString *directory, BOOL readOnly) {
    // LaunchServices owns this process, so TCC belongs to ZeroSpace, not its CLI caller.
    // Reuse the native host's private-directory, bounded-read and atomic-write helpers.
    NSError *error=nil;
    if (!ZSPrivateDirectory(directory,NO,&error)) return 2;
    NSString *output=[directory stringByAppendingPathComponent:@"response.json"];
    if ([[NSFileManager defaultManager] fileExistsAtPath:output]) return 2;
    NSDictionary *request=ZSReadObject([directory stringByAppendingPathComponent:@"request.json"],65536,&error);
    BOOL allowed=!readOnly || [@[@"status",@"get",@"calendars",@"list",@"reconcile"] containsObject:request[@"operation"]];
    NSDictionary *result=request && allowed?RunRequest(request):Fail(@"invalid_request");
    if (!ZSWriteObject(output,result,&error)) return 2;
    return [result[@"ok"] boolValue]?0:1;
}
