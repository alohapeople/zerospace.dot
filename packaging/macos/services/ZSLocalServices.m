// Small adapters over Apple APIs. Calendar keeps its existing implementation.
#import "ZSLocalServices.h"
#import "ZSServiceIO.h"
#import "ZSGuardedWrite.h"
#import <Cocoa/Cocoa.h>
#import <Contacts/Contacts.h>
#import <EventKit/EventKit.h>
#import <OSAKit/OSAKit.h>
#import <Carbon/Carbon.h>
#import <CommonCrypto/CommonDigest.h>
#include <unistd.h>

static NSDictionary *Fail(NSString *code) { return @{@"ok":@NO,@"error":code}; }
static BOOL Text(id x) { return [x isKindOfClass:NSString.class] && [x length]>0 && [x length]<=4096; }
static BOOL IDs(id x) {
    if (![x isKindOfClass:NSArray.class] || ![x count] || [x count]>100) return NO;
    for (id value in x) if (!Text(value)) return NO;
    return YES;
}
static NSData *IconPhoto(NSString *icon) {
    if (!Text(icon) || [icon rangeOfComposedCharacterSequenceAtIndex:0].length!=icon.length) return nil;
    NSBitmapImageRep *bitmap=[[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
        pixelsWide:192 pixelsHigh:192 bitsPerSample:8 samplesPerPixel:4 hasAlpha:YES
        isPlanar:NO colorSpaceName:NSDeviceRGBColorSpace bytesPerRow:0 bitsPerPixel:0];
    NSGraphicsContext *context=[NSGraphicsContext graphicsContextWithBitmapImageRep:bitmap];
    if (!context) return nil;
    [NSGraphicsContext saveGraphicsState];
    [NSGraphicsContext setCurrentContext:context];
    [[NSColor whiteColor] setFill];
    NSRectFill(NSMakeRect(0,0,192,192));
    NSDictionary *attrs=@{NSFontAttributeName:[NSFont systemFontOfSize:144]};
    NSSize size=[icon sizeWithAttributes:attrs];
    [icon drawAtPoint:NSMakePoint((192-size.width)/2,(192-size.height)/2) withAttributes:attrs];
    [NSGraphicsContext restoreGraphicsState];
    return [bitmap representationUsingType:NSBitmapImageFileTypeJPEG properties:@{}];
}
static NSString *PhotoRevision(CNContact *c) {
    if (![c isKeyAvailable:CNContactImageDataKey] || !c.imageData.length) return @"";
    unsigned char bytes[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(c.imageData.bytes,(CC_LONG)c.imageData.length,bytes);
    return [[NSData dataWithBytes:bytes length:sizeof(bytes)] base64EncodedStringWithOptions:0];
}
static NSArray *ContactKeys(void) {
    return @[CNContactIdentifierKey,CNContactGivenNameKey,CNContactFamilyNameKey,CNContactOrganizationNameKey,CNContactEmailAddressesKey,CNContactPhoneNumbersKey];
}
static NSDictionary *Contact(CNContact *c, NSString *container) {
    NSMutableArray *emails=[NSMutableArray array], *phones=[NSMutableArray array];
    for (CNLabeledValue *v in c.emailAddresses) [emails addObject:@{@"label":v.label?:@"",@"value":v.value?:@""}];
    for (CNLabeledValue<CNPhoneNumber *> *v in c.phoneNumbers) [phones addObject:@{@"label":v.label?:@"",@"value":v.value.stringValue?:@""}];
    NSMutableDictionary *result=[@{@"id":c.identifier,@"container_id":container,@"given_name":c.givenName,@"family_name":c.familyName,
             @"organization":c.organizationName,@"emails":emails,@"phones":phones} mutableCopy];
    if ([c isKeyAvailable:CNContactImageDataKey]) result[@"photo"]=PhotoRevision(c);
    return result;
}
static BOOL ContactMatches(NSDictionary *row, NSString *query) {
    if (!query.length) return YES;
    NSString *name=[NSString stringWithFormat:@"%@ %@ %@",row[@"given_name"],row[@"family_name"],row[@"organization"]];
    if ([name rangeOfString:query options:NSCaseInsensitiveSearch].location!=NSNotFound) return YES;
    for (NSString *key in @[@"emails",@"phones"]) {
        for (NSDictionary *entry in row[key]) {
            if ([entry[@"value"] rangeOfString:query options:NSCaseInsensitiveSearch].location!=NSNotFound ||
                [entry[@"label"] rangeOfString:query options:NSCaseInsensitiveSearch].location!=NSNotFound) return YES;
        }
    }
    return NO;
}
static NSDictionary *ApplyContactFields(NSDictionary *q, CNMutableContact *edited, NSString *targetContainer) {
    NSDictionary *fields=q[@"fields"]?:@{};
    NSString *op=q[@"operation"];
        NSSet *keys=[NSSet setWithArray:@[@"given_name",@"family_name",@"organization",@"emails",@"phones",@"photo"]];
        NSDictionary *patch=q[@"member_patch"];
        if ([op isEqual:@"update"]) {
            NSDictionary *before=q[@"expected"], *now=Contact(edited,targetContainer);
            if (patch) {
                if (fields.count || before || ![patch isKindOfClass:NSDictionary.class] || patch.count!=4 ||
                    ![@[@"phones",@"emails"] containsObject:patch[@"field"]] || !Text(patch[@"value"]) ||
                    ![patch[@"label"] isKindOfClass:NSString.class] ||
                    ![@[@"add",@"remove"] containsObject:patch[@"operation"]]) return Fail(@"invalid_contact_patch");
                BOOL phone=[patch[@"field"] isEqual:@"phones"];
                NSMutableArray *values=[(phone?(NSArray *)edited.phoneNumbers:(NSArray *)edited.emailAddresses) mutableCopy];
                NSMutableIndexSet *matches=[NSMutableIndexSet indexSet]; BOOL existing=NO;
                for (NSUInteger i=0;i<values.count;i++) {
                    CNLabeledValue *entry=values[i];
                    NSString *v=phone?[(CNPhoneNumber *)entry.value stringValue]:entry.value;
                    if ([v isEqual:patch[@"value"]]) {existing=YES;if ([(entry.label?:@"") isEqual:patch[@"label"]]) [matches addIndex:i];}
                }
                if ([patch[@"operation"] isEqual:@"add"]) {
                    if (existing) return @{@"ok":@YES,@"item":now,@"unchanged":@YES};
                    if (values.count>=50) return Fail(@"invalid_field");
                    id v=phone?(id)[CNPhoneNumber phoneNumberWithStringValue:patch[@"value"]]:patch[@"value"];
                    [values addObject:[CNLabeledValue labeledValueWithLabel:patch[@"label"] value:v]];
                } else {
                    if (matches.count!=1) return Fail(@"contact_changed");
                    [values removeObjectsAtIndexes:matches];
                }
                if (phone) edited.phoneNumbers=values; else edited.emailAddresses=values;
            } else {
                if (!fields.count || ![before isKindOfClass:NSDictionary.class] ||
                    ![[NSSet setWithArray:before.allKeys] isEqual:[NSSet setWithArray:fields.allKeys]]) return Fail(@"contact_precondition_required");
                for (NSString *key in fields) if (![now[key] isEqual:before[key]]) return Fail(@"contact_changed");
            }
        }
        for (NSString *key in fields) if (![keys containsObject:key]) return Fail(@"unsupported_field");
        for (NSString *key in @[@"given_name",@"family_name",@"organization"]) if (fields[key] && (![fields[key] isKindOfClass:NSString.class] || [fields[key] length]>1000)) return Fail(@"invalid_field");
        if (fields[@"photo"]) {
            NSString *encoded=fields[@"photo"];
            if (![encoded isKindOfClass:NSString.class]) return Fail(@"invalid_photo");
            NSData *data=[encoded hasPrefix:@"icon:"] ? IconPhoto([encoded substringFromIndex:5])
                : [[NSData alloc] initWithBase64EncodedString:encoded options:0];
            NSBitmapImageRep *bitmap=data.length?[NSBitmapImageRep imageRepWithData:data]:nil;
            if (!bitmap || bitmap.pixelsWide<1 || bitmap.pixelsHigh<1) return Fail(@"invalid_photo");
            edited.imageData=data;
        }
        if (fields[@"given_name"]) edited.givenName=fields[@"given_name"];
        if (fields[@"family_name"]) edited.familyName=fields[@"family_name"];
        if (fields[@"organization"]) edited.organizationName=fields[@"organization"];
        for (NSString *key in @[@"emails",@"phones"]) if (fields[key]) {
            if (![fields[key] isKindOfClass:NSArray.class] || [fields[key] count]>50) return Fail(@"invalid_field");
            NSMutableArray *values=[NSMutableArray array];
            NSMutableArray *old=[([key isEqual:@"phones"]?(NSArray *)edited.phoneNumbers:(NSArray *)edited.emailAddresses) mutableCopy];
            for (id value in fields[key]) {
                if (![value isKindOfClass:NSDictionary.class] || !Text(value[@"value"]) || ![value[@"label"] isKindOfClass:NSString.class]) return Fail(@"invalid_field");
                id data=[key isEqual:@"phones"]?[CNPhoneNumber phoneNumberWithStringValue:value[@"value"]]:value[@"value"];
                CNLabeledValue *kept=nil;
                for (CNLabeledValue *entry in old) {
                    NSString *v=[key isEqual:@"phones"]?[(CNPhoneNumber *)entry.value stringValue]:entry.value;
                    if ([v isEqual:value[@"value"]] && [(entry.label?:@"") isEqual:value[@"label"]]) {kept=entry;break;}
                }
                [values addObject:kept?:[CNLabeledValue labeledValueWithLabel:value[@"label"] value:data]];
                if (kept) [old removeObjectIdenticalTo:kept];
            }
            if ([key isEqual:@"emails"]) edited.emailAddresses=values; else edited.phoneNumbers=values;
        }
        if (!edited.givenName.length && !edited.familyName.length && !edited.organizationName.length) return Fail(@"name_required");
    return nil;
}
static NSDictionary *Contacts(NSDictionary *q) {
    if ([CNContactStore authorizationStatusForEntityType:CNEntityTypeContacts]!=CNAuthorizationStatusAuthorized) return Fail(@"contacts_access_required");
    CNContactStore *store=[CNContactStore new]; NSError *error=nil;
    NSArray<CNContainer *> *containers=[store containersMatchingPredicate:nil error:&error];
    if (!containers) return Fail(@"contacts_read_failed");
    if ([q[@"operation"] isEqual:@"containers"]) {
        NSMutableArray *rows=[NSMutableArray array];
        // Contacts exposes no per-container writability flag; a save may be rejected by its provider.
        for (CNContainer *c in containers) [rows addObject:@{@"id":c.identifier,@"title":c.name?:@"",@"source":c.name?:@"",@"writable":NSNull.null}];
        return @{@"ok":@YES,@"containers":rows,@"mac_write_protocol":@1,@"system_default":store.defaultContainerIdentifier?:@""};
    }
    NSArray *selected=q[@"container_ids"];
    if (!IDs(selected)) return Fail(@"selection_required");
    NSSet *available=[NSSet setWithArray:[containers valueForKey:@"identifier"]];
    for (NSString *identifier in selected) if (![available containsObject:identifier]) return Fail(@"container_unavailable");
    NSString *op=q[@"operation"], *query=q[@"query"]?:@"";
    CNContact *target=nil; NSString *targetContainer=nil; NSMutableArray *rows=[NSMutableArray array];
    if (![op isEqual:@"create"]) {
        for (NSString *identifier in selected) {
            CNContactFetchRequest *fetch=[[CNContactFetchRequest alloc] initWithKeysToFetch:ContactKeys()];
            fetch.unifyResults=NO; fetch.predicate=[CNContact predicateForContactsInContainerWithIdentifier:identifier];
            __block BOOL tooMany=NO;
            BOOL ok=[store enumerateContactsWithFetchRequest:fetch error:&error usingBlock:^(CNContact *c, BOOL *stop) {
                NSDictionary *row=Contact(c,identifier);
                if ([op isEqual:@"list"] && ContactMatches(row,query)) [rows addObject:row];
                else if (![op isEqual:@"list"] && [c.identifier isEqual:q[@"id"]]) [rows addObject:row];
                if (rows.count>1000) {tooMany=YES;*stop=YES;}
            }];
            if (!ok) return Fail(@"contacts_read_failed");
            if (tooMany) return Fail(@"query_too_broad");
        }
        if ([op isEqual:@"list"]) return @{@"ok":@YES,@"items":rows};
        if (rows.count!=1) return Fail(rows.count?@"ambiguous_item":@"item_not_found");
        targetContainer=rows[0][@"container_id"];
        // Fetch the exact non-unified record again for mutation; never merge linked cards.
        CNContactFetchRequest *fetch=[[CNContactFetchRequest alloc] initWithKeysToFetch:[ContactKeys() arrayByAddingObject:CNContactImageDataKey]];
        fetch.unifyResults=NO;fetch.predicate=[CNContact predicateForContactsInContainerWithIdentifier:targetContainer];
        __block CNContact *found=nil;
        if (![store enumerateContactsWithFetchRequest:fetch error:&error usingBlock:^(CNContact *c,BOOL *stop){if ([c.identifier isEqual:q[@"id"]]) {found=c;*stop=YES;}}]) return Fail(@"contacts_read_failed");
        target=found;if (!target) return Fail(@"item_not_found");
        if ([op isEqual:@"get"]) return @{@"ok":@YES,@"item":Contact(target,targetContainer)};
    }
    CNMutableContact *edited=target?[target mutableCopy]:[CNMutableContact new];
    CNSaveRequest *save=[CNSaveRequest new];
    if ([op isEqual:@"delete"]) [save deleteContact:edited];
    else if ([op isEqual:@"create"] || [op isEqual:@"update"]) {
        NSDictionary *checked=ApplyContactFields(q,edited,targetContainer);
        if (checked) return checked;
        if ([op isEqual:@"create"]) {
            if (![selected containsObject:q[@"container_id"]]) return Fail(@"container_not_selected");
            targetContainer=q[@"container_id"];[save addContact:edited toContainerWithIdentifier:targetContainer];
        } else [save updateContact:edited];
    } else return Fail(@"unsupported_operation");
    if (![store executeSaveRequest:save error:&error]) return Fail(@"contacts_write_failed");
    return [op isEqual:@"delete"]?@{@"ok":@YES,@"deleted":q[@"id"]}:@{@"ok":@YES,@"item":Contact(edited,targetContainer)};
}

static NSString *ISO(NSDate *date) { return date?[[NSISO8601DateFormatter new] stringFromDate:date]:@""; }
static NSDictionary *Reminder(EKReminder *r) {
    NSDateComponents *due=r.dueDateComponents;
    return @{@"id":r.calendarItemIdentifier,@"container_id":r.calendar.calendarIdentifier,@"title":r.title?:@"",@"body":r.notes?:@"",
        @"completed":@(r.completed),@"priority":@(r.priority),@"due":due?ISO([NSCalendar.currentCalendar dateFromComponents:due]):@"",
        @"recurring":@(r.recurrenceRules.count>0)};
}
static NSDictionary *Reminders(NSDictionary *q) {
    if ([EKEventStore authorizationStatusForEntityType:EKEntityTypeReminder]!=EKAuthorizationStatusFullAccess) return Fail(@"reminders_access_required");
    EKEventStore *store=[EKEventStore new];
    if ([q[@"operation"] isEqual:@"containers"]) {
        NSMutableArray *rows=[NSMutableArray array];
        for (EKCalendar *c in [store calendarsForEntityType:EKEntityTypeReminder]) [rows addObject:@{@"id":c.calendarIdentifier,@"title":c.title?:@"",@"source":c.source.title?:@"",@"writable":@(c.allowsContentModifications)}];
        return @{@"ok":@YES,@"containers":rows,@"mac_write_protocol":@1,@"system_default":store.defaultCalendarForNewReminders.calendarIdentifier?:@""};
    }
    BOOL directGet=[q[@"operation"] isEqual:@"get"] && !q[@"container_ids"];
    if (!directGet && !IDs(q[@"container_ids"])) return Fail(@"selection_required");
    NSMutableArray *selected=[NSMutableArray array];
    for (NSString *identifier in q[@"container_ids"]) {
        EKCalendar *c=[store calendarWithIdentifier:identifier];
        if (!c || !(c.allowedEntityTypes & EKEntityMaskReminder)) return Fail(@"container_unavailable");
        [selected addObject:c];
    }
    NSString *op=q[@"operation"];
    if ([op isEqual:@"list"]) {
        __block NSArray *items=nil; __block BOOL done=NO;
        id token=[store fetchRemindersMatchingPredicate:[store predicateForRemindersInCalendars:selected] completion:^(NSArray *r){items=r;done=YES;}];
        NSDate *deadline=[NSDate dateWithTimeIntervalSinceNow:25];
        while (!done && deadline.timeIntervalSinceNow>0) [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
        if (!done) {[store cancelFetchRequest:token];return Fail(@"native_timeout");}
        if (!items) return Fail(@"reminders_read_failed");
        NSMutableArray *rows=[NSMutableArray array];NSString *query=q[@"query"]?:@"";
        for (EKReminder *r in items) if (!query.length || [[NSString stringWithFormat:@"%@ %@",r.title,r.notes] rangeOfString:query options:NSCaseInsensitiveSearch].location!=NSNotFound) [rows addObject:Reminder(r)];
        if (rows.count>1000) return Fail(@"query_too_broad");
        return @{@"ok":@YES,@"items":rows};
    }
    EKReminder *r=nil;
    if ([op isEqual:@"create"]) {
        if (![q[@"container_ids"] containsObject:q[@"container_id"]]) return Fail(@"container_not_selected");
        r=[EKReminder reminderWithEventStore:store];r.calendar=[store calendarWithIdentifier:q[@"container_id"]];
    } else {
        EKCalendarItem *item=Text(q[@"id"])?[store calendarItemWithIdentifier:q[@"id"]]:nil;
        if (![item isKindOfClass:EKReminder.class]) return Fail(@"item_not_found");
        r=(EKReminder *)item;
        if (!directGet && ![q[@"container_ids"] containsObject:r.calendar.calendarIdentifier]) return Fail(@"container_not_selected");
        if ([op isEqual:@"get"]) return @{@"ok":@YES,@"item":Reminder(r)};
        if (r.recurrenceRules.count) return Fail(@"recurring_write_not_supported");
    }
    if (!r.calendar.allowsContentModifications) return Fail(@"container_read_only");
    NSError *error=nil;
    if ([op isEqual:@"delete"]) {
        if (![store removeReminder:r commit:YES error:&error]) return Fail(@"reminders_write_failed");
        return @{@"ok":@YES,@"deleted":q[@"id"]};
    }
    if (!([op isEqual:@"create"] || [op isEqual:@"update"])) return Fail(@"unsupported_operation");
    NSDictionary *fields=q[@"fields"]?:@{};
    NSSet *keys=[NSSet setWithArray:@[@"title",@"body",@"completed",@"priority",@"due"]];
    for (NSString *key in fields) if (![keys containsObject:key]) return Fail(@"unsupported_field");
    if (fields[@"title"]) {if (!Text(fields[@"title"])) return Fail(@"title_required");r.title=fields[@"title"];}
    if (!r.title.length) return Fail(@"title_required");
    if (fields[@"body"]) {if (![fields[@"body"] isKindOfClass:NSString.class]) return Fail(@"invalid_field");r.notes=fields[@"body"];}
    if (fields[@"completed"]) {if (CFGetTypeID((__bridge CFTypeRef)fields[@"completed"])!=CFBooleanGetTypeID()) return Fail(@"invalid_field");r.completed=[fields[@"completed"] boolValue];}
    if (fields[@"priority"]) {id v=fields[@"priority"];if (![v isKindOfClass:NSNumber.class] || [v doubleValue]!=[v integerValue] || [v integerValue]<0 || [v integerValue]>9) return Fail(@"invalid_field");r.priority=[v integerValue];}
    if (fields[@"due"]) {
        if (![fields[@"due"] isKindOfClass:NSString.class]) return Fail(@"invalid_date");
        if (![fields[@"due"] length]) r.dueDateComponents=nil;
        else {
            NSDate *date=[[NSISO8601DateFormatter new] dateFromString:fields[@"due"]];if (!date) return Fail(@"invalid_date");
            NSCalendar *cal=[NSCalendar calendarWithIdentifier:NSCalendarIdentifierGregorian];cal.timeZone=[NSTimeZone timeZoneForSecondsFromGMT:0];
            r.dueDateComponents=[cal components:NSCalendarUnitYear|NSCalendarUnitMonth|NSCalendarUnitDay|NSCalendarUnitHour|NSCalendarUnitMinute|NSCalendarUnitSecond|NSCalendarUnitTimeZone fromDate:date];
        }
    }
    if (![store saveReminder:r commit:YES error:&error]) return Fail(@"reminders_write_failed");
    return @{@"ok":@YES,@"item":Reminder(r)};
}

NSDictionary *ZSRecipePermission(NSString *bundleID, NSString *denied) {
    NSData *target=[bundleID dataUsingEncoding:NSUTF8StringEncoding];AEAddressDesc address={typeNull,NULL};
    OSStatus status=AECreateDesc(typeApplicationBundleID,target.bytes,target.length,&address);
    if (status==noErr) status=AEDeterminePermissionToAutomateTarget(&address,typeWildCard,typeWildCard,NO);
    AEDisposeDesc(&address);
    if (status!=noErr) {
        NSError *error=[NSError errorWithDomain:NSOSStatusErrorDomain code:status userInfo:nil];
        return @{@"ok":@NO,@"error":denied,@"code":@(status),@"domain":error.domain,@"message":error.localizedDescription};
    }
    return nil;
}

NSString *ZSVerifiedRecipe(NSString *relative, NSDictionary **failure) {
    NSString *root=ZSRootPath();
    NSDictionary *metadata=ZSReadObject([root stringByAppendingPathComponent:@"config/installed-release.json"],1048576,NULL);
    NSData *bytes=ZSReadData([root stringByAppendingPathComponent:relative],1048576,NO,NULL);
    if (!bytes) { if (failure) *failure=Fail(@"native_recipe_missing"); return nil; }
    NSString *digest=ZSDataDigest(bytes);
    BOOL verified=NO;
    for (NSDictionary *entry in metadata[@"installed_components"][@"critical_files"]) {
        if ([entry[@"path"] isEqual:relative] && [entry[@"sha256"] isEqual:digest]) { verified=YES; break; }
    }
    if (!verified) { if (failure) *failure=Fail(@"native_recipe_changed"); return nil; }
    NSString *recipe=[[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
    if (!recipe) { if (failure) *failure=Fail(@"native_recipe_invalid"); return nil; }
    return recipe;
}

NSDictionary *ZSBundleScript(NSDictionary *q, NSString *bundleID, NSString *resource, NSString *denied) {
    NSDictionary *failure=ZSRecipePermission(bundleID,denied);
    if (failure) return failure;
    NSString *relative=[NSString stringWithFormat:@"app/libexec/%@.js",resource];
    NSString *recipe=ZSVerifiedRecipe(relative,&failure);
    if (!recipe) return failure;
    NSData *json=[NSJSONSerialization dataWithJSONObject:q options:0 error:nil];
    NSString *raw=[[NSString alloc] initWithData:json encoding:NSUTF8StringEncoding];
    NSData *escaped=[NSJSONSerialization dataWithJSONObject:@[raw] options:0 error:nil];
    NSString *literal=[[NSString alloc] initWithData:escaped encoding:NSUTF8StringEncoding];literal=[literal substringWithRange:NSMakeRange(1,literal.length-2)];
    NSString *source=[NSString stringWithFormat:@"const request = JSON.parse(%@);\n%@",literal,recipe];
    OSAScript *script=[[OSAScript alloc] initWithSource:source language:[OSALanguage languageForName:@"JavaScript"]];
    NSDictionary *error=nil;NSAppleEventDescriptor *result=[script executeAndReturnError:&error];
    if (!result) {
        NSMutableDictionary *failure=[Fail(@"native_script_error") mutableCopy];
        if (error[OSAScriptErrorNumberKey]) failure[@"code"]=error[OSAScriptErrorNumberKey];
        if (error[OSAScriptErrorMessageKey]) failure[@"message"]=error[OSAScriptErrorMessageKey];
        return failure;
    }
    NSData *response=[result.stringValue dataUsingEncoding:NSUTF8StringEncoding];
    id value=response?[NSJSONSerialization JSONObjectWithData:response options:0 error:nil]:nil;
    return [value isKindOfClass:NSDictionary.class]?value:Fail(@"native_result_invalid");
}

static NSDictionary *NotesScript(NSDictionary *q) {
    return ZSBundleScript(q,@"com.apple.Notes",@"local-notes",@"notes_access_required");
}

// The IPC request carries only the entry and a precondition, never the whole growing note.
// The fixed recipe checks the captured HTML again immediately before the Apple mutation.
static NSDictionary *Notes(NSDictionary *q) {
    if (!q[@"append_body"]) return NotesScript(q);
    if (![q[@"operation"] isEqual:@"update"] || ![q[@"append_body"] isKindOfClass:NSString.class]
        || ![q[@"expected_body_sha256"] isKindOfClass:NSString.class]
        || ![q[@"expected_modified"] isKindOfClass:NSString.class] || q[@"fields"])
        return Fail(@"invalid_append_request");
    NSDictionary *read=NotesScript(@{@"operation":@"get",@"id":q[@"id"]?:@"",@"container_ids":q[@"container_ids"]?:@[]});
    if (![read[@"ok"] boolValue]) return read;
    NSDictionary *item=read[@"item"];
    if ([item[@"locked"] boolValue]) return Fail(@"note_locked");
    if ([item[@"attachments"] count]) return Fail(@"note_has_attachments");
    NSData *body=[item[@"body"] dataUsingEncoding:NSUTF8StringEncoding];
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];CC_SHA256(body.bytes,(CC_LONG)body.length,digest);
    NSMutableString *hash=[NSMutableString string];
    for (NSUInteger i=0;i<sizeof digest;i++) [hash appendFormat:@"%02x",digest[i]];
    if (![hash isEqual:q[@"expected_body_sha256"]] || ![item[@"modified"] isEqual:q[@"expected_modified"]])
        return Fail(@"note_changed");
    NSMutableDictionary *update=[q mutableCopy];
    [update removeObjectForKey:@"append_body"];[update removeObjectForKey:@"expected_body_sha256"];
    update[@"expected_body"]=item[@"body"];
    update[@"fields"]=@{@"body":[item[@"body"] stringByAppendingString:q[@"append_body"]]};
    return NotesScript(update);
}

int ZSRunLocalServiceRequest(NSString *directory, BOOL readOnly) {
    // This is a dedicated LaunchServices request process, never the running service host.
    // Bound an unresponsive Apple Event; the caller keeps mutations uncertain, without retry.
    alarm(45);
    NSError *error=nil;if (!ZSPrivateDirectory(directory,NO,&error)) return 2;
    NSString *output=[directory stringByAppendingPathComponent:@"response.json"];
    if ([[NSFileManager defaultManager] fileExistsAtPath:output]) return 2;
    NSData *packet=ZSReadData([directory stringByAppendingPathComponent:@"request.json"],65536,YES,&error);
    id decoded=packet?[NSJSONSerialization JSONObjectWithData:packet options:0 error:&error]:nil;
    NSDictionary *q=[decoded isKindOfClass:NSDictionary.class]?decoded:nil;
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    NSDictionary *result=nil;
    NSSet *ops=[NSSet setWithArray:readOnly?@[@"containers",@"list",@"get"]:@[@"containers",@"list",@"get",@"create",@"update",@"delete"]];
    if (!q || ![ops containsObject:q[@"operation"]] || (q[@"fields"] && ![q[@"fields"] isKindOfClass:NSDictionary.class]) || (q[@"query"] && ![q[@"query"] isKindOfClass:NSString.class])) result=Fail(@"invalid_request");
    else @try {
        result=ZSGuardedWrite(q,q[@"service"],packet,^NSDictionary *{
            if ([q[@"service"] isEqual:@"contacts"]) return Contacts(q);
            if ([q[@"service"] isEqual:@"reminders"]) return Reminders(q);
            if ([q[@"service"] isEqual:@"notes"]) return Notes(q);
            return Fail(@"unsupported_service");
        });
    } @catch (NSException *exception) {(void)exception;result=Fail(@"native_operation_failed");}
    if (!ZSWriteObject(output,result,&error)) return 2;
    return [result[@"ok"] boolValue]?0:1;
}
