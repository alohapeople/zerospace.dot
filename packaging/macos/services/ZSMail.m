#import "ZSLocalServices.h"
#import "ZSServiceIO.h"
#import <Cocoa/Cocoa.h>
#import <Carbon/Carbon.h>
#include <unistd.h>

// Called by the fixed, signed Mail recipe. Only the digest leaves the bridge.
// Mail exposes source as Unicode; refuse lossy conversions or unbounded hash lengths.
@interface ZSMailReview : NSObject
+ (NSString *)sourceDigest:(NSString *)source;
@end
@implementation ZSMailReview
+ (NSString *)sourceDigest:(NSString *)source {
    if (![source isKindOfClass:NSString.class] || !source.length) return nil;
    NSString *lf=[[source stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"]
                        stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"];
    NSData *bytes=[lf dataUsingEncoding:NSUTF8StringEncoding allowLossyConversion:NO];
    return bytes.length && bytes.length <= UINT32_MAX ? ZSDataDigest(bytes) : nil;
}
@end

// ---- Mail body recovery: asks Mail to download the source of ONE verified message; returns status only, never content. ----
static NSString *const kMailFetchScript =
@"on fetch(accountId, pathList, indexId, mid, senderText, subjectText, operationName, desiredRead)\n"
 "  if not (application id \"com.apple.mail\" is running) then return {\"mail_not_available\", 0}\n"
 "  with timeout of 25 seconds\n"
 "    tell application id \"com.apple.mail\"\n"
 "      set accs to (every account whose id is accountId)\n"
 "      if (count of accs) is not 1 then return {\"account_not_found\", 0}\n"
 "      set mailboxRef to item 1 of accs\n"
 "      repeat with n in pathList\n"
 "        try\n"
 "          set mailboxRef to mailbox (contents of n) of mailboxRef\n"
 "        on error\n"
 "          return {\"mailbox_not_found\", 0}\n"
 "        end try\n"
 "      end repeat\n"
 "      set numericId to indexId as integer\n"
 "      set m to «class mssg» id numericId of mailboxRef\n"
 "      try\n"
 "        set actualID to message id of m\n"
 "      on error msg number n\n"
 "        if n is -1728 then return {\"not_found\", 0}\n"
 "        error msg number n\n"
 "      end try\n"
 "      if actualID is not mid and actualID is not (\"<\" & mid & \">\") then return {\"mismatch\", 0}\n"
 "      if senderText is not \"\" and (sender of m) does not contain senderText then return {\"mismatch\", 0}\n"
 "      if subjectText is not \"\" and (subject of m) does not contain subjectText then return {\"mismatch\", 0}\n"
 "      if operationName is \"set_read\" then\n"
 "        set previousRead to read status of m\n"
 "        if previousRead is not desiredRead then set read status of m to desiredRead\n"
 "        set actualID to message id of m\n"
 "        if actualID is not mid and actualID is not (\"<\" & mid & \">\") then return {\"mismatch\", 0}\n"
 "        set verifiedRead to read status of m\n"
 "        if verifiedRead is not desiredRead then return {\"read_state_not_verified\", 0}\n"
 "        return {\"read_verified\", 1, verifiedRead, previousRead is not verifiedRead}\n"
 "      end if\n"
 "      set theSource to source of m\n"
 "      return {\"ok\", length of theSource}\n"
 "    end tell\n"
 "  end timeout\n"
 "end fetch\n";

static NSDictionary *Fail(NSString *code) { return @{@"ok":@NO,@"error":code}; }
static NSDictionary *ScriptFailure(NSString *fallback, NSDictionary *error) {
    NSNumber *number=error[NSAppleScriptErrorNumber];
    NSDictionary *names=@{@(-1743):@"automation_denied", @(-1712):@"timeout", @(-600):@"mail_not_available"};
    NSMutableDictionary *result=[Fail(number ? names[number] ?: fallback : fallback) mutableCopy];
    if (number) result[@"code"]=number;
    if (error[NSAppleScriptErrorMessage]) result[@"message"]=error[NSAppleScriptErrorMessage];
    return result;
}
static BOOL BoundedText(id x, NSUInteger limit, BOOL allowEmpty) {
    return [x isKindOfClass:NSString.class] && ([x length]>0 || allowEmpty) && [x length]<=limit;
}
static NSDictionary *MailFetch(NSDictionary *request) {
    NSArray *path=request[@"mailbox"];
    // An index ID is only a lookup candidate. The script must verify its RFC identity before reading its source.
    NSNumber *rowID=request[@"index_rowid"];
    if (![rowID isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)rowID)==CFBooleanGetTypeID()
        || rowID.longLongValue<=0 || [rowID compare:@(rowID.longLongValue)]!=NSOrderedSame) return Fail(@"invalid_request");
    BOOL setRead=[request[@"operation"] isEqual:@"set_read"];
    if (setRead && (![request[@"read"] isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)request[@"read"])!=CFBooleanGetTypeID())) return Fail(@"invalid_request");
    if ((!setRead && ![request[@"operation"] isEqual:@"fetch_source"]) || !BoundedText(request[@"account"],128,NO) || !BoundedText(request[@"message_id"],998,NO)
        || !BoundedText(request[@"sender"],320,YES) || !BoundedText(request[@"subject"],998,YES)
        || ![path isKindOfClass:NSArray.class] || path.count<1 || path.count>6) return Fail(@"invalid_request");
    for (id part in path) if (!BoundedText(part,200,NO)) return Fail(@"invalid_request");
    NSAppleScript *script=[[NSAppleScript alloc] initWithSource:kMailFetchScript];
    NSDictionary *compileError=nil;
    if (![script compileAndReturnError:&compileError]) return ScriptFailure(@"script_compile_failed",compileError);
    NSAppleEventDescriptor *list=[NSAppleEventDescriptor listDescriptor];
    for (NSString *part in path) [list insertDescriptor:[NSAppleEventDescriptor descriptorWithString:part] atIndex:0];
    NSAppleEventDescriptor *arguments=[NSAppleEventDescriptor listDescriptor];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:request[@"account"]] atIndex:0];
    [arguments insertDescriptor:list atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:rowID.stringValue] atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:request[@"message_id"]] atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:request[@"sender"]] atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:request[@"subject"]] atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:request[@"operation"]] atIndex:0];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithBoolean:setRead && [request[@"read"] boolValue]] atIndex:0];
    NSAppleEventDescriptor *event=[NSAppleEventDescriptor appleEventWithEventClass:kASAppleScriptSuite eventID:kASSubroutineEvent
        targetDescriptor:[NSAppleEventDescriptor nullDescriptor] returnID:kAutoGenerateReturnID transactionID:kAnyTransactionID];
    [event setParamDescriptor:[NSAppleEventDescriptor descriptorWithString:@"fetch"] forKeyword:keyASSubroutineName];
    [event setParamDescriptor:arguments forKeyword:keyDirectObject];
    NSDictionary *error=nil;
    NSAppleEventDescriptor *result=[script executeAppleEvent:event error:&error];
    if (!result) return ScriptFailure(@"script_error",error);
    NSString *status=[[result descriptorAtIndex:1] stringValue];
    NSInteger value=[[result descriptorAtIndex:2] int32Value];
    if ([status isEqual:@"read_verified"] && setRead && value==1) return @{@"ok":@YES,@"matched":@1,
        @"read":[[result descriptorAtIndex:3] booleanValue]?@YES:@NO,
        @"changed":[[result descriptorAtIndex:4] booleanValue]?@YES:@NO};
    if ([status isEqual:@"ok"]) return value>0?@{@"ok":@YES,@"matched":@1,@"source_bytes":@(value)}:Fail(@"empty_source");
    return @{@"ok":@NO,@"error":status?:@"unknown",@"matched":@(value)};
}
static NSDictionary *MailComposeRecipe(NSDictionary *request) {
    if (![@[@"senders",@"retire"] containsObject:request[@"recipe"]])
        return Fail(@"unsupported_mail_recipe");
    NSDictionary *failure=ZSRecipePermission(@"com.apple.mail",@"mail_access_required");
    if (failure) return failure;
    NSString *recipe=ZSVerifiedRecipe(@"app/libexec/mail-compose.applescript",&failure);
    if (!recipe) return failure;
    NSAppleScript *script=[[NSAppleScript alloc] initWithSource:recipe];
    NSError *serializationError=nil;
    NSData *json=[NSJSONSerialization dataWithJSONObject:request options:0 error:&serializationError];
    if (!json) return Fail(@"invalid_request");
    NSString *argument=[[NSString alloc] initWithData:json encoding:NSUTF8StringEncoding];
    NSAppleEventDescriptor *arguments=[NSAppleEventDescriptor listDescriptor];
    [arguments insertDescriptor:[NSAppleEventDescriptor descriptorWithString:argument] atIndex:1];
    NSAppleEventDescriptor *event=[NSAppleEventDescriptor appleEventWithEventClass:kASAppleScriptSuite eventID:kASSubroutineEvent
        targetDescriptor:[NSAppleEventDescriptor nullDescriptor] returnID:kAutoGenerateReturnID transactionID:kAnyTransactionID];
    [event setParamDescriptor:[NSAppleEventDescriptor descriptorWithString:@"executerecipe"] forKeyword:keyASSubroutineName];
    [event setParamDescriptor:arguments forKeyword:keyDirectObject];
    NSDictionary *error=nil;
    NSAppleEventDescriptor *response=[script executeAppleEvent:event error:&error];
    if (!response) return ScriptFailure(@"native_script_error",error);
    NSData *data=[response.stringValue dataUsingEncoding:NSUTF8StringEncoding];
    id value=data?[NSJSONSerialization JSONObjectWithData:data options:0 error:nil]:nil;
    return [value isKindOfClass:NSDictionary.class]?value:Fail(@"native_result_invalid");
}

