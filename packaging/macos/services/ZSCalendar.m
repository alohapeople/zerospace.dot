#import "ZSCalendar.h"
#import "ZSServiceIO.h"
#import "ZSGuardedWrite.h"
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
static NSArray *Frequencies(void) { return @[@"daily",@"weekly",@"monthly",@"yearly"]; }
static NSArray *AvailabilityNames(void) { return @[@"busy",@"free",@"tentative",@"unavailable"]; }
static BOOL Integer(id n, NSInteger lo, NSInteger hi) {
    return Number(n) && [n doubleValue]==[n integerValue] && [n integerValue]>=lo && [n integerValue]<=hi;
}
static NSDictionary *Person(EKParticipant *p) {
    return @{@"name":p.name?:@"",@"address":p.URL.absoluteString?:@"",
             @"response":@(p.participantStatus),@"self":@(p.isCurrentUser)};
}
static NSString *ApplyOptions(EKEvent *e, NSDictionary *q, EKEventStore *store) {
    if (q[@"move_to"]) {
        if (!Text(q[@"move_to"]) || e.hasRecurrenceRules || e.isDetached) return @"invalid_move";
        EKCalendar *dest=[store calendarWithIdentifier:q[@"move_to"]];
        if (!dest.allowsContentModifications || ![dest.source.sourceIdentifier isEqual:e.calendar.source.sourceIdentifier])
            return @"incompatible_destination";
        e.calendar=dest;
    }
    if (q[@"url"]) {
        if (![q[@"url"] isKindOfClass:NSString.class]) return @"invalid_url";
        NSURL *url=Text(q[@"url"])?[NSURL URLWithString:q[@"url"]]:nil;
        if (Text(q[@"url"]) && (!url.host.length || ![@[@"https",@"http"] containsObject:url.scheme.lowercaseString])) return @"invalid_url";
        e.URL=url;
    }
    if (q[@"availability"]) {
        NSUInteger i=[AvailabilityNames() indexOfObject:q[@"availability"]];
        if (i==NSNotFound || !(e.calendar.supportedEventAvailabilities & (1UL<<i))) return @"unsupported_availability";
        e.availability=(EKEventAvailability)i;
    }
    if (q[@"alerts"]) {
        NSArray *values=q[@"alerts"];
        if (![values isKindOfClass:NSArray.class] || values.count>16) return @"invalid_alerts";
        NSMutableArray *alarms=[NSMutableArray array];
        for (id n in values) {
            if (!Integer(n,0,525600)) return @"invalid_alerts";
            [alarms addObject:[EKAlarm alarmWithRelativeOffset:-60*[n doubleValue]]];
        }
        e.alarms=alarms;
    }
    if (q[@"repeat"]) {
        NSDictionary *r=q[@"repeat"];
        if (![r isKindOfClass:NSDictionary.class] || (e.hasRecurrenceRules && ![q[@"scope"] isEqual:@"future"])) return @"invalid_repeat_scope";
        if (!r.count) { e.recurrenceRules=@[]; return nil; }
        for (id key in r) if (![@[@"frequency",@"interval",@"weekdays",@"count",@"until"] containsObject:key]) return @"invalid_repeat";
        NSUInteger f=[Frequencies() indexOfObject:r[@"frequency"]?:@""];
        NSNumber *interval=r[@"interval"]?:@1;
        if (f==NSNotFound || !Integer(interval,1,999) || (r[@"count"] && r[@"until"])) return @"invalid_repeat";
        EKRecurrenceEnd *end=nil;
        if (r[@"count"]) {
            if (!Integer(r[@"count"],1,99999)) return @"invalid_count";
            end=[EKRecurrenceEnd recurrenceEndWithOccurrenceCount:[r[@"count"] integerValue]];
        }
        if (r[@"until"]) {
            if (!Number(r[@"until"]) || [r[@"until"] doubleValue]<e.startDate.timeIntervalSince1970) return @"invalid_until";
            end=[EKRecurrenceEnd recurrenceEndWithEndDate:[NSDate dateWithTimeIntervalSince1970:[r[@"until"] doubleValue]]];
        }
        NSMutableArray *days=nil;
        if (r[@"weekdays"]) {
            if (f!=EKRecurrenceFrequencyWeekly || ![r[@"weekdays"] isKindOfClass:NSArray.class] || ![r[@"weekdays"] count]) return @"invalid_weekdays";
            days=[NSMutableArray array];
            for (id d in r[@"weekdays"]) {
                if (!Integer(d,1,7)) return @"invalid_weekdays";
                [days addObject:[EKRecurrenceDayOfWeek dayOfWeek:[d integerValue]]];
            }
        }
        EKRecurrenceRule *rule=[[EKRecurrenceRule alloc] initRecurrenceWithFrequency:f interval:interval.integerValue
            daysOfTheWeek:days daysOfTheMonth:nil monthsOfTheYear:nil weeksOfTheYear:nil daysOfTheYear:nil setPositions:nil end:end];
        if (!rule) return @"invalid_repeat";
        e.recurrenceRules=@[rule];
    }
    return nil;
}
static NSDictionary *Event(EKEvent *e) {
    NSMutableArray *people=[NSMutableArray array], *alerts=[NSMutableArray array], *rules=[NSMutableArray array];
    for (EKParticipant *p in e.attendees) [people addObject:Person(p)];
    for (EKAlarm *alarm in e.alarms) [alerts addObject:alarm.absoluteDate?
        @{@"at":@(alarm.absoluteDate.timeIntervalSince1970)}:@{@"minutes_before":@(-alarm.relativeOffset/60)}];
    for (EKRecurrenceRule *r in e.recurrenceRules) {
        NSMutableArray *days=[NSMutableArray array];
        for (EKRecurrenceDayOfWeek *d in r.daysOfTheWeek) [days addObject:@{@"day":@(d.dayOfTheWeek),@"week":@(d.weekNumber)}];
        [rules addObject:@{@"frequency":Frequencies()[r.frequency],@"interval":@(r.interval),@"weekdays":days,
            @"month_days":r.daysOfTheMonth?:@[],@"months":r.monthsOfTheYear?:@[],@"positions":r.setPositions?:@[],
            @"year_days":r.daysOfTheYear?:@[],@"weeks":r.weeksOfTheYear?:@[],
            @"count":@(r.recurrenceEnd.occurrenceCount),@"until":r.recurrenceEnd.endDate?@(r.recurrenceEnd.endDate.timeIntervalSince1970):NSNull.null}];
    }
    return @{@"participants":people,@"organizer":e.organizer?Person(e.organizer):NSNull.null,
        @"alerts":alerts,@"rules":rules,@"cancelled":@(e.status==EKEventStatusCanceled),
        @"availability":(NSUInteger)e.availability<4?AvailabilityNames()[e.availability]:@"unknown",
        @"id":e.eventIdentifier?:@"",@"calendar_id":e.calendar.calendarIdentifier,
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
        return @{@"ok":@YES,@"calendars":rows,@"calendar_fields":@2,@"mac_write_protocol":@1};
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
                if ([e.eventIdentifier isEqual:q[@"id"]] && (e.occurrenceDate?:e.startDate).timeIntervalSince1970==t) [matches addObject:e];
            if (matches.count!=1) return Fail(matches.count?@"occurrence_ambiguous":@"occurrence_not_found");
            event=matches[0];
        }
        if ([op isEqual:@"get"]) return @{@"ok":@YES,@"event":Event(event)};
    }
    if (!creating && !updating && !deleting) return Fail(@"unsupported_operation");
    if (!creating) {
        if (![event refresh] || ![ids containsObject:event.calendar.calendarIdentifier] ||
            ![event.eventIdentifier isEqual:q[@"id"]]) return Fail(@"event_changed");
        if (q[@"occurrence_start"] && (event.occurrenceDate?:event.startDate).timeIntervalSince1970!=[q[@"occurrence_start"] doubleValue])
            return Fail(@"event_changed");
    }
    if (!event.calendar.allowsContentModifications) return Fail(@"calendar_read_only");
    if (event.attendees.count || event.organizer) return Fail(@"invitations_not_supported");
    BOOL recurring=event.hasRecurrenceRules || event.isDetached;
    NSString *scope=q[@"scope"];
    if (scope && (!recurring || ![@[@"this",@"future"] containsObject:scope])) return Fail(@"invalid_scope");
    if (recurring && (!scope || !q[@"occurrence_start"])) return Fail(@"recurrence_scope_and_occurrence_required");
    EKSpan span=[scope isEqual:@"future"]?EKSpanFutureEvents:EKSpanThisEvent;
    if (!deleting) {
        NSArray *basic=@[@"start",@"end",@"all_day",@"timezone",@"title",@"notes",@"location"];
        if (creating) {
            for (NSString *k in basic) if (!q[k]) return Fail(@"invalid_event");
        } else {
            NSDictionary *expected=q[@"expected"], *current=Event(event);
            NSMutableSet *needed=[NSMutableSet set];
            for (NSString *k in [basic arrayByAddingObjectsFromArray:@[@"alerts",@"repeat",@"availability",@"url",@"move_to"]])
                if (q[k]) [needed addObject:([k isEqual:@"repeat"]?@"rules":[k isEqual:@"move_to"]?@"calendar_id":k)];
            if (q[@"start"] || q[@"end"] || q[@"all_day"] || q[@"timezone"])
                [needed addObjectsFromArray:@[@"start",@"end",@"all_day",@"timezone"]];
            if (!needed.count || ![expected isKindOfClass:NSDictionary.class] ||
                ![needed isEqual:[NSSet setWithArray:expected.allKeys]]) return Fail(@"event_precondition_required");
            for (NSString *k in needed) if (![expected[k] isEqual:current[k]]) return Fail(@"event_changed");
        }
        if ((q[@"title"] && !Text(q[@"title"])) ||
            (q[@"start"] && !Number(q[@"start"])) || (q[@"end"] && !Number(q[@"end"])) ||
            (q[@"timezone"] && (![q[@"timezone"] isKindOfClass:NSString.class] ||
                (Text(q[@"timezone"])?![NSTimeZone timeZoneWithName:q[@"timezone"]]:creating))) ||
            (q[@"all_day"] && (![q[@"all_day"] isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)q[@"all_day"])!=CFBooleanGetTypeID())) ||
            (q[@"notes"] && ![q[@"notes"] isKindOfClass:NSString.class]) ||
            (q[@"location"] && ![q[@"location"] isKindOfClass:NSString.class])) return Fail(@"invalid_event");
        if (q[@"title"]) event.title=q[@"title"];
        if (q[@"notes"]) event.notes=q[@"notes"];
        if (q[@"location"]) event.location=q[@"location"];
        if (q[@"timezone"]) event.timeZone=[NSTimeZone timeZoneWithName:q[@"timezone"]];
        if (q[@"all_day"]) event.allDay=[q[@"all_day"] boolValue];
        if (q[@"start"]) event.startDate=[NSDate dateWithTimeIntervalSince1970:[q[@"start"] doubleValue]];
        if (q[@"end"]) event.endDate=[NSDate dateWithTimeIntervalSince1970:[q[@"end"] doubleValue]];
        if ([event.startDate compare:event.endDate]!=NSOrderedAscending) return Fail(@"invalid_event");
        NSString *problem=ApplyOptions(event,q,store);
        if (problem) return Fail(problem);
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
    NSData *packet=ZSReadData([directory stringByAppendingPathComponent:@"request.json"],65536,YES,&error);
    id decoded=packet?[NSJSONSerialization JSONObjectWithData:packet options:0 error:&error]:nil;
    NSDictionary *request=[decoded isKindOfClass:NSDictionary.class]?decoded:nil;
    BOOL allowed=!readOnly || [@[@"status",@"get",@"calendars",@"list",@"reconcile"] containsObject:request[@"operation"]];
    NSDictionary *result=request && allowed?ZSGuardedWrite(request,@"calendar",packet,^NSDictionary *{return RunRequest(request);}):Fail(@"invalid_request");
    if (!ZSWriteObject(output,result,&error)) return 2;
    return [result[@"ok"] boolValue]?0:1;
}
