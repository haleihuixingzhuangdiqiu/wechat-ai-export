#import <Foundation/Foundation.h>
#include "wechat_bridge.hpp"
#include "offsets_42199.hpp"

#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstring>
#include <ctime>
#include <mutex>
#include <thread>
#include <unordered_map>
#include <unordered_set>

extern "C" {
void WXHLCallSret0(void* sret_out, void* fn);
void WXHLCallSret1(void* a0, void* sret_out, void* fn);
void WXHLCallSret2(void* a0, void* a1, void* sret_out, void* fn);
void WXHLCallSret3(void* a0, void* a1, void* a2, void* sret_out, void* fn);
void WXHLCallSret4(void* a0, void* a1, void* a2, void* a3, void* sret_out, void* fn);
void WXHLCallSret5(void* a0, void* a1, void* a2, void* a3, void* a4, void* sret_out, void* fn);
}

namespace wxheadless {

namespace {

thread_local bool gOnWeChatBusinessThread = false;

bool safeReadMemory(uintptr_t addr, void* dst, size_t len) {
    if (addr == 0 || len == 0) return false;
    mach_vm_size_t outSize = 0;
    kern_return_t kr = mach_vm_read_overwrite(
        mach_task_self(),
        static_cast<mach_vm_address_t>(addr),
        static_cast<mach_vm_size_t>(len),
        reinterpret_cast<mach_vm_address_t>(dst),
        &outSize);
    return kr == KERN_SUCCESS && outSize == len;
}

template <typename T>
bool safeReadValue(uintptr_t addr, T& out) {
    return safeReadMemory(addr, &out, sizeof(T));
}

// Safely reads a libc++ 64-bit little-endian std::string (24 bytes) without assuming ownership.
bool safeReadLibcxxString(uintptr_t strAddr, std::string& out, size_t maxBytes = 8 * 1024 * 1024) {
    out.clear();
    uint8_t raw[24];
    if (!safeReadMemory(strAddr, raw, 24)) return false;

    // libc++ arm64 ABI: byte 23 bit 7 is long-string flag (1 = long, 0 = short)
    bool isLong = (raw[23] & 0x80) != 0;
    if (!isLong) {
        size_t len = raw[23] & 0x7f;
        if (len > 22) return false;
        out.assign(reinterpret_cast<const char*>(raw), len);
        return true;
    }
    uint64_t dataPtr = 0;
    uint64_t sizeVal = 0;
    std::memcpy(&dataPtr, raw + 0, 8);
    std::memcpy(&sizeVal, raw + 8, 8);
    if (sizeVal == 0) return true;
    if (dataPtr == 0 || sizeVal > maxBytes) return false;
    out.resize(static_cast<size_t>(sizeVal));
    if (!safeReadMemory(static_cast<uintptr_t>(dataPtr), out.data(), static_cast<size_t>(sizeVal))) {
        out.clear();
        return false;
    }
    return true;
}

std::string formatUUIDBytes(const uint8_t u[16]) {
    char buf[40];
    std::snprintf(buf, sizeof(buf),
                  "%02X%02X%02X%02X-%02X%02X-%02X%02X-%02X%02X-%02X%02X%02X%02X%02X%02X",
                  u[0], u[1], u[2], u[3], u[4], u[5], u[6], u[7],
                  u[8], u[9], u[10], u[11], u[12], u[13], u[14], u[15]);
    return std::string(buf);
}

bool readImageUUID(const struct mach_header_64* hdr, std::string& outUUID) {
    if (!hdr || hdr->magic != MH_MAGIC_64) return false;
    const uint8_t* ptr = reinterpret_cast<const uint8_t*>(hdr) + sizeof(struct mach_header_64);
    for (uint32_t i = 0; i < hdr->ncmds; ++i) {
        const struct load_command* lc = reinterpret_cast<const struct load_command*>(ptr);
        if (lc->cmd == LC_UUID && lc->cmdsize >= sizeof(struct uuid_command)) {
            const struct uuid_command* uc = reinterpret_cast<const struct uuid_command*>(ptr);
            outUUID = formatUUIDBytes(uc->uuid);
            return true;
        }
        ptr += lc->cmdsize;
    }
    return false;
}

bool isSystemSessionId(const std::string& id) {
    if (id.empty()) return true;
    static const char* kExactSystem[] = {
        "weixin", "filehelper", "fmessage", "medianote", "floatbottle",
        "qmessage", "qqmail", "tmessage", "weibo", "lbsapp", "shakeapp",
        "newsapp", "masssendapp", "brandsessionholder", "notifymessage",
        "officialaccounts", "notification_messages", "mphelper",
        "WeChat", "chatroom_session_box", "service_officialaccounts",
    };
    for (const char* s : kExactSystem) {
        if (id == s) return true;
    }
    if (id.rfind("gh_", 0) == 0) return true;
    if (id.rfind("@", 0) == 0) return true;
    return false;
}

std::string toLowerASCII(const std::string& s) {
    std::string out = s;
    for (char& c : out) {
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    }
    return out;
}

bool containsCaseInsensitive(const std::string& haystack, const std::string& needle) {
    if (needle.empty()) return true;
    NSString* h = [NSString stringWithUTF8String:haystack.c_str()];
    NSString* n = [NSString stringWithUTF8String:needle.c_str()];
    if (h && n) {
        return [h rangeOfString:n options:NSCaseInsensitiveSearch].location != NSNotFound;
    }
    return toLowerASCII(haystack).find(toLowerASCII(needle)) != std::string::npos;
}

std::string detectImageExt(const uint8_t* data, size_t len) {
    if (len >= 4 && data[0] == 'w' && data[1] == 'x' && data[2] == 'g' && data[3] == 'f') return "wxgf";
    if (len >= 8 && data[0] == 0x89 && data[1] == 'P' && data[2] == 'N' && data[3] == 'G') return "png";
    if (len >= 3 && data[0] == 0xff && data[1] == 0xd8 && data[2] == 0xff) return "jpg";
    if (len >= 6 && std::memcmp(data, "GIF8", 4) == 0) return "gif";
    if (len >= 12 && std::memcmp(data, "RIFF", 4) == 0 && std::memcmp(data + 8, "WEBP", 4) == 0) return "webp";
    if (len >= 12 && std::memcmp(data + 4, "ftyp", 4) == 0) return "heic";
    return "bin";
}

bool readRegularFile(const std::string& path, std::vector<uint8_t>& out, size_t maxBytes = 256 * 1024 * 1024) {
    out.clear();
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) return false;
    struct stat st{};
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0 || static_cast<size_t>(st.st_size) > maxBytes) {
        close(fd);
        return false;
    }
    out.resize(static_cast<size_t>(st.st_size));
    size_t got = 0;
    while (got < out.size()) {
        ssize_t n = ::read(fd, out.data() + got, out.size() - got);
        if (n < 0) {
            if (errno == EINTR) continue;
            close(fd);
            out.clear();
            return false;
        }
        if (n == 0) break;
        got += static_cast<size_t>(n);
    }
    close(fd);
    out.resize(got);
    return !out.empty();
}

std::string xmlFirstChildText(NSXMLElement* elem, NSString* tag) {
    if (!elem || !tag) return "";
    NSArray<NSXMLElement*>* children = [elem elementsForName:tag];
    if (children.count == 0) return "";
    NSString* val = children.firstObject.stringValue;
    return val ? std::string(val.UTF8String) : "";
}

void parseAppMsgAndQuote(const std::string& xmlBody, MessageRecord& rec) {
    if (xmlBody.empty() || xmlBody.find('<') == std::string::npos) return;
    @autoreleasepool {
        NSString* ns = [[NSString alloc] initWithBytes:xmlBody.data()
                                                length:xmlBody.size()
                                              encoding:NSUTF8StringEncoding];
        if (!ns) return;
        NSError* err = nil;
        NSXMLDocument* doc = [[NSXMLDocument alloc] initWithXMLString:ns options:NSXMLNodeOptionsNone error:&err];
        if (!doc || !doc.rootElement) return;
        NSXMLElement* root = doc.rootElement;
        NSXMLElement* appmsg = [[root elementsForName:@"appmsg"] firstObject];
        if (!appmsg) return;

        std::string title = xmlFirstChildText(appmsg, @"title");
        std::string desc = xmlFirstChildText(appmsg, @"des");
        std::string url = xmlFirstChildText(appmsg, @"url");
        std::string typeStr = xmlFirstChildText(appmsg, @"type");
        int appType = typeStr.empty() ? 0 : std::atoi(typeStr.c_str());

        rec.appTitle = title;
        rec.appDesc = desc;
        rec.appUrl = url;
        if (rec.subType == 0 && appType > 0) {
            rec.subType = static_cast<uint32_t>(appType);
        }

        NSXMLElement* refer = [[appmsg elementsForName:@"refermsg"] firstObject];
        if (refer) {
            rec.quote.present = true;
            rec.quote.referSvrId = xmlFirstChildText(refer, @"svrid");
            std::string rtype = xmlFirstChildText(refer, @"type");
            rec.quote.referType = rtype.empty() ? 0 : std::atoi(rtype.c_str());
            rec.quote.referFromUser = xmlFirstChildText(refer, @"fromusr");
            rec.quote.referDisplayName = xmlFirstChildText(refer, @"displayname");
            rec.quote.referContent = xmlFirstChildText(refer, @"content");
            std::string rtime = xmlFirstChildText(refer, @"createtime");
            if (!rtime.empty()) {
                rec.quote.referCreateTime = static_cast<uint32_t>(std::strtoul(rtime.c_str(), nullptr, 10));
            }
        }

        if (appType == 57 && !title.empty()) {
            rec.text = title;
        } else if (appType == 6) {
            rec.text = title.empty() ? "[文件]" : ("[文件] " + title);
        } else if (appType == 5 || appType == 4 || appType == 33 || appType == 36) {
            rec.text = title.empty() ? "[分享卡片]" : ("[分享] " + title);
            if (!url.empty()) rec.text += " (" + url + ")";
        } else if (appType == 19) {
            rec.text = title.empty() ? "[聊天记录]" : ("[聊天记录] " + title);
        } else if (!title.empty()) {
            rec.text = title;
        }
    }
}

