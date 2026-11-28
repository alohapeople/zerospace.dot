#import <Foundation/Foundation.h>
// Consulta o solicita permisos de privacidad bajo la identidad de ZeroSpace (proceso lanzado por LaunchServices).
int ZSRunPermissionRequest(NSString *directory, BOOL readOnly);
