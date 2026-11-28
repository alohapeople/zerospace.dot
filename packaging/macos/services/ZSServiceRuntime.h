#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN
BOOL ZSNoLinks(NSString *path);
NSString *ZSRootPath(void);
BOOL ZSPrivateDirectory(NSString *path, BOOL create, NSError **error);
NSDictionary * _Nullable ZSReadObject(NSString *path, NSUInteger limit, NSError **error);
NSData * _Nullable ZSReadData(NSString *path, NSUInteger limit, BOOL privateRecord, NSError **error);
BOOL ZSWriteObject(NSString *path, NSDictionary *object, NSError **error);
BOOL ZSWriteObjectInOwnedDirectory(NSString *path, NSDictionary *object, NSError **error);
BOOL ZSWriteAll(int fd, const void *bytes, size_t length);
void ZSSetError(NSError **error, NSString *code);
NS_ASSUME_NONNULL_END