void buildWavFromPcm16(const std::vector<int16_t>& pcm, uint32_t sampleRate, std::vector<uint8_t>& outWav) {
    uint32_t dataBytes = static_cast<uint32_t>(pcm.size() * sizeof(int16_t));
    uint32_t riffSize = 36 + dataBytes;
    uint16_t channels = 1;
    uint16_t bitsPerSample = 16;
    uint32_t byteRate = sampleRate * channels * (bitsPerSample / 8);
    uint16_t blockAlign = channels * (bitsPerSample / 8);

    outWav.resize(44 + dataBytes);
    uint8_t* p = outWav.data();
    std::memcpy(p + 0, "RIFF", 4);
    std::memcpy(p + 4, &riffSize, 4);
    std::memcpy(p + 8, "WAVE", 4);
    std::memcpy(p + 12, "fmt ", 4);
    uint32_t fmtSize = 16;
    uint16_t audioFmt = 1;
    std::memcpy(p + 16, &fmtSize, 4);
    std::memcpy(p + 20, &audioFmt, 2);
    std::memcpy(p + 22, &channels, 2);
    std::memcpy(p + 24, &sampleRate, 4);
    std::memcpy(p + 28, &byteRate, 4);
    std::memcpy(p + 32, &blockAlign, 2);
    std::memcpy(p + 34, &bitsPerSample, 2);
    std::memcpy(p + 36, "data", 4);
    std::memcpy(p + 40, &dataBytes, 4);
    if (dataBytes > 0) {
        std::memcpy(p + 44, pcm.data(), dataBytes);
    }
}

} // namespace

WeChatBridge& WeChatBridge::shared() {
    static WeChatBridge instance;
    return instance;
}

bool WeChatBridge::verifyImageUUIDAndGuards(const char* imageSubstr,
                                            const char* expectedUUID,
                                            const void* guardsPtr,
                                            size_t guardCount,
                                            uintptr_t& outBase,
                                            std::string& errOut) {
    outBase = 0;
    const auto* guards = static_cast<const GuardEntry*>(guardsPtr);
    uint32_t count = _dyld_image_count();
    for (uint32_t i = 0; i < count; ++i) {
        const char* name = _dyld_get_image_name(i);
        if (!name || std::strstr(name, imageSubstr) == nullptr) continue;
        const struct mach_header_64* hdr =
            reinterpret_cast<const struct mach_header_64*>(_dyld_get_image_header(i));
        std::string foundUUID;
        if (!readImageUUID(hdr, foundUUID)) continue;
        if (expectedUUID && foundUUID != expectedUUID) {
            errOut = std::string(imageSubstr) + " UUID mismatch: got " + foundUUID + ", expected " + expectedUUID;
            continue;
        }
        uintptr_t base = reinterpret_cast<uintptr_t>(hdr);
        bool allMatch = true;
        for (size_t g = 0; g < guardCount; ++g) {
            uint8_t actual[16];
            if (!safeReadMemory(base + guards[g].rva, actual, 16) ||
                std::memcmp(actual, guards[g].expected, 16) != 0) {
                errOut = std::string("guard mismatch for ") + guards[g].name;
                allMatch = false;
                break;
            }
        }
        if (allMatch) {
            outBase = base;
            return true;
        }
    }
    if (errOut.empty()) {
        errOut = std::string("module not loaded: ") + imageSubstr;
    }
    return false;
}

bool WeChatBridge::initialize() {
    std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
    status_ = ModuleStatus{};
    mmdynBase_.store(0, std::memory_order_release);
    mmdynReady_.store(false, std::memory_order_release);
    @autoreleasepool {
        NSDictionary* info = [[NSBundle mainBundle] infoDictionary];
        NSString* sv = info[@"CFBundleShortVersionString"];
        NSString* bv = info[@"CFBundleVersion"];
        if (sv && bv) {
            status_.wechatVersion = std::string([[NSString stringWithFormat:@"%@ (%@)", sv, bv] UTF8String]);
        } else if (sv) {
            status_.wechatVersion = std::string(sv.UTF8String);
        }
    }

    std::string err;
    if (!verifyImageUUIDAndGuards("/Contents/Resources/wechat.dylib",
                                  kWeChatDylibUUID,
                                  kWeChatGuards,
                                  sizeof(kWeChatGuards) / sizeof(kWeChatGuards[0]),
                                  wechatBase_,
                                  err)) {
        // Also try matching plain "wechat.dylib" if path differs
        err.clear();
        if (!verifyImageUUIDAndGuards("wechat.dylib",
                                      kWeChatDylibUUID,
                                      kWeChatGuards,
                                      sizeof(kWeChatGuards) / sizeof(kWeChatGuards[0]),
                                      wechatBase_,
                                      err)) {
            status_.error = err;
            return false;
        }
    }
    status_.wechatLoaded = true;
    status_.wechatUUIDMatch = true;
    status_.wechatGuardsOK = true;

    // Optional: MultiMediaDyn for WXGF decoding (may load lazily by WeChat; try now & retry on demand)
    std::string mmErr;
    uintptr_t mmBaseLocal = 0;
    bool mmOk = verifyImageUUIDAndGuards("MultiMediaDyn",
                                         kMultiMediaDynUUID,
                                         kMultiMediaGuards,
                                         sizeof(kMultiMediaGuards) / sizeof(kMultiMediaGuards[0]),
                                         mmBaseLocal,
                                         mmErr);
    mmdynBase_.store(mmBaseLocal, std::memory_order_release);
    mmdynReady_.store(mmOk, std::memory_order_release);
    status_.mmdynReady = mmOk;

    // Optional: WXAIUI for embedded SILK decoder (dlopen if not yet loaded)
    std::string aiuiErr;
    if (!verifyImageUUIDAndGuards("WXAIUI.dylib",
                                  kWXAIUIUUID,
                                  kWXAIUIGuards,
                                  sizeof(kWXAIUIGuards) / sizeof(kWXAIUIGuards[0]),
                                  aiuiBase_,
                                  aiuiErr)) {
        @autoreleasepool {
            NSString* fw = [[[NSBundle mainBundle] privateFrameworksPath] stringByAppendingPathComponent:@"WXAIUI.dylib"];
            if (fw) {
                dlopen(fw.fileSystemRepresentation, RTLD_LAZY | RTLD_LOCAL);
            }
        }
        aiuiErr.clear();
        status_.silkReady = verifyImageUUIDAndGuards("WXAIUI.dylib",
                                                     kWXAIUIUUID,
                                                     kWXAIUIGuards,
                                                     sizeof(kWXAIUIGuards) / sizeof(kWXAIUIGuards[0]),
                                                     aiuiBase_,
                                                     aiuiErr);
    } else {
        status_.silkReady = true;
    }

    status_.ready = true;
    return true;
}

void WeChatBridge::releaseShared(SharedPtrRaw& sp) const {
    if (!sp.ctrl) {
        sp.ptr = nullptr;
        return;
    }
    auto* sharedOwners = reinterpret_cast<std::atomic<long>*>(reinterpret_cast<uint8_t*>(sp.ctrl) + 8);
    if (sharedOwners->fetch_sub(1, std::memory_order_acq_rel) == 0) {
        void** vtbl = *reinterpret_cast<void***>(sp.ctrl);
        using OnZeroFn = void (*)(void*);
        auto onZero = reinterpret_cast<OnZeroFn>(vtbl[2]); // offset +0x10
        onZero(sp.ctrl);
        auto* weakOwners = reinterpret_cast<std::atomic<long>*>(reinterpret_cast<uint8_t*>(sp.ctrl) + 16);
        if (weakOwners->fetch_sub(1, std::memory_order_acq_rel) == 0) {
            auto onZeroWeak = reinterpret_cast<OnZeroFn>(vtbl[3]); // offset +0x18
            onZeroWeak(sp.ctrl);
        }
    }
    sp.ptr = nullptr;
    sp.ctrl = nullptr;
}

bool WeChatBridge::runOnBusinessThread(std::function<void()> task, int timeoutMs) const {
    if (!status_.ready || !wechatBase_) return false;
    if (gOnWeChatBusinessThread) {
        task();
        return true;
    }

    using GetServiceCenterFn = void* (*)();
    auto getSC = reinterpret_cast<GetServiceCenterFn>(wechatBase_ + rva::kGetServiceCenter);
    void* sc = getSC();
    if (!sc) return false;

    SharedPtrRaw bll{};
    void* fnGetBll = reinterpret_cast<void*>(wechatBase_ + rva::kOriginalBusinessService);
    WXHLCallSret1(sc, &bll, fnGetBll);
    if (!bll.ptr) return false;

    struct SyncState {
        std::mutex mu;
        std::condition_variable cv;
        bool done = false;
        bool running = false;
        bool cancelled = false;
        std::function<void()> fn;
    };
    auto st = std::make_shared<SyncState>();
    st->fn = std::move(task);

    struct BusinessTrace {
        const char* func = "WXHeadlessExport::runOnBusinessThread";
        const char* file = "wxheadless-export";
        int64_t line = 1;
    } trace{};

    std::function<void()> wrapper = [st]() {
        std::function<void()> localFn;
        {
            std::lock_guard<std::mutex> lk(st->mu);
            if (st->cancelled) {
                st->done = true;
                st->cv.notify_all();
                return;
            }
            st->running = true;
            localFn = std::move(st->fn);
        }
        bool prev = gOnWeChatBusinessThread;
        gOnWeChatBusinessThread = true;
        if (localFn) {
            localFn();
        }
        gOnWeChatBusinessThread = prev;
        {
            std::lock_guard<std::mutex> lk(st->mu);
            st->running = false;
            st->done = true;
        }
        st->cv.notify_all();
    };

    SharedPtrRaw handle{};
    void* fnDispatch = reinterpret_cast<void*>(wechatBase_ + rva::kOriginalBind0);
    WXHLCallSret4(bll.ptr, &trace, &wrapper, reinterpret_cast<void*>(static_cast<uintptr_t>(1)), &handle, fnDispatch);

    bool finished = false;
    {
        std::unique_lock<std::mutex> lk(st->mu);
        finished = st->cv.wait_for(lk, std::chrono::milliseconds(timeoutMs), [&]() { return st->done; });
        if (!finished) {
            st->cancelled = true;
            // If BusinessLoop is already mid-execution, wait for it to finish so stack captures remain valid
            if (st->running) {
                st->cv.wait(lk, [&]() { return st->done; });
                finished = true;
            } else {
                st->fn = nullptr;
            }
        }
    }
    releaseShared(handle);
    releaseShared(bll);
    return finished;
}

