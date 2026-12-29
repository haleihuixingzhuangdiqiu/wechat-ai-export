#import <Foundation/Foundation.h>

#include "wechat_bridge.hpp"
#include "ipc_server.hpp"
#include "exporter.hpp"

#include <cstdlib>
#include <dispatch/dispatch.h>

namespace {

static void startHeadlessSubsystem() {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            // Wait briefly for WeChat to finish loading wechat.dylib and core modules.
            for (int attempt = 0; attempt < 40; ++attempt) {
                if (wxheadless::IpcServer::shared().isShuttingDown()) return;
                if (wxheadless::WeChatBridge::shared().initialize()) {
                    if (wxheadless::IpcServer::shared().isShuttingDown()) return;
                    wxheadless::HeadlessExporter::cleanupStaleStagingFiles();
                    wxheadless::IpcServer::shared().start();
                    return;
                }
                [NSThread sleepForTimeInterval:0.5];
            }
            if (wxheadless::IpcServer::shared().isShuttingDown()) return;
            // Even if guards failed (e.g. unsupported WeChat version), start status-only IPC
            // so `wxexport status` reports exact mismatch reason instead of silent connection error.
            wxheadless::IpcServer::shared().start();
        });
    });
}

} // namespace

__attribute__((constructor))
static void wxheadless_ctor() {
    // Only run inside main WeChat process, never in helper/renderer/XPC processes.
    @autoreleasepool {
        NSString* bundleId = [[NSBundle mainBundle] bundleIdentifier];
        if (![bundleId isEqualToString:@"com.tencent.xinWeChat"]) {
            return;
        }
        // Respect opt-out env var if user ever wants to disable without removing dylib
        if (std::getenv("WXHEADLESS_DISABLE") != nullptr) {
            return;
        }
        startHeadlessSubsystem();
    }
}

__attribute__((destructor))
static void wxheadless_dtor() {
    wxheadless::IpcServer::shared().markShuttingDown();
    wxheadless::IpcServer::shared().stop();
}
