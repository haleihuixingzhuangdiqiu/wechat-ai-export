#import <Foundation/Foundation.h>
NSString *WXHome(void);
NSString *WXRuntime(void);
NSString *WXOwner(void);
NSString *WXMessages(void);
NSString *WXService(void);
NSDictionary *WXPreflight(void);
NSDictionary *WXRequest(NSDictionary *request, NSData **attachment);
BOOL WXSnapshot(NSDictionary *state);
NSString *WXProbeWatcher(NSString *messageDir, NSString *serviceDir);
int WXWatch(NSString *messageDir, NSString *serviceDir, int output, int *failure);
void WXStopWatch(int code, int error);