bool WeChatBridge::getMessageCenter(SharedPtrRaw& outAcctSvcMgr,
                                    SharedPtrRaw& outAcctMgr,
                                    SharedPtrRaw& outMsgCenter) const {
    outAcctSvcMgr = {};
    outAcctMgr = {};
    outMsgCenter = {};
    if (!status_.ready || !wechatBase_) return false;

    void* fnAcctSvcMgr = reinterpret_cast<void*>(wechatBase_ + rva::kGetAccountServiceManager);
    WXHLCallSret0(&outAcctSvcMgr, fnAcctSvcMgr);
    if (!outAcctSvcMgr.ptr) return false;

    void* fnAcctMgr = reinterpret_cast<void*>(wechatBase_ + rva::kGetAccountManager);
    WXHLCallSret1(outAcctSvcMgr.ptr, &outAcctMgr, fnAcctMgr);
    if (!outAcctMgr.ptr) {
        releaseShared(outAcctSvcMgr);
        return false;
    }

    void* fnMsgCenter = reinterpret_cast<void*>(wechatBase_ + rva::kGetMessageCenter);
    WXHLCallSret1(outAcctMgr.ptr, &outMsgCenter, fnMsgCenter);
    if (!outMsgCenter.ptr) {
        releaseShared(outAcctMgr);
        releaseShared(outAcctSvcMgr);
        return false;
    }
    return true;
}

bool WeChatBridge::getService(uintptr_t keyRva, SharedPtrRaw& outService) const {
    outService = {};
    if (!status_.ready || !wechatBase_) return false;

    using GetServiceCenterFn = void* (*)();
    auto getSC = reinterpret_cast<GetServiceCenterFn>(wechatBase_ + rva::kGetServiceCenter);
    void* sc = getSC();
    if (!sc) return false;

    void** scVtbl = *reinterpret_cast<void***>(sc);
    void* getAcctFn = scVtbl[0x68 / 8];
    SharedPtrRaw acctMgr{};
    WXHLCallSret1(sc, &acctMgr, getAcctFn);
    if (!acctMgr.ptr) return false;

    void** acctVtbl = *reinterpret_cast<void***>(acctMgr.ptr);
    void* getRegFn = acctVtbl[0x30 / 8];
    SharedPtrRaw reg{};
    WXHLCallSret1(acctMgr.ptr, &reg, getRegFn);
    if (!reg.ptr) {
        releaseShared(acctMgr);
        return false;
    }

    // ServiceKey object is a single pointer to its vtable (keyRva)
    void* keyObj = reinterpret_cast<void*>(wechatBase_ + keyRva);
    void* fnSelect = reinterpret_cast<void*>(wechatBase_ + rva::kSelectedService);
    WXHLCallSret2(reg.ptr, &keyObj, &outService, fnSelect);

    releaseShared(reg);
    releaseShared(acctMgr);
    return outService.ptr != nullptr;
}

ModuleStatus WeChatBridge::status() const {
    ModuleStatus st;
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        st = status_;
    }
    st.mmdynReady = mmdynReady_.load(std::memory_order_acquire);
    if (st.ready) {
        bool logged = false;
        runOnBusinessThread([&]() {
            SharedPtrRaw a, b, mc;
            if (getMessageCenter(a, b, mc)) {
                logged = true;
                releaseShared(mc);
                releaseShared(b);
                releaseShared(a);
            }
        }, 5000);
        st.loggedIn = logged;
    }
    return st;
}

std::string WeChatBridge::resolveDisplayName(const std::string& username) {
    bool isReady = false;
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        isReady = status_.ready;
    }
    if (username.empty() || !isReady) return username;
    std::string result;
    runOnBusinessThread([&]() {
        SharedPtrRaw svc{};
        if (!getService(rva::kSessionServiceKey, svc)) return;

        // Call SenderPresentation(svc.ptr, const std::string& username) -> sret std::string
        alignas(16) uint8_t outStrBuf[24] = {0};
        void* fn = reinterpret_cast<void*>(wechatBase_ + rva::kSenderPresentation);
        WXHLCallSret2(svc.ptr, const_cast<std::string*>(&username), outStrBuf, fn);

        safeReadLibcxxString(reinterpret_cast<uintptr_t>(outStrBuf), result, 4096);

        // Destroy wechat.dylib-allocated std::string with wechat.dylib's own destructor!
        using StrDtorFn = void (*)(void*);
        auto strDtor = reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor);
        strDtor(outStrBuf);

        releaseShared(svc);
    }, 5000);
    return result.empty() ? username : result;
}

bool WeChatBridge::listSessions(const std::string& query,
                                size_t limit,
                                bool includeSystem,
                                bool withLastMessage,
                                std::vector<SessionInfo>& outSessions,
                                std::string& errOut) {
    outSessions.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }

        // Call SyncGetAllMessageSessionList(mc.ptr, kind, flag=true) -> sret unordered_map<string, unordered_set<int>> (40 bytes)
        // Verified from 0x31c74a0: kind=1 is ChatMessage sessions, kind=2 is Biz/system sessions (0 returns -1!).
        // Cleanup uses WeChat's own __deallocate_node(map, firstNode) @ 0x2a74590 + operator delete(buckets, bucketCount*8).
        std::unordered_set<std::string> seenIds;
        std::vector<std::string> allIds;

        auto collectFromKind = [&](uint32_t kind) {
            alignas(16) uint8_t mapBuf[48] = {0};
            void* fn = reinterpret_cast<void*>(wechatBase_ + rva::kSyncGetAllMessageSessionList);
            WXHLCallSret3(mc.ptr,
                          reinterpret_cast<void*>(static_cast<uintptr_t>(kind)),
                          reinterpret_cast<void*>(static_cast<uintptr_t>(1)),
                          mapBuf,
                          fn);

            uint64_t bucketPtr = 0, bucketCount = 0, firstNode = 0;
            std::memcpy(&bucketPtr, mapBuf + 0, 8);
            std::memcpy(&bucketCount, mapBuf + 8, 8);
            std::memcpy(&firstNode, mapBuf + 16, 8);

            uintptr_t node = static_cast<uintptr_t>(firstNode);
            size_t guard = 0;
            const size_t kMaxNodes = 200000;
            while (node != 0 && guard++ < kMaxNodes) {
                uintptr_t nextNode = 0;
                if (!safeReadValue<uintptr_t>(node, nextNode)) break;

                std::string sessionId;
                if (safeReadLibcxxString(node + 0x10, sessionId, 512) && !sessionId.empty()) {
                    if (seenIds.insert(sessionId).second) {
                        allIds.push_back(std::move(sessionId));
                    }
                }
                node = nextNode;
            }

            // Release map using WeChat's exact native deallocator (0x2a74590 + 0x680ab54)
            using DeallocNodesFn = void (*)(void*, void*);
            using OpDelSizedFn = void (*)(void*, size_t);
            auto deallocNodes = reinterpret_cast<DeallocNodesFn>(wechatBase_ + rva::kSessionMapDeallocNodes);
            auto opDel = reinterpret_cast<OpDelSizedFn>(wechatBase_ + rva::kOperatorDeleteSized);
            if (firstNode != 0) {
                deallocNodes(mapBuf, reinterpret_cast<void*>(firstNode));
            }
            if (bucketPtr != 0 && bucketCount > 0) {
                opDel(reinterpret_cast<void*>(bucketPtr), static_cast<size_t>(bucketCount) * 8);
            }
        };

        collectFromKind(1);
        if (includeSystem) {
            collectFromKind(2);
        }

        // Resolve display names and filter
        for (const auto& id : allIds) {
            bool sys = isSystemSessionId(id);
            if (!includeSystem && sys) continue;

            std::string display = resolveDisplayName(id);
            if (!query.empty()) {
                if (!containsCaseInsensitive(display, query) && !containsCaseInsensitive(id, query)) {
                    continue;
                }
            }

            SessionInfo si;
            si.id = id;
            si.displayName = display;
            si.isChatroom = (id.size() > 9 && id.compare(id.size() - 9, 9, "@chatroom") == 0);
            si.isSystem = sys;
            outSessions.push_back(std::move(si));
        }

        // Fetch last message timestamp for matched sessions (capped for responsiveness when listing hundreds)
        if (withLastMessage && outSessions.size() <= 300) {
            uint32_t nowSec = static_cast<uint32_t>(std::time(nullptr)) + 86400;
            for (auto& si : outSessions) {
                std::vector<MessageRecord> lastOne;
                std::string qErr;
                if (queryMessages(si.id, 0, nowSec, 1, 1, lastOne, qErr) && !lastOne.empty()) {
                    si.lastCreateTime = lastOne.back().createTime;
                    std::string prev = lastOne.back().text;
                    if (prev.size() > 80) prev = prev.substr(0, 80) + "...";
                    si.lastPreview = std::move(prev);
                }
            }
            std::sort(outSessions.begin(), outSessions.end(), [](const SessionInfo& x, const SessionInfo& y) {
                if (x.lastCreateTime != y.lastCreateTime) return x.lastCreateTime > y.lastCreateTime;
                return x.displayName < y.displayName;
            });
        } else {
            std::sort(outSessions.begin(), outSessions.end(), [](const SessionInfo& x, const SessionInfo& y) {
                return x.displayName < y.displayName;
            });
        }

        if (limit > 0 && outSessions.size() > limit) {
            outSessions.resize(limit);
        }

        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
        ok = true;
    }, 60000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

bool WeChatBridge::resolveSession(const std::string& chatId,
                                  const std::string& chatName,
                                  SessionInfo& outSession,
                                  std::string& errOut) {
    if (!chatId.empty()) {
        outSession = SessionInfo{};
        outSession.id = chatId;
        outSession.displayName = resolveDisplayName(chatId);
        outSession.isChatroom = (chatId.size() > 9 && chatId.compare(chatId.size() - 9, 9, "@chatroom") == 0);
        outSession.isSystem = isSystemSessionId(chatId);
        return true;
    }
    if (chatName.empty()) {
        errOut = "either chat_id or chat_name is required";
        return false;
    }
    std::vector<SessionInfo> matches;
    if (!listSessions(chatName, 50, true, false, matches, errOut)) {
        return false;
    }
    if (matches.empty()) {
        errOut = "no session matching: " + chatName;
        return false;
    }
    // Prefer exact match on displayName or id
    for (const auto& s : matches) {
        if (s.displayName == chatName || s.id == chatName) {
            outSession = s;
            return true;
        }
    }
    if (matches.size() == 1) {
        outSession = matches[0];
        return true;
    }
    // Multiple ambiguous matches: return clear error with candidates
    std::string cand;
    for (size_t i = 0; i < std::min<size_t>(matches.size(), 5); ++i) {
        if (i > 0) cand += ", ";
        cand += matches[i].displayName + " (" + matches[i].id + ")";
    }
    errOut = "multiple sessions match '" + chatName + "': " + cand + "; please pass --chat-id";
    return false;
}

