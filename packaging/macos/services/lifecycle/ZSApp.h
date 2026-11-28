#import <Foundation/Foundation.h>

#ifdef ZS_PRODUCT_LIFECYCLE
#define ZS_HOST_VERSION @"1.0.3"
#else
#define ZS_HOST_VERSION @"1.0.2"
#endif

NS_ASSUME_NONNULL_BEGIN
NSString *ZSSelectMode(NSArray<NSString *> *arguments);
NSDictionary * _Nullable ZSValidateInstalled(NSString *root, NSString *bundle, NSError **error);
// Production main supplies only ZSRootPath/ZSBundlePath. The fixture driver is separate.
int ZSRunNative(NSArray<NSString *> *arguments, NSString *root, NSString *bundle);
int ZSRunAuxiliary(NSString *directory, NSString *root, NSString *bundle, int (^operation)(void));
int ZSRequestResidentExit(NSString *root, NSString *bundle);
#ifdef ZS_ENTRY_FIXTURE
int ZSRunResidentFixture(NSString *root, NSString *bundle, NSString *directory);
int ZSRunStaleDrainFixture(NSString *root, NSString *bundle);
int ZSRunPreparationFixture(NSString *root, NSString *bundle);
int ZSRunPreparationContinuityFixture(NSString *root, NSString *bundle);
int ZSRunGUIFixture(NSString *root, NSString *bundle, NSString *action);
#endif
NS_ASSUME_NONNULL_END
