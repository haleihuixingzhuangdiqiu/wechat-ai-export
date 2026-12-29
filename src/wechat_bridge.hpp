#pragma once

#include <atomic>
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>
#include <optional>
#include <functional>

namespace wxheadless {

struct ModuleStatus {
    bool ready = false;
    bool wechatLoaded = false;
    bool wechatUUIDMatch = false;
    bool wechatGuardsOK = false;
    bool mmdynReady = false;
    bool silkReady = false;
    bool loggedIn = false;
    std::string error;
    std::string wechatVersion;
};

struct SessionInfo {
    std::string id;           // username, e.g. 12345@chatroom or wxid_xxx
    std::string displayName;  // resolved via SessionService::SenderPresentation
    bool isChatroom = false;
    bool isSystem = false;
    uint32_t lastCreateTime = 0;
    std::string lastPreview;
};

struct QuoteInfo {
    bool present = false;
    std::string referSvrId;
    int32_t referType = 0;
    std::string referFromUser;
    std::string referDisplayName;
    std::string referContent;
    uint32_t referCreateTime = 0;
};

struct MessageRecord {
    uint64_t index = 0;
    uint32_t localId = 0;
    int64_t svrId = 0;
    int64_t sortSeq = 0;
    uint32_t createTime = 0;
    uint32_t type = 0;
    uint32_t subType = 0;
    uint32_t localType = 0;
    uint32_t status = 0;
    uint32_t realSenderId = 0;
    bool isSelf = false;
    std::string talker;
    std::string senderId;
    std::string senderName;
    std::string text;          // normalized human-readable content
    std::string rawContent;    // verbatim message_content for audit/traceability
    std::string msgSource;     // verbatim source XML
    std::string appTitle;      // appmsg title / filename
    std::string appUrl;        // appmsg url
    std::string appDesc;       // appmsg description
    QuoteInfo quote;

    // Raw CoreMessage copy retained temporarily during export for media extraction
    std::vector<uint8_t> coreSnapshot;
};

struct MediaExtractOptions {
    bool includeMedia = true;
    bool downloadMissing = true;
    int perMediaTimeoutMs = 15000;
};

struct ExtractedMedia {
    std::string kind;               // "image" | "voice" | "video" | "file"
    std::string sourceStatus;       // "ok" | "downloaded" | "missing" | "timeout" | "error"
    std::string error;
    std::string originalFilename;
    std::vector<uint8_t> originalBytes;
    std::string originalExt;        // e.g. "wxgf", "jpg", "png", "silk", "mp4", "pdf"
    std::vector<uint8_t> viewableBytes; // decoded PNG/JPEG for WXGF, or PCM WAV for SILK
    std::string viewableExt;        // e.g. "png", "jpg", "wav"
    bool hasSeparateViewable = false;
};

class WeChatBridge {
public:
    static WeChatBridge& shared();

    bool initialize();
    ModuleStatus status() const;

    bool listSessions(const std::string& query,
                      size_t limit,
                      bool includeSystem,
                      bool withLastMessage,
                      std::vector<SessionInfo>& outSessions,
                      std::string& errOut);

    bool resolveSession(const std::string& chatId,
                        const std::string& chatName,
                        SessionInfo& outSession,
                        std::string& errOut);

    bool queryMessages(const std::string& sessionId,
                       uint32_t sinceEpoch,
                       uint32_t untilEpoch,
                       uint32_t limit,
                       uint32_t lastN,
                       std::vector<MessageRecord>& outMessages,
                       std::string& errOut);

    bool extractMedia(const MessageRecord& msg,
                      const void* liveCoreMsg,
                      const MediaExtractOptions& opts,
                      ExtractedMedia& outMedia);

    // Direct query returning live CoreMessage buffer alongside parsed records,
    // invoking a callback while the CoreMessage vector is alive so media extraction
    // can safely pass live CoreMessage pointers to WeChat native APIs.
    bool queryAndProcessMessages(
        const std::string& sessionId,
        uint32_t sinceEpoch,
        uint32_t untilEpoch,
        uint32_t limit,
        uint32_t lastN,
        const std::function<bool(std::vector<MessageRecord>&, const std::vector<const void*>&)>& processor,
        std::string& errOut);

    bool decodeSilkToWav(const uint8_t* silkData,
                         size_t silkLen,
                         std::vector<uint8_t>& outWav,
                         std::string& errOut) const;

    bool decodeWxgf(const uint8_t* wxgfData,
                    size_t wxgfLen,
                    std::vector<uint8_t>& outBytes,
                    std::string& outExt,
                    std::string& errOut) const;

    std::string resolveDisplayName(const std::string& username);

    // Send a plain UTF-8 text message to an exact chat_id via WeChat's native
    // BusinessLoop MessageCenter::SendMessage (0x29e75d0). Caller MUST enforce
    // opt-in allowlist & rate limits before invoking.
    bool sendTextMessage(const std::string& chatId,
                         const std::string& text,
                         std::string& errOut);

    // Send a native SILK_V3 voice message (type=34, voiceformat=4) to an exact
    // chat_id via MakeVoiceSendMsgData (0x3b8aa2c) + MessageCenter::SendMessage.
    // Caller MUST enforce opt-in allowlist & rate limits before invoking.
    bool sendVoiceMessage(const std::string& chatId,
                          const std::vector<uint8_t>& silkBytes,
                          uint32_t durationMs,
                          std::string& errOut);

    // Send an image (type=3), video (type=43), or file attachment (type=49/subType=6)
    // from a sandbox-readable file path via WeChat's official SendMsgData factories.
    bool sendImageMessage(const std::string& chatId,
                          const std::string& imagePath,
                          std::string& errOut);

    bool sendVideoMessage(const std::string& chatId,
                          const std::string& videoPath,
                          const std::string& thumbPath,
                          uint32_t durationSec,
                          std::string& errOut);

    bool sendFileMessage(const std::string& chatId,
                         const std::string& filePath,
                         const std::string& fileName,
                         std::string& errOut);

private:
    WeChatBridge() = default;

    struct SharedPtrRaw {
        void* ptr = nullptr;
        void* ctrl = nullptr;
    };

    void releaseShared(SharedPtrRaw& sp) const;
    bool runOnBusinessThread(std::function<void()> task, int timeoutMs = 15000) const;
    bool getMessageCenter(SharedPtrRaw& outAccountMgr, SharedPtrRaw& outMgr2, SharedPtrRaw& outMsgCenter) const;
    bool getService(uintptr_t keyRva, SharedPtrRaw& outService) const;

    bool verifyImageUUIDAndGuards(const char* imageSubstr,
                                  const char* expectedUUID,
                                  const void* guards,
                                  size_t guardCount,
                                  uintptr_t& outBase,
                                  std::string& errOut);

    bool extractVoiceBytes(const void* liveCoreMsg,
                           int timeoutMs,
                           std::vector<uint8_t>& outBytes,
                           std::string& errOut);

    bool fetchOriginalFile(const void* liveCoreMsg,
                           uint32_t msgType,
                           uint32_t downloadKind,
                           bool downloadMissing,
                           int timeoutMs,
                           std::string& outPath,
                           bool& outDownloaded,
                           std::string& errOut);

    bool readLogicalFile(const std::string& path, std::vector<uint8_t>& outBytes) const;

    mutable std::recursive_mutex bridgeMutex_;
    uintptr_t wechatBase_ = 0;
    mutable std::atomic<uintptr_t> mmdynBase_{0};
    mutable std::atomic<bool> mmdynReady_{false};
    uintptr_t aiuiBase_ = 0;
    ModuleStatus status_;
};

} // namespace wxheadless