bool WeChatBridge::queryAndProcessMessages(
    const std::string& sessionId,
    uint32_t sinceEpoch,
    uint32_t untilEpoch,
    uint32_t limit,
    uint32_t lastN,
    const std::function<bool(std::vector<MessageRecord>&, const std::vector<const void*>&)>& processor,
    std::string& errOut) {

    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    if (sessionId.empty()) {
        errOut = "empty session_id";
        return false;
    }

    uint32_t startSec = sinceEpoch;
    uint32_t endSec = untilEpoch;
    if (endSec == 0) {
        endSec = static_cast<uint32_t>(std::time(nullptr)) + 86400;
    }
    if (startSec > endSec) {
        errOut = "since timestamp must be <= until timestamp";
        return false;
    }

    uint32_t effectiveLimit = limit;
    if (lastN > 0) {
        effectiveLimit = lastN;
    } else if (effectiveLimit == 0) {
        effectiveLimit = 10000;
    }
    if (effectiveLimit > 50000) {
        effectiveLimit = 50000;
    }

    std::vector<MessageRecord> records;
    alignas(16) uint8_t wrapVecBuf[24] = {0};
    bool hasWrapVec = false;
    std::vector<const void*> livePtrs;
    bool queryOk = false;

    // Run WeChat native DB query & BuildCompleteMessageWrapper on WeChat's BusinessLoop thread.
    // MessageWrap (0x330 bytes, vtable 0x898c408) is required by ResolveOriginalPath,
    // ResolveAutoMediaPath, OriginalStartDownload (0x2a2efe0), and VoiceBind0 (0x37f01c4).
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }

        struct TimeIntervalRaw {
            uint32_t start;
            uint32_t end;
        } interval{startSec, endSec};

        alignas(16) uint8_t filterBuf[0x50] = {0};
        void* fnFilterCtor = reinterpret_cast<void*>(wechatBase_ + rva::kFilterCtor);
        WXHLCallSret0(filterBuf, fnFilterCtor);
        uint32_t zero = 0;
        std::memcpy(filterBuf + 0x04, &zero, 4);
        filterBuf[0x4c] = 1;

        struct RawVector {
            uintptr_t begin = 0;
            uintptr_t end = 0;
            uintptr_t cap = 0;
        } vec{};

        void* fnQuery = reinterpret_cast<void*>(wechatBase_ + rva::kSyncGetMsgListWithTimeInterval);
        WXHLCallSret5(mc.ptr,
                      const_cast<std::string*>(&sessionId),
                      &interval,
                      reinterpret_cast<void*>(static_cast<uintptr_t>(effectiveLimit)),
                      filterBuf,
                      &vec,
                      fnQuery);

        auto cleanupVec = [&]() {
            if (vec.begin != 0) {
                using DtorFn = void (*)(void*);
                using OpDelSizedFn = void (*)(void*, size_t);
                auto opDel = reinterpret_cast<OpDelSizedFn>(wechatBase_ + rva::kOperatorDeleteSized);
                for (uintptr_t p = vec.end; p > vec.begin; ) {
                    p -= core_msg::kSize;
                    void** vtbl = *reinterpret_cast<void***>(p);
                    if (vtbl && vtbl[0]) {
                        reinterpret_cast<DtorFn>(vtbl[0])(reinterpret_cast<void*>(p));
                    }
                }
                if (vec.cap > vec.begin) {
                    opDel(reinterpret_cast<void*>(vec.begin), vec.cap - vec.begin);
                }
                vec = {};
            }
        };

        bool isChatroom = (sessionId.size() > 9 && sessionId.compare(sessionId.size() - 9, 9, "@chatroom") == 0);
        std::unordered_map<std::string, std::string> nameCache;
        auto cachedName = [&](const std::string& uid) -> std::string {
            if (uid.empty()) return "";
            auto it = nameCache.find(uid);
            if (it != nameCache.end()) return it->second;
            std::string resolved = resolveDisplayName(uid);
            nameCache.emplace(uid, resolved);
            return resolved;
        };

        if (vec.begin != 0 && vec.end >= vec.begin) {
            size_t count = (vec.end - vec.begin) / core_msg::kSize;
            std::vector<MessageRecord> rawRecs;
            std::vector<uintptr_t> rawAddrs;
            rawRecs.reserve(count);
            rawAddrs.reserve(count);

            for (size_t i = 0; i < count; ++i) {
                uintptr_t cm = vec.begin + i * core_msg::kSize;
                MessageRecord rec;
                safeReadValue<uint32_t>(cm + core_msg::kType, rec.type);
                safeReadValue<uint32_t>(cm + core_msg::kSubType, rec.subType);
                safeReadValue<uint32_t>(cm + core_msg::kLocalId, rec.localId);
                safeReadValue<int64_t>(cm + core_msg::kServerId, rec.svrId);
                safeReadValue<int64_t>(cm + core_msg::kSortSeq, rec.sortSeq);
                safeReadValue<uint32_t>(cm + core_msg::kLocalType, rec.localType);
                safeReadValue<uint32_t>(cm + core_msg::kRealSenderId, rec.realSenderId);
                safeReadValue<uint32_t>(cm + core_msg::kCreateTime, rec.createTime);
                safeReadValue<uint32_t>(cm + core_msg::kStatus, rec.status);

                if (rec.type == 0 && rec.localType != 0) {
                    rec.type = rec.localType & 0xffff;
                    if (rec.subType == 0) {
                        rec.subType = (rec.localType >> 16) & 0xffff;
                    }
                }

                std::string s18, s30, s48;
                safeReadLibcxxString(cm + core_msg::kStr18, s18, 512);
                safeReadLibcxxString(cm + core_msg::kStr30, s30, 512);
                safeReadLibcxxString(cm + core_msg::kStr48, s48, 512);
                safeReadLibcxxString(cm + core_msg::kMessageContent, rec.rawContent);
                safeReadLibcxxString(cm + core_msg::kSource, rec.msgSource, 512 * 1024);

                rec.talker = !s18.empty() ? s18 : sessionId;
                std::string body = rec.rawContent;
                // In CoreMessage: str18 is fromUser, str30 is toUser, str48 is realChatUser (in chatrooms).
                // Never assign toUser (str30) as senderId!
                bool extractedFromPrefix = false;
                if (isChatroom && !body.empty()) {
                    size_t sep = body.find(":\n");
                    if (sep != std::string::npos && sep > 0 && sep < 80) {
                        std::string maybeUid = body.substr(0, sep);
                        bool validUid = true;
                        for (char c : maybeUid) {
                            if (!(std::isalnum(static_cast<unsigned char>(c)) || c == '_' || c == '-' || c == '@')) {
                                validUid = false;
                                break;
                            }
                        }
                        if (validUid) {
                            rec.senderId = maybeUid;
                            extractedFromPrefix = true;
                            body = body.substr(sep + 2);
                        }
                    }
                }
                if (rec.senderId.empty()) {
                    if (isChatroom && !s48.empty() && s48 != sessionId) {
                        rec.senderId = s48;
                    } else if (!s18.empty()) {
                        rec.senderId = s18;
                    }
                }

                if (isChatroom) {
                    // Self-sent chatroom message: fromUser != chatroomId (or toUser == chatroomId) and no "wxid:\n" prefix
                    if (!extractedFromPrefix && ((s30 == sessionId && !s18.empty() && s18 != sessionId) || rec.status == 2 || rec.status == 1 || rec.status == 5)) {
                        rec.isSelf = true;
                    }
                } else {
                    if ((s30 == sessionId && !s18.empty() && s18 != sessionId) || rec.status == 2 || rec.status == 1 || rec.status == 5) {
                        rec.isSelf = true;
                    }
                }

                if (rec.senderId.empty()) {
                    rec.senderId = rec.isSelf ? "self" : sessionId;
                }
                rec.senderName = (rec.senderId == "self") ? "Me" : cachedName(rec.senderId);

                switch (rec.type) {
                    case 1:
                        rec.text = body;
                        break;
                    case 3:
                        rec.text = "[图片]";
                        break;
                    case 34:
                        rec.text = "[语音]";
                        break;
                    case 43:
                    case 44:
                        rec.text = "[视频]";
                        break;
                    case 47:
                        rec.text = "[表情]";
                        break;
                    case 49:
                        rec.text = "[复合消息]";
                        parseAppMsgAndQuote(body, rec);
                        break;
                    case 10000:
                    case 10002:
                        rec.text = "[系统消息] " + body;
                        break;
                    default:
                        rec.text = body.empty() ? ("[消息 type=" + std::to_string(rec.type) + "]") : body;
                        break;
                }

                rawRecs.push_back(std::move(rec));
                rawAddrs.push_back(cm);
            }

            std::vector<size_t> order(rawRecs.size());
            for (size_t i = 0; i < order.size(); ++i) order[i] = i;
            std::sort(order.begin(), order.end(), [&](size_t lhs, size_t rhs) {
                const auto& aRec = rawRecs[lhs];
                const auto& bRec = rawRecs[rhs];
                if (aRec.createTime != bRec.createTime) return aRec.createTime < bRec.createTime;
                if (aRec.sortSeq != bRec.sortSeq) return aRec.sortSeq < bRec.sortSeq;
                return aRec.localId < bRec.localId;
            });

            size_t startIdx = 0;
            if (lastN > 0 && order.size() > lastN) {
                startIdx = order.size() - lastN;
            }

            bool anyNeedsMedia = false;
            if (processor) {
                for (size_t k = startIdx; k < order.size(); ++k) {
                    const auto& r = rawRecs[order[k]];
                    if (r.type == 3 || r.type == 34 || r.type == 43 || r.type == 44 ||
                        (r.type == 49 && r.subType == 6)) {
                        anyNeedsMedia = true;
                        break;
                    }
                }
            }

            // Build official MessageWrap vector (0x330 bytes/elem) from CoreMessage vector
            std::unordered_map<uint32_t, const void*> wrapByLocalId;
            std::unordered_map<int64_t, const void*> wrapBySvrId;
            std::vector<const void*> wrapByIndex;
            if (anyNeedsMedia) {
                void* fnBuildWraps = reinterpret_cast<void*>(wechatBase_ + rva::kBuildCompleteMessageWrapper);
                WXHLCallSret2(const_cast<std::string*>(&sessionId), &vec, wrapVecBuf, fnBuildWraps);
                hasWrapVec = true;

                uintptr_t wBegin = 0, wEnd = 0;
                std::memcpy(&wBegin, wrapVecBuf + 0, 8);
                std::memcpy(&wEnd, wrapVecBuf + 8, 8);
                if (wBegin && wEnd >= wBegin && ((wEnd - wBegin) % msg_wrap::kSize) == 0) {
                    size_t wCount = (wEnd - wBegin) / msg_wrap::kSize;
                    wrapByIndex.reserve(wCount);
                    for (size_t i = 0; i < wCount; ++i) {
                        uintptr_t wp = wBegin + i * msg_wrap::kSize;
                        wrapByIndex.push_back(reinterpret_cast<const void*>(wp));
                        uintptr_t innerCore = 0;
                        if (safeReadValue<uintptr_t>(wp + msg_wrap::kCoreMsgPtr, innerCore) && innerCore != 0) {
                            uint32_t lid = 0;
                            int64_t sid = 0;
                            if (safeReadValue<uint32_t>(innerCore + core_msg::kLocalId, lid) && lid != 0) {
                                wrapByLocalId[lid] = reinterpret_cast<const void*>(wp);
                            }
                            if (safeReadValue<int64_t>(innerCore + core_msg::kServerId, sid) && sid != 0) {
                                wrapBySvrId[sid] = reinterpret_cast<const void*>(wp);
                            }
                        }
                    }
                }
            }

            records.reserve(order.size() - startIdx);
            livePtrs.reserve(order.size() - startIdx);

            for (size_t k = startIdx; k < order.size(); ++k) {
                size_t idx = order[k];
                auto rec = std::move(rawRecs[idx]);
                rec.index = records.size() + 1;
                const void* wrapPtr = nullptr;
                if (anyNeedsMedia) {
                    if (rec.localId != 0) {
                        auto it = wrapByLocalId.find(rec.localId);
                        if (it != wrapByLocalId.end()) wrapPtr = it->second;
                    }
                    if (!wrapPtr && rec.svrId != 0) {
                        auto it = wrapBySvrId.find(rec.svrId);
                        if (it != wrapBySvrId.end()) wrapPtr = it->second;
                    }
                    if (!wrapPtr && idx < wrapByIndex.size() && wrapByIndex.size() == rawRecs.size()) {
                        wrapPtr = wrapByIndex[idx];
                    }
                }
                livePtrs.push_back(wrapPtr);
                records.push_back(std::move(rec));
            }
        }

        cleanupVec();
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
        queryOk = true;
    }, 60000);

    if (!dispatched) {
        if (errOut.empty()) errOut = "business loop dispatch timed out";
        return false;
    }

    bool ok = queryOk;
    if (ok && processor) {
        ok = processor(records, livePtrs);
    }

    // Release MessageWrap vector cleanly on BusinessLoop thread (matching 0x382c634..0x382c658)
    if (hasWrapVec) {
        runOnBusinessThread([&]() {
            uintptr_t wBegin = 0, wEnd = 0, wCap = 0;
            std::memcpy(&wBegin, wrapVecBuf + 0, 8);
            std::memcpy(&wEnd, wrapVecBuf + 8, 8);
            std::memcpy(&wCap, wrapVecBuf + 16, 8);
            if (wBegin != 0) {
                using WrapDtorFn = void (*)(void*);
                using OpDelSizedFn = void (*)(void*, size_t);
                auto wrapDtor = reinterpret_cast<WrapDtorFn>(wechatBase_ + rva::kMessageWrapDtor);
                auto opDel = reinterpret_cast<OpDelSizedFn>(wechatBase_ + rva::kOperatorDeleteSized);
                if (wEnd > wBegin && ((wEnd - wBegin) % msg_wrap::kSize) == 0) {
                    for (uintptr_t p = wEnd; p > wBegin; ) {
                        p -= msg_wrap::kSize;
                        wrapDtor(reinterpret_cast<void*>(p));
                    }
                }
                if (wCap > wBegin) {
                    opDel(reinterpret_cast<void*>(wBegin), static_cast<size_t>(wCap - wBegin));
                }
            }
        }, 15000);
    }
    return ok;
}

