#import <Foundation/Foundation.h>
NSDictionary *ZSRecipePermission(NSString *bundleID, NSString *denied);
NSString *ZSVerifiedRecipe(NSString *relative, NSDictionary **failure);
NSDictionary *ZSBundleScript(NSDictionary *request, NSString *bundleID, NSString *resource, NSString *denied);
int ZSRunLocalServiceRequest(NSString *directory, BOOL readOnly);