static NSDictionary *MailRequest(NSDictionary *request) {
    if ([request[@"operation"] isEqual:@"compose"]) {
        if ([request[@"recipe"] isKindOfClass:NSString.class]) return MailComposeRecipe(request);
        return ZSBundleScript(request,@"com.apple.mail",@"mail",@"mail_access_required");
    }
    if (![request[@"operation"] isEqual:@"set_read_batch"]) return MailFetch(request);
    NSArray *messages=request[@"messages"];
    if (![messages isKindOfClass:NSArray.class] || messages.count<1 || messages.count>50) return Fail(@"invalid_request");
    NSMutableArray *results=[NSMutableArray array];
    BOOL partial=NO;
    // Leave room for one bounded 25-second AppleScript call and the durable reply before the 40-second watchdog.
    NSDate *deadline=[NSDate dateWithTimeIntervalSinceNow:35];
    for (id item in messages) {
        NSDictionary *result;
        if (![item isKindOfClass:NSDictionary.class] || ![item[@"operation"] isEqual:@"set_read"])
            result=Fail(@"invalid_request");
        else if ([deadline timeIntervalSinceNow]<26) result=Fail(@"batch_budget_exhausted");
        else result=MailFetch(item);
        [results addObject:result];
        if (![result[@"ok"] boolValue]) partial=YES;
    }
    return @{@"ok":@YES,@"partial":@(partial),@"results":results};
}
#ifndef ZS_MAIL_WATCHDOG_SECONDS
#define ZS_MAIL_WATCHDOG_SECONDS 40
#endif