bool WeChatBridge::queryMessages(const std::string& sessionId,
                                 uint32_t sinceEpoch,
                                 uint32_t untilEpoch,
                                 uint32_t limit,
                                 uint32_t lastN,
                                 std::vector<MessageRecord>& outMessages,
                                 std::string& errOut) {
    outMessages.clear();
    return queryAndProcessMessages(
        sessionId, sinceEpoch, untilEpoch, limit, lastN,
        [&](std::vector<MessageRecord>& recs, const std::vector<const void*>&) {
            outMessages = std::move(recs);
            return true;
        },
        errOut);
}

bool WeChatBridge::decodeWxgf(const uint8_t* wxgfData,
                              size_t wxgfLen,
                              std::vector<uint8_t>& outBytes,
                              std::string& outExt,
                              std::string& errOut) const {
    outBytes.clear();
    outExt.clear();

    uintptr_t mmBase = mmdynBase_.load(std::memory_order_acquire);
    if (!mmBase) {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        mmBase = mmdynBase_.load(std::memory_order_acquire);
        if (!mmBase) {
            // Lazy retry in case MultiMediaDyn loaded after constructor
            std::string tmpErr;
            if (const_cast<WeChatBridge*>(this)->verifyImageUUIDAndGuards(
                    "MultiMediaDyn", kMultiMediaDynUUID,
                    kMultiMediaGuards, sizeof(kMultiMediaGuards) / sizeof(kMultiMediaGuards[0]),
                    mmBase, tmpErr)) {
                mmdynBase_.store(mmBase, std::memory_order_release);
                mmdynReady_.store(true, std::memory_order_release);
            }
        }
    }
    if (!mmBase) {
        errOut = "MultiMediaDyn WXGF decoder unavailable";
        return false;
    }

    using WxgfDecodeFn = int (*)(uint8_t*, uint64_t, void**, int*, int, void*, void*, void*, int);
    auto decodeFn = reinterpret_cast<WxgfDecodeFn>(mmBase + rva::kWxgfDecode);
    void* decodedPtr = nullptr;
    int decodedLen = 0;
    int rc = decodeFn(const_cast<uint8_t*>(wxgfData),
                      static_cast<uint64_t>(wxgfLen),
                      &decodedPtr,
                      &decodedLen,
                      0, nullptr, nullptr, nullptr, 0);
    if (rc != 0 || !decodedPtr || decodedLen <= 0 || decodedLen > 128 * 1024 * 1024) {
        if (decodedPtr) free(decodedPtr);
        errOut = "wxgf decode failed rc=" + std::to_string(rc);
        return false;
    }
    outBytes.assign(static_cast<const uint8_t*>(decodedPtr),
                    static_cast<const uint8_t*>(decodedPtr) + decodedLen);
    free(decodedPtr);
    outExt = detectImageExt(outBytes.data(), outBytes.size());
    if (outExt == "bin" || outExt == "wxgf") {
        outExt = "jpg";
    }
    return true;
}

bool WeChatBridge::decodeSilkToWav(const uint8_t* silkData,
                                   size_t silkLen,
                                   std::vector<uint8_t>& outWav,
                                   std::string& errOut) const {
    outWav.clear();
    if (!aiuiBase_) {
        errOut = "WXAIUI SILK decoder unavailable";
        return false;
    }
    if (!silkData || silkLen < 12) {
        errOut = "voice payload too short";
        return false;
    }

    // Locate "#!SILK_V3" header (WeChat often prepends a single 0x02 byte)
    size_t pos = 0;
    if (silkLen >= 10 && silkData[0] == 0x02 && std::memcmp(silkData + 1, "#!SILK_V3", 9) == 0) {
        pos = 10;
    } else if (silkLen >= 9 && std::memcmp(silkData, "#!SILK_V3", 9) == 0) {
        pos = 9;
    } else {
        errOut = "not a SILK_V3 voice stream";
        return false;
    }

    using SilkCreateFn = void* (*)();
    using SilkDestroyFn = void (*)(void*);
    using SilkDecodePacketFn = int (*)(void*, const uint8_t*, int, int16_t*, int);
    auto silkCreate = reinterpret_cast<SilkCreateFn>(aiuiBase_ + rva::kSilkCreate);
    auto silkDestroy = reinterpret_cast<SilkDestroyFn>(aiuiBase_ + rva::kSilkDestroy);
    auto silkDecodePacket = reinterpret_cast<SilkDecodePacketFn>(aiuiBase_ + rva::kSilkDecodePacket);

    void* dec = silkCreate();
    if (!dec) {
        errOut = "wxai_silk_create failed";
        return false;
    }

    std::vector<int16_t> pcm;
    pcm.reserve(16000 * 10);
    int16_t frameBuf[2048];
    const size_t kMaxSamples = 16000 * 300; // 5 min cap

    while (pos + 2 <= silkLen && pcm.size() < kMaxSamples) {
        int16_t pktLen = 0;
        std::memcpy(&pktLen, silkData + pos, 2);
        pos += 2;
        if (pktLen <= 0) break; // -1 end marker
        if (pktLen > 1024 || pos + static_cast<size_t>(pktLen) > silkLen) break;
        int samples = silkDecodePacket(dec, silkData + pos, pktLen, frameBuf, 2048);
        pos += static_cast<size_t>(pktLen);
        if (samples > 0 && samples <= 2048) {
            pcm.insert(pcm.end(), frameBuf, frameBuf + samples);
        }
    }
    silkDestroy(dec);

    if (pcm.empty()) {
        errOut = "SILK decoded 0 audio samples";
        return false;
    }
    buildWavFromPcm16(pcm, 16000, outWav);
    return true;
}

