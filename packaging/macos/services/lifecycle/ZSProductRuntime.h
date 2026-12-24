#import "../ZSServiceRuntime.h"
#include <sys/types.h>

NS_ASSUME_NONNULL_BEGIN
NSString *ZSBundlePath(void);
NSString *ZSBootID(void);
NSDictionary * _Nullable ZSProcessIdentity(pid_t pid);
BOOL ZSSameProcess(NSDictionary *identity);
// Birth equality distinguishes exec/credential changes from PID reuse; not ownership.
BOOL ZSSameBirth(NSDictionary *first, NSDictionary *second);
NSString *ZSDataDigest(NSData *data);
NSString * _Nullable ZSFileDigest(NSString *path, NSError **error);
NSString * _Nullable ZSTreeDigest(NSString *path, NSError **error);
// Product trees are larger than the small host bundle; keep each caller bounded.
NSString * _Nullable ZSTreeDigestWithLimit(NSString *path, NSUInteger limit, NSError **error);
BOOL ZSProductTreeMatches(NSString *path, NSString *component, NSString *expected, NSError **error);
int ZSOpenLock(NSString *path, BOOL exclusive, NSError **error);
int ZSOpenExistingLock(NSString *path, NSError **error);
NSString *ZSClassify(NSArray<NSString *> *arguments);
NS_ASSUME_NONNULL_END