int ZSRunMailBodyRequest(NSString *directory, NSString *root) {
    (void)root;
    NSError *error=nil;
    if (!ZSPrivateDirectory(directory,NO,&error)) return 2;
    NSString *output=[directory stringByAppendingPathComponent:@"response.json"];
    if ([[NSFileManager defaultManager] fileExistsAtPath:output]) return 2;
    NSDictionary *request=ZSReadObject([directory stringByAppendingPathComponent:@"request.json"],65536,&error);
    NSInteger budget=ZS_MAIL_WATCHDOG_SECONDS;
    id timeout=request[@"timeout"];
    if ([request[@"recipe"] isKindOfClass:NSString.class] && [timeout isKindOfClass:NSNumber.class] &&
        [timeout integerValue]>=1 && [timeout integerValue]<=35) budget=MIN(budget,[timeout integerValue]+2);
    // Publish only one terminal reply, even if a Mail Apple Event never completes.
    __block BOOL finished=NO;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,budget*NSEC_PER_SEC),
                   dispatch_get_global_queue(QOS_CLASS_UTILITY,0),^{
        @synchronized(output) {
            if (finished) return;
            ZSWriteObject(output,Fail(@"native_timeout"),NULL);
            _exit(3);
        }
    });
    NSDictionary *result=request?MailRequest(request):Fail(@"invalid_request");
    @synchronized(output) {
        finished=YES;
        if (!ZSWriteObject(output,result,&error)) return 2;
    }
    return [result[@"ok"] boolValue]?0:1;
}