bool WeChatBridge::extractVoiceBytes(const void* liveCoreMsg,
                                     int timeoutMs,
                                     std::vector<uint8_t>& outBytes,
                                     std::string& errOut) {
    outBytes.clear();
    if (!liveCoreMsg || !status_.ready) {
        errOut = "invalid core message";
        return false;
    }

    struct SharedPair {
        void* first = nullptr;
        void* second = nullptr;
    };
    struct SourceTrace {
        const char* file = "WXHeadlessExport";
        const char* func = "extractVoiceBytes";
        int line = 1;
        int pad = 0;
    } trace{};

    struct WaitState {
        std::mutex mu;
        std::condition_variable cv;
        bool done = false;
        std::vector<uint8_t> bytes;
    };
    auto state = std::make_shared<WaitState>();

    SharedPtrRaw voiceSvc{};
    alignas(16) uint8_t futureBuf[64] = {0};
    alignas(16) uint8_t handleBuf[64] = {0};
    bool started = false;

    runOnBusinessThread([&]() {
        if (!getService(rva::kMessageServiceKey, voiceSvc)) {
            errOut = "MessageService unavailable";
            return;
        }
        void* fnBind0 = reinterpret_cast<void*>(wechatBase_ + rva::kVoiceBind0);
        WXHLCallSret2(voiceSvc.ptr, const_cast<void*>(liveCoreMsg), futureBuf, fnBind0);

        std::function<void(const SharedPair&)> onComplete = [state](const SharedPair& pair) {
            std::vector<uint8_t> captured;
            if (pair.first) {
                std::string raw;
                if (safeReadLibcxxString(reinterpret_cast<uintptr_t>(pair.first), raw, 32 * 1024 * 1024)) {
                    captured.assign(raw.begin(), raw.end());
                }
            }
            {
                std::lock_guard<std::mutex> lk(state->mu);
                state->bytes = std::move(captured);
                state->done = true;
            }
            state->cv.notify_all();
        };
        std::function<void()> empty1;
        std::function<void()> empty2;

        void* fnBind1 = reinterpret_cast<void*>(wechatBase_ + rva::kVoiceBind1);
        WXHLCallSret5(futureBuf, &onComplete, &empty1, &empty2, &trace, handleBuf, fnBind1);
        started = true;
    }, 10000);

    if (!started) {
        if (errOut.empty()) errOut = "voice fetch dispatch failed";
        return false;
    }

    // Wait on IPC thread (never blocks BusinessLoop thread!)
    {
        std::unique_lock<std::mutex> lk(state->mu);
        state->cv.wait_for(lk, std::chrono::milliseconds(timeoutMs), [&]() { return state->done; });
    }

    // Clean up native handles on BusinessLoop thread
    runOnBusinessThread([&]() {
        using CleanupFn = void (*)(void*);
        auto cleanHandle = reinterpret_cast<CleanupFn>(wechatBase_ + rva::kVoiceBind3);
        auto cleanFuture = reinterpret_cast<CleanupFn>(wechatBase_ + rva::kVoiceBind2);
        cleanHandle(handleBuf);
        cleanFuture(futureBuf);
        releaseShared(voiceSvc);
    }, 10000);

    std::lock_guard<std::mutex> lk(state->mu);
    if (!state->done) {
        errOut = "voice fetch timed out";
        return false;
    }
    if (state->bytes.empty()) {
        errOut = "voice payload empty";
        return false;
    }
    outBytes = std::move(state->bytes);
    return true;
}

bool WeChatBridge::fetchOriginalFile(const void* liveCoreMsg,
                                     uint32_t msgType,
                                     uint32_t downloadKind,
                                     bool downloadMissing,
                                     int timeoutMs,
                                     std::string& outPath,
                                     bool& outDownloaded,
                                     std::string& errOut) {
    outPath.clear();
    outDownloaded = false;

    auto resolvePathKind = [&](uint32_t kind) -> std::string {
        std::string p;
        runOnBusinessThread([&]() {
            alignas(16) uint8_t strBuf[24] = {0};
            void* fn = reinterpret_cast<void*>(wechatBase_ + rva::kResolveOriginalPath);
            WXHLCallSret2(const_cast<void*>(liveCoreMsg),
                          reinterpret_cast<void*>(static_cast<uintptr_t>(kind)),
                          strBuf,
                          fn);
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(strBuf), p, 4096);
            using StrDtorFn = void (*)(void*);
            reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor)(strBuf);
        }, 5000);
        return p;
    };

    auto resolveAuto = [&]() -> std::string {
        std::string p;
        runOnBusinessThread([&]() {
            alignas(16) uint8_t strBuf[24] = {0};
            void* fn = reinterpret_cast<void*>(wechatBase_ + rva::kResolveAutoMediaPath);
            WXHLCallSret1(const_cast<void*>(liveCoreMsg), strBuf, fn);
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(strBuf), p, 4096);
            using StrDtorFn = void (*)(void*);
            reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor)(strBuf);
        }, 5000);
        return p;
    };

    auto existsNonEmpty = [](const std::string& p) -> bool {
        if (p.empty()) return false;
        struct stat st{};
        return stat(p.c_str(), &st) == 0 && S_ISREG(st.st_mode) && st.st_size > 0;
    };

    std::vector<uint32_t> tryKinds;
    if (msgType == 3) {
        tryKinds = {3, 1, 2};
    } else if (msgType == 43 || msgType == 44) {
        tryKinds = {33, 32};
    } else if (downloadKind > 0) {
        tryKinds = {downloadKind};
    }

    for (uint32_t k : tryKinds) {
        std::string p = resolvePathKind(k);
        if (existsNonEmpty(p)) {
            outPath = p;
            return true;
        }
    }
    std::string autoP = resolveAuto();
    if (existsNonEmpty(autoP)) {
        outPath = autoP;
        return true;
    }

    if (!downloadMissing) {
        errOut = "media not downloaded locally (download_missing_media=false)";
        return false;
    }

    // Trigger WeChat native download on BusinessLoop thread via 0x2a2efe0(mc, MessageWrap*, kind, 200, &oneFlag)
    SharedPtrRaw a, b, mc, dlTask;
    bool dlStarted = false;
    runOnBusinessThread([&]() {
        if (!getMessageCenter(a, b, mc)) {
            errOut = "MessageCenter unavailable for download";
            return;
        }
        uint32_t oneFlag = 1;
        uint32_t reqKind = (msgType == 3) ? 1 : ((msgType == 43 || msgType == 44) ? 33 : downloadKind);
        void* fnStartDl = reinterpret_cast<void*>(wechatBase_ + rva::kOriginalStartDownload);
        WXHLCallSret5(mc.ptr,
                      const_cast<void*>(liveCoreMsg),
                      reinterpret_cast<void*>(static_cast<uintptr_t>(reqKind)),
                      reinterpret_cast<void*>(static_cast<uintptr_t>(200)),
                      &oneFlag,
                      &dlTask,
                      fnStartDl);
        dlStarted = (dlTask.ptr != nullptr);
    }, 10000);

    if (dlStarted) {
        using StatusFn = uint32_t (*)(void*);
        auto statusFn = reinterpret_cast<StatusFn>(wechatBase_ + rva::kOriginalStatusCheck);
        auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeoutMs);
        while (std::chrono::steady_clock::now() < deadline) {
            for (uint32_t k : tryKinds) {
                std::string p = resolvePathKind(k);
                if (existsNonEmpty(p)) {
                    outPath = p;
                    outDownloaded = true;
                    break;
                }
            }
            if (!outPath.empty()) break;
            std::string pAuto = resolveAuto();
            if (existsNonEmpty(pAuto)) {
                outPath = pAuto;
                outDownloaded = true;
                break;
            }
            uint32_t st = 0;
            runOnBusinessThread([&]() {
                if (dlTask.ptr) st = statusFn(dlTask.ptr);
            }, 5000);
            if (st >= 3) {
                std::this_thread::sleep_for(std::chrono::milliseconds(150));
                break;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(150));
        }
    }

    runOnBusinessThread([&]() {
        releaseShared(dlTask);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 10000);

    if (outPath.empty()) {
        for (uint32_t k : tryKinds) {
            std::string p = resolvePathKind(k);
            if (existsNonEmpty(p)) {
                outPath = p;
                outDownloaded = true;
                return true;
            }
        }
        std::string pAuto = resolveAuto();
        if (existsNonEmpty(pAuto)) {
            outPath = pAuto;
            outDownloaded = true;
            return true;
        }
        if (errOut.empty()) {
            errOut = "media download timed out or unavailable on server";
        }
        return false;
    }
    return true;
}

bool WeChatBridge::readLogicalFile(const std::string& path, std::vector<uint8_t>& outBytes) const {
    outBytes.clear();
    if (path.empty() || !wechatBase_) return false;
    bool ok = false;
    runOnBusinessThread([&]() {
        using LogicalReadFn = int (*)(const std::string*, void*);
        auto readFn = reinterpret_cast<LogicalReadFn>(wechatBase_ + rva::kLogicalReadFile);
        alignas(16) uint8_t outStrBuf[24] = {0};
        int rc = readFn(&path, outStrBuf);
        std::string tmp;
        if (rc != 0 && safeReadLibcxxString(reinterpret_cast<uintptr_t>(outStrBuf), tmp, 256 * 1024 * 1024) && !tmp.empty()) {
            outBytes.assign(reinterpret_cast<const uint8_t*>(tmp.data()),
                            reinterpret_cast<const uint8_t*>(tmp.data()) + tmp.size());
            ok = true;
        }
        using StrDtorFn = void (*)(void*);
        reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor)(outStrBuf);
    }, 15000);
    return ok;
}

