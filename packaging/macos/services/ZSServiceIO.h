#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN
NSString *ZSRootPath(void);
BOOL ZSPrivateDirectory(NSString *path, BOOL create, NSError **error);
NSData * _Nullable ZSReadData(NSString *path, NSUInteger limit, BOOL privateRecord, NSError **error);
NSString *ZSDataDigest(NSData *data);
NSDictionary * _Nullable ZSReadObject(NSString *path, NSUInteger limit, NSError **error);
BOOL ZSWriteObject(NSString *path, NSDictionary *object, NSError **error);
NS_ASSUME_NONNULL_END
