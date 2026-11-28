#import "ZSProductRuntime.h"
#include <assert.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#include <limits.h>
#include <stdlib.h>

int main(void) {
    @autoreleasepool {
        assert([ZSClassify(@[@"doctor",@"status",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"doctor",@"route",@"--to",@"claude",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"doctor",@"repair",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"doctor",@"add-host",@"claude",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"doctor",@"relay",@"--use",@"own",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"doctor",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"doctor",@"unknown"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"credentials",@"login",@"--url",@"https://site.example"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"credentials",@"api-key",@"--name",@"my-api"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"credentials",@"unknown"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"credentials"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"task",@"create"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"messaging",@"send",@"--forward-file",@"/fixture/mail.txt"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"messaging",@"send",@"--automation",@"create"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"messaging",@"status",@"--automation",@"list"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"reader",@"recover"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"messaging",@"send",@"--to=zero@claude",@"--message",@"hello"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"send",@"--confirm",@"IN-one"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"send",@"--to",@"zero",@"--message",@"hi",@"--intent=notify"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"messaging",@"read",@"--to",@"zero@codex"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"conversations",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"send"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"messaging",@"status"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"send-other"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"messaging"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"permission",@"status"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"permission",@"request",@"mail"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"permission",@"reset"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"permission"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"messaging",@"reader",@"status"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"messaging",@"reader",@"get"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"messaging",@"dot",@"set"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"pair",@"whatsapp"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"pair-wait",@"whatsapp"]) isEqual:@"WAIT"]);
        assert([ZSClassify(@[@"channel",@"pair-wait",@"imessage"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"channel",@"unlink",@"whatsapp",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"unlink",@"imessage"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"channel",@"card",@"imessage",@"--json"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"card",@"whatsapp",@"--thread-id",@"t"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"binding",@"imessage",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"channel",@"binding",@"imessage",@"--identity",@"idr-x"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"binding",@"imessage",@"--identity=idr-x"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"binding",@"whatsapp"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"update",@"--check"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"update",@"--source",@"fixture"]) isEqual:@"MAINTENANCE"]);
        assert([ZSClassify(@[@"channel",@"identities",@"imessage",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"channel",@"destination",@"imessage",@"--json"]) isEqual:@"SH"]);
        assert([ZSClassify(@[@"channel",@"destination",@"imessage",@"--proactive-recipient",@"idr-fixture"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"destination",@"imessage",@"--proactive-recipient=idr-fixture"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"destination",@"imessage",@"--self-alias=fixture@example.test"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"destination",@"imessage",@"--clear-proactive-recipient"]) isEqual:@"EX"]);
        assert([ZSClassify(@[@"channel",@"identities",@"whatsapp"]) isEqual:@"USAGE"]);
        assert([ZSClassify(@[@"channel",@"destination",@"whatsapp"]) isEqual:@"USAGE"]);
        NSDictionary *identity=ZSProcessIdentity(getpid()); assert(identity && ZSSameProcess(identity));
        NSMutableDictionary *changed=[identity mutableCopy];changed[@"executable"]=@"/fixture/after-exec";
        changed[@"ppid"]=@0;assert(ZSSameBirth(identity,changed));
        changed[@"started_usec"]=@(([identity[@"started_usec"] unsignedIntValue]+1)%1000000);
        assert(!ZSSameBirth(identity,changed));assert(!ZSSameBirth(identity,@{}));
        assert([identity[@"ppid"] intValue]==getppid()); assert(ZSBootID().length>0);
        char temporary[PATH_MAX];
        assert(realpath(NSTemporaryDirectory().fileSystemRepresentation,temporary));
        NSString *root=[[NSString stringWithUTF8String:temporary]
                        stringByAppendingPathComponent:[@"zerospace-native-test-" stringByAppendingString:NSUUID.UUID.UUIDString]];
        NSError *error=nil; assert(ZSPrivateDirectory(root,YES,&error));
        NSString *file=[root stringByAppendingPathComponent:@"test.json"];
        NSDictionary *value=@{@"fixture":@YES,@"text":@"á 日本"};
        assert(ZSWriteObject(file,value,&error)); assert([ZSReadObject(file,4096,&error) isEqual:value]);
        assert(!ZSReadObject(file,2,&error));
        int first=ZSOpenLock([root stringByAppendingPathComponent:@"test.lock"],YES,&error);assert(first>=0);
        int second=ZSOpenLock([root stringByAppendingPathComponent:@"test.lock"],NO,&error);assert(second<0);
        close(first);second=ZSOpenLock([root stringByAppendingPathComponent:@"test.lock"],YES,&error);assert(second>=0);close(second);
        NSString *abc=[root stringByAppendingPathComponent:@"abc"];
        assert([[@"abc" dataUsingEncoding:NSUTF8StringEncoding] writeToFile:abc options:0 error:&error]);
        assert([ZSFileDigest(abc,&error) isEqual:@"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"]);
        NSString *fifo=[root stringByAppendingPathComponent:@"unexpected.fifo"];
        assert(mkfifo(fifo.fileSystemRepresentation,0600)==0);
        assert(!ZSFileDigest(fifo,&error));
        assert([error.localizedDescription isEqual:@"NATIVE_FILE_INVALID"]);
        assert(unlink(fifo.fileSystemRepresentation)==0);
        NSString *hash=ZSTreeDigest(root,&error);assert(hash.length==64);
        assert([ZSTreeDigestWithLimit(root,100000,&error) isEqual:hash]);
        assert(!ZSTreeDigestWithLimit(root,1,&error));
        assert(!ZSTreeDigestWithLimit(root,100001,&error));
        assert(chmod(abc.fileSystemRepresentation,0700)==0);assert(![ZSTreeDigest(root,&error) isEqual:hash]);
        NSString *link=[root stringByAppendingPathComponent:@"link.json"];
        assert(symlink(file.fileSystemRepresentation,link.fileSystemRepresentation)==0);
        assert(!ZSReadObject(link,4096,&error));
        assert([[NSFileManager defaultManager] removeItemAtPath:root error:&error]);
        puts("native utility fixtures PASS (not a TCC or product installation test)");
    }
    return 0;
}