bool WeChatBridge::extractMedia(const MessageRecord& msg,
                                const void* liveCoreMsg,
                                const MediaExtractOptions& opts,
                                ExtractedMedia& outMedia) {
    outMedia = ExtractedMedia{};
    if (!opts.includeMedia || !liveCoreMsg) return false;

    auto isWeChatV2Encrypted = [](const std::vector<uint8_t>& b) -> bool {
        return b.size() >= 6 &&
               b[0] == 0x07 && b[1] == 0x08 &&
               b[2] == 'V'  && b[3] == '2'  &&
               b[4] == 0x08 && b[5] == 0x07;
    };

    if (msg.type == 3) {
        outMedia.kind = "image";
        std::string path, err;
        bool downloaded = false;
        if (!fetchOriginalFile(liveCoreMsg, 3, 1, opts.downloadMissing, opts.perMediaTimeoutMs, path, downloaded, err)) {
            outMedia.sourceStatus = "missing";
            outMedia.error = err;
            return false;
        }
        // Prefer WeChat's native logical file reader (0x40bd384) to transparently decrypt V2 .dat images
        if (!readLogicalFile(path, outMedia.originalBytes)) {
            if (!readRegularFile(path, outMedia.originalBytes)) {
                outMedia.sourceStatus = "error";
                outMedia.error = "failed reading image file: " + path;
                return false;
            }
        }
        outMedia.originalExt = detectImageExt(outMedia.originalBytes.data(), outMedia.originalBytes.size());
        outMedia.sourceStatus = downloaded ? "downloaded" : "ok";

        // If WXGF, decode to viewable PNG/JPEG while keeping original WXGF bytes for full traceability
        if (outMedia.originalExt == "wxgf") {
            std::string decErr;
            if (decodeWxgf(outMedia.originalBytes.data(), outMedia.originalBytes.size(),
                           outMedia.viewableBytes, outMedia.viewableExt, decErr)) {
                outMedia.hasSeparateViewable = true;
            } else {
                outMedia.error = "wxgf_decode_failed: " + decErr;
            }
        }
        return true;
    }

    if (msg.type == 34) {
        outMedia.kind = "voice";
        std::string err;
        if (!extractVoiceBytes(liveCoreMsg, opts.perMediaTimeoutMs, outMedia.originalBytes, err)) {
            outMedia.sourceStatus = "missing";
            outMedia.error = err;
            return false;
        }
        bool isOpusRaw = outMedia.originalBytes.size() >= 12 &&
                         std::memcmp(outMedia.originalBytes.data(), "#!OPUS_RAW_V1", 13 <= outMedia.originalBytes.size() ? 13 : 12) == 0;
        outMedia.originalExt = isOpusRaw ? "opus" : "silk";
        outMedia.sourceStatus = "ok";

        if (isOpusRaw) {
            outMedia.error = "opus_raw_v1_source_preserved";
            return true;
        }

        // Decode SILK to standard 16kHz PCM WAV (playable + ready for Apple Speech)
        std::string decErr;
        if (decodeSilkToWav(outMedia.originalBytes.data(), outMedia.originalBytes.size(),
                            outMedia.viewableBytes, decErr)) {
            outMedia.viewableExt = "wav";
            outMedia.hasSeparateViewable = true;
        } else {
            outMedia.error = "silk_decode_failed: " + decErr;
        }
        return true;
    }

    if (msg.type == 43 || msg.type == 44) {
        outMedia.kind = "video";
        std::string path, err;
        bool downloaded = false;
        if (!fetchOriginalFile(liveCoreMsg, msg.type, 33, opts.downloadMissing, opts.perMediaTimeoutMs, path, downloaded, err)) {
            outMedia.sourceStatus = "missing";
            outMedia.error = err;
            return false;
        }
        if (!readRegularFile(path, outMedia.originalBytes)) {
            outMedia.sourceStatus = "error";
            outMedia.error = "failed reading video file: " + path;
            return false;
        }
        if (isWeChatV2Encrypted(outMedia.originalBytes)) {
            std::vector<uint8_t> decrypted;
            if (readLogicalFile(path, decrypted)) {
                outMedia.originalBytes = std::move(decrypted);
            }
        }
        outMedia.originalExt = "mp4";
        outMedia.sourceStatus = downloaded ? "downloaded" : "ok";
        return true;
    }

    if (msg.type == 49 && msg.subType == 6) {
        outMedia.kind = "file";
        std::string path, err;
        bool downloaded = false;
        if (!fetchOriginalFile(liveCoreMsg, 49, 103, opts.downloadMissing, opts.perMediaTimeoutMs, path, downloaded, err)) {
            outMedia.sourceStatus = "missing";
            outMedia.error = err;
            return false;
        }
        if (!readRegularFile(path, outMedia.originalBytes)) {
            outMedia.sourceStatus = "error";
            outMedia.error = "failed reading attachment file: " + path;
            return false;
        }
        if (isWeChatV2Encrypted(outMedia.originalBytes)) {
            std::vector<uint8_t> decrypted;
            if (readLogicalFile(path, decrypted)) {
                outMedia.originalBytes = std::move(decrypted);
            }
        }
        outMedia.originalFilename = msg.appTitle;
        std::string ext = "bin";
        size_t dot = msg.appTitle.rfind('.');
        if (dot != std::string::npos && dot + 1 < msg.appTitle.size() && msg.appTitle.size() - dot <= 12) {
            ext = msg.appTitle.substr(dot + 1);
        }
        outMedia.originalExt = ext;
        outMedia.sourceStatus = downloaded ? "downloaded" : "ok";
        return true;
    }

    return false;
}

bool WeChatBridge::sendTextMessage(const std::string& chatId,
                                   const std::string& text,
                                   std::string& errOut) {
    errOut.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    if (chatId.empty()) {
        errOut = "empty chat_id";
        return false;
    }
    if (text.empty() || text.size() > 4000 || text.find('\0') != std::string::npos) {
        errOut = "invalid text payload (must be 1..4000 UTF-8 bytes without NUL)";
        return false;
    }

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }

        // 1. Construct official SendMessageData (0x5d8 bytes) via MakeSendMsgData (0x693c44)
        SharedPtrRaw sendData{};
        void* fnMakeSend = reinterpret_cast<void*>(wechatBase_ + rva::kMakeSendMsgData);
        WXHLCallSret0(&sendData, fnMakeSend);
        if (!sendData.ptr) {
            releaseShared(mc);
            releaseShared(b);
            releaseShared(a);
            errOut = "MakeSendMsgData returned null";
            return;
        }

        // 2. Populate type=1 (plain text), toUser (+0x90), text (+0x5a8) using wechat.dylib's own allocator
        auto* rawBase = reinterpret_cast<uint8_t*>(sendData.ptr);
        uint32_t msgType = 1;
        std::memcpy(rawBase + send_msg::kType, &msgType, sizeof(msgType));

        using StrAssignInitFn = void* (*)(void*, const char*, size_t);
        auto assignInit = reinterpret_cast<StrAssignInitFn>(wechatBase_ + rva::kStdStringAssignInit);
        assignInit(rawBase + send_msg::kToUser, chatId.data(), chatId.size());
        assignInit(rawBase + send_msg::kTextContent, text.data(), text.size());

        // 3. Call MessageCenter::SendMessage(mc.ptr, &sendData) -> sret SendResultRaw
        struct alignas(16) SendResultRaw {
            uint32_t errType = 0;       // +0x00
            uint32_t errCode = 0;       // +0x04
            uint8_t  errMsgBuf[24]{};   // +0x08..+0x1f (wechat std::string)
            SharedPtrRaw sentObj{};     // +0x20..+0x2f (shared_ptr)
            uint8_t  pad[16]{};         // +0x30..+0x3f
        } res{};

        void* fnSend = reinterpret_cast<void*>(wechatBase_ + rva::kSendMessageSync);
        WXHLCallSret2(mc.ptr, &sendData, &res, fnSend);

        if (res.errType == 0 && res.errCode == 0) {
            ok = true;
        } else {
            std::string nativeMsg;
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(res.errMsgBuf), nativeMsg, 1024);
            errOut = "wechat_send_failed: type=" + std::to_string(res.errType) +
                     " code=" + std::to_string(res.errCode) +
                     (nativeMsg.empty() ? "" : (" msg=" + nativeMsg));
        }

        // 4. Clean up all wechat.dylib-owned objects in reverse order
        releaseShared(res.sentObj);
        using StrDtorFn = void (*)(void*);
        reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor)(res.errMsgBuf);
        releaseShared(sendData);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 15000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

bool WeChatBridge::sendVoiceMessage(const std::string& chatId,
                                    const std::vector<uint8_t>& silkBytes,
                                    uint32_t durationMs,
                                    std::string& errOut) {
    errOut.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    if (chatId.empty()) {
        errOut = "empty chat_id";
        return false;
    }
    if (silkBytes.size() < 12 || silkBytes.size() > 512 * 1024) {
        errOut = "invalid voice payload size (must be 12..524288 bytes)";
        return false;
    }
    bool validSilk = (silkBytes.size() >= 10 && silkBytes[0] == 0x02 &&
                      std::memcmp(silkBytes.data() + 1, "#!SILK_V3", 9) == 0) ||
                     (silkBytes.size() >= 9 &&
                      std::memcmp(silkBytes.data(), "#!SILK_V3", 9) == 0);
    if (!validSilk) {
        errOut = "invalid voice payload header (expected SILK_V3)";
        return false;
    }
    if (durationMs < 1000 || durationMs > 60000) {
        errOut = "invalid duration_ms (must be 1000..60000)";
        return false;
    }

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }

        using StrAssignInitFn = void* (*)(void*, const char*, size_t);
        using StrDtorFn = void (*)(void*);
        auto assignInit = reinterpret_cast<StrAssignInitFn>(wechatBase_ + rva::kStdStringAssignInit);
        auto strDtor = reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor);

        // Build wechat.dylib-owned std::strings so both SSO and heap allocations match its allocator
        alignas(16) uint8_t toUserBuf[24]{};
        alignas(16) uint8_t voiceBuf[24]{};
        assignInit(toUserBuf, chatId.data(), chatId.size());
        assignInit(voiceBuf, reinterpret_cast<const char*>(silkBytes.data()), silkBytes.size());

        // Matches WeChat 4.2.1.99 0x914b98..0x914bc8 exact VoiceExtra layout (48 bytes)
        struct alignas(16) VoiceExtraRaw {
            uint32_t voiceFormat = 4;     // +0x00: 4 = SILK_V3
            uint32_t field04 = 3;         // +0x04: 3
            uint32_t timeoutMs = 30000;   // +0x08: 30000ms (const @ 0x7545880)
            uint32_t field0c = 0;         // +0x0c: 0
            uint8_t  flag10 = 0;          // +0x10: 0
            uint8_t  pad11[7]{};          // +0x11..+0x17
            uint8_t  emptyStr[24]{};      // +0x18..+0x2f (empty wechat std::string)
        } extra{};
        uint32_t dur = durationMs;
        uint64_t dummyArg0 = 0;

        SharedPtrRaw sendData{};
        void* fnMakeVoice = reinterpret_cast<void*>(wechatBase_ + rva::kMakeVoiceSendMsgData);
        WXHLCallSret5(&dummyArg0, toUserBuf, voiceBuf, &dur, &extra, &sendData, fnMakeVoice);

        if (!sendData.ptr) {
            strDtor(voiceBuf);
            strDtor(toUserBuf);
            releaseShared(mc);
            releaseShared(b);
            releaseShared(a);
            errOut = "MakeVoiceSendMsgData returned null";
            return;
        }

        // Set message type = 34 (0x22 = voice), matching 0x3b88dfc..0x3b88e00
        auto* rawBase = reinterpret_cast<uint8_t*>(sendData.ptr);
        uint32_t msgType = 34;
        std::memcpy(rawBase + send_msg::kType, &msgType, sizeof(msgType));

        struct alignas(16) SendResultRaw {
            uint32_t errType = 0;
            uint32_t errCode = 0;
            uint8_t  errMsgBuf[24]{};
            SharedPtrRaw sentObj{};
            uint8_t  pad[16]{};
        } res{};

        void* fnSend = reinterpret_cast<void*>(wechatBase_ + rva::kSendMessageSync);
        WXHLCallSret2(mc.ptr, &sendData, &res, fnSend);

        if (res.errType == 0 && res.errCode == 0) {
            ok = true;
        } else {
            std::string nativeMsg;
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(res.errMsgBuf), nativeMsg, 1024);
            errOut = "wechat_send_voice_failed: type=" + std::to_string(res.errType) +
                     " code=" + std::to_string(res.errCode) +
                     (nativeMsg.empty() ? "" : (" msg=" + nativeMsg));
        }

        releaseShared(res.sentObj);
        strDtor(res.errMsgBuf);
        releaseShared(sendData);
        strDtor(voiceBuf);
        strDtor(toUserBuf);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 30000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

bool WeChatBridge::sendImageMessage(const std::string& chatId,
                                    const std::string& imagePath,
                                    std::string& errOut) {
    errOut.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    struct stat st{};
    if (chatId.empty() || imagePath.empty() || ::stat(imagePath.c_str(), &st) != 0 ||
        !S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > 50LL * 1024 * 1024) {
        errOut = "invalid image file or size (must be regular file 1B..50MB)";
        return false;
    }

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }
        SharedPtrRaw sendData{};
        void* fnMake = reinterpret_cast<void*>(wechatBase_ + rva::kMakeImageSendMsgData);
        WXHLCallSret0(&sendData, fnMake);
        if (!sendData.ptr) {
            releaseShared(mc);
            releaseShared(b);
            releaseShared(a);
            errOut = "MakeImageSendMsgData returned null";
            return;
        }

        using StrAssignInitFn = void* (*)(void*, const char*, size_t);
        using StrDtorFn = void (*)(void*);
        auto assignInit = reinterpret_cast<StrAssignInitFn>(wechatBase_ + rva::kStdStringAssignInit);
        auto strDtor = reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor);
        auto setWeChatStr = [&](uint8_t* fieldPtr, const std::string& val) {
            strDtor(fieldPtr);
            std::memset(fieldPtr, 0, 24);
            assignInit(fieldPtr, val.data(), val.size());
        };

        auto* rawBase = reinterpret_cast<uint8_t*>(sendData.ptr);
        uint32_t msgType = 3;
        std::memcpy(rawBase + send_msg::kType, &msgType, sizeof(msgType));
        setWeChatStr(rawBase + send_msg::kToUser, chatId);
        setWeChatStr(rawBase + send_msg::kMediaPath, imagePath);

        struct alignas(16) SendResultRaw {
            uint32_t errType = 0;
            uint32_t errCode = 0;
            uint8_t  errMsgBuf[24]{};
            SharedPtrRaw sentObj{};
            uint8_t  pad[16]{};
        } res{};
        void* fnSend = reinterpret_cast<void*>(wechatBase_ + rva::kSendMessageSync);
        WXHLCallSret2(mc.ptr, &sendData, &res, fnSend);

        if (res.errType == 0 && res.errCode == 0) {
            ok = true;
        } else {
            std::string nativeMsg;
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(res.errMsgBuf), nativeMsg, 1024);
            errOut = "wechat_send_image_failed: type=" + std::to_string(res.errType) +
                     " code=" + std::to_string(res.errCode) +
                     (nativeMsg.empty() ? "" : (" msg=" + nativeMsg));
        }

        releaseShared(res.sentObj);
        strDtor(res.errMsgBuf);
        releaseShared(sendData);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 30000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

bool WeChatBridge::sendVideoMessage(const std::string& chatId,
                                    const std::string& videoPath,
                                    const std::string& thumbPath,
                                    uint32_t durationSec,
                                    std::string& errOut) {
    errOut.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    struct stat st{};
    if (chatId.empty() || videoPath.empty() || ::stat(videoPath.c_str(), &st) != 0 ||
        !S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > 200LL * 1024 * 1024) {
        errOut = "invalid video file or size (must be regular file 1B..200MB)";
        return false;
    }
    if (!thumbPath.empty()) {
        struct stat tst{};
        if (::stat(thumbPath.c_str(), &tst) != 0 || !S_ISREG(tst.st_mode) ||
            tst.st_size <= 0 || tst.st_size > 10LL * 1024 * 1024) {
            errOut = "invalid video thumbnail file";
            return false;
        }
    }
    if (durationSec < 1 || durationSec > 3600) {
        errOut = "invalid duration_sec (must be 1..3600)";
        return false;
    }

    std::string baseName = videoPath;
    size_t slash = baseName.rfind('/');
    if (slash != std::string::npos) baseName = baseName.substr(slash + 1);
    uint64_t fileSize = static_cast<uint64_t>(st.st_size);

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }
        SharedPtrRaw sendData{};
        void* fnMake = reinterpret_cast<void*>(wechatBase_ + rva::kMakeVideoSendMsgData);
        WXHLCallSret0(&sendData, fnMake);
        if (!sendData.ptr) {
            releaseShared(mc);
            releaseShared(b);
            releaseShared(a);
            errOut = "MakeVideoSendMsgData returned null";
            return;
        }

        using StrAssignInitFn = void* (*)(void*, const char*, size_t);
        using StrDtorFn = void (*)(void*);
        auto assignInit = reinterpret_cast<StrAssignInitFn>(wechatBase_ + rva::kStdStringAssignInit);
        auto strDtor = reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor);
        auto setWeChatStr = [&](uint8_t* fieldPtr, const std::string& val) {
            strDtor(fieldPtr);
            std::memset(fieldPtr, 0, 24);
            assignInit(fieldPtr, val.data(), val.size());
        };

        auto* rawBase = reinterpret_cast<uint8_t*>(sendData.ptr);
        uint32_t msgType = 43;
        uint8_t rawFlag = 1;
        std::memcpy(rawBase + send_msg::kType, &msgType, sizeof(msgType));
        std::memcpy(rawBase + send_msg::kFileSize, &fileSize, sizeof(fileSize));
        std::memcpy(rawBase + send_msg::kVideoRawFlag, &rawFlag, sizeof(rawFlag));
        std::memcpy(rawBase + send_msg::kVideoDuration, &durationSec, sizeof(durationSec));
        setWeChatStr(rawBase + send_msg::kToUser, chatId);
        setWeChatStr(rawBase + send_msg::kMediaPath, videoPath);
        setWeChatStr(rawBase + send_msg::kFileName, baseName);
        if (!thumbPath.empty()) {
            setWeChatStr(rawBase + send_msg::kVideoThumbPath, thumbPath);
        }

        struct alignas(16) SendResultRaw {
            uint32_t errType = 0;
            uint32_t errCode = 0;
            uint8_t  errMsgBuf[24]{};
            SharedPtrRaw sentObj{};
            uint8_t  pad[16]{};
        } res{};
        void* fnSend = reinterpret_cast<void*>(wechatBase_ + rva::kSendMessageSync);
        WXHLCallSret2(mc.ptr, &sendData, &res, fnSend);

        if (res.errType == 0 && res.errCode == 0) {
            ok = true;
        } else {
            std::string nativeMsg;
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(res.errMsgBuf), nativeMsg, 1024);
            errOut = "wechat_send_video_failed: type=" + std::to_string(res.errType) +
                     " code=" + std::to_string(res.errCode) +
                     (nativeMsg.empty() ? "" : (" msg=" + nativeMsg));
        }

        releaseShared(res.sentObj);
        strDtor(res.errMsgBuf);
        releaseShared(sendData);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 60000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

bool WeChatBridge::sendFileMessage(const std::string& chatId,
                                   const std::string& filePath,
                                   const std::string& fileName,
                                   std::string& errOut) {
    errOut.clear();
    {
        std::lock_guard<std::recursive_mutex> lk(bridgeMutex_);
        if (!status_.ready) {
            errOut = "headless bridge not ready: " + status_.error;
            return false;
        }
    }
    struct stat st{};
    if (chatId.empty() || filePath.empty() || ::stat(filePath.c_str(), &st) != 0 ||
        !S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > 200LL * 1024 * 1024) {
        errOut = "invalid attachment file or size (must be regular file 1B..200MB)";
        return false;
    }
    std::string displayName = fileName;
    if (displayName.empty()) {
        size_t slash = filePath.rfind('/');
        displayName = (slash != std::string::npos) ? filePath.substr(slash + 1) : filePath;
    }
    if (displayName.empty() || displayName.size() > 255 ||
        displayName.find('/') != std::string::npos || displayName.find('\0') != std::string::npos) {
        errOut = "invalid display file name";
        return false;
    }
    uint64_t fileSize = static_cast<uint64_t>(st.st_size);

    bool ok = false;
    bool dispatched = runOnBusinessThread([&]() {
        SharedPtrRaw a, b, mc;
        if (!getMessageCenter(a, b, mc)) {
            errOut = "not_logged_in: WeChat account session is unavailable";
            return;
        }
        SharedPtrRaw sendData{};
        void* fnMake = reinterpret_cast<void*>(wechatBase_ + rva::kMakeFileSendMsgData);
        WXHLCallSret0(&sendData, fnMake);
        if (!sendData.ptr) {
            releaseShared(mc);
            releaseShared(b);
            releaseShared(a);
            errOut = "MakeFileSendMsgData returned null";
            return;
        }

        using StrAssignInitFn = void* (*)(void*, const char*, size_t);
        using StrDtorFn = void (*)(void*);
        auto assignInit = reinterpret_cast<StrAssignInitFn>(wechatBase_ + rva::kStdStringAssignInit);
        auto strDtor = reinterpret_cast<StrDtorFn>(wechatBase_ + rva::kStdStringDtor);
        auto setWeChatStr = [&](uint8_t* fieldPtr, const std::string& val) {
            strDtor(fieldPtr);
            std::memset(fieldPtr, 0, 24);
            assignInit(fieldPtr, val.data(), val.size());
        };

        auto* rawBase = reinterpret_cast<uint8_t*>(sendData.ptr);
        uint32_t msgType = 49;
        uint32_t subType = 6;
        std::memcpy(rawBase + send_msg::kType, &msgType, sizeof(msgType));
        std::memcpy(rawBase + send_msg::kSubType, &subType, sizeof(subType));
        std::memcpy(rawBase + send_msg::kFileSize, &fileSize, sizeof(fileSize));
        setWeChatStr(rawBase + send_msg::kToUser, chatId);
        setWeChatStr(rawBase + send_msg::kMediaPath, filePath);
        setWeChatStr(rawBase + send_msg::kFileName, displayName);

        struct alignas(16) SendResultRaw {
            uint32_t errType = 0;
            uint32_t errCode = 0;
            uint8_t  errMsgBuf[24]{};
            SharedPtrRaw sentObj{};
            uint8_t  pad[16]{};
        } res{};
        void* fnSend = reinterpret_cast<void*>(wechatBase_ + rva::kSendMessageSync);
        WXHLCallSret2(mc.ptr, &sendData, &res, fnSend);

        if (res.errType == 0 && res.errCode == 0) {
            ok = true;
        } else {
            std::string nativeMsg;
            safeReadLibcxxString(reinterpret_cast<uintptr_t>(res.errMsgBuf), nativeMsg, 1024);
            errOut = "wechat_send_file_failed: type=" + std::to_string(res.errType) +
                     " code=" + std::to_string(res.errCode) +
                     (nativeMsg.empty() ? "" : (" msg=" + nativeMsg));
        }

        releaseShared(res.sentObj);
        strDtor(res.errMsgBuf);
        releaseShared(sendData);
        releaseShared(mc);
        releaseShared(b);
        releaseShared(a);
    }, 60000);

    if (!dispatched && errOut.empty()) {
        errOut = "business loop dispatch timed out";
    }
    return dispatched && ok;
}

} // namespace wxheadless
