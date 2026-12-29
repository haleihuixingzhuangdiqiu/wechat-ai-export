#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace wxheadless {

struct ExportRequest {
    std::string chatId;
    std::string chatName;
    uint32_t sinceEpoch = 0;
    uint32_t untilEpoch = 0;
    uint32_t limit = 10000;
    uint32_t lastN = 0;
    bool includeMedia = true;
    bool downloadMissingMedia = true;
    bool transcribeVoice = true;
    bool transcribeVideo = true;
    std::string speechLocale = "zh-CN";
    int perMediaTimeoutMs = 15000;
    int perSpeechTimeoutSec = 45;
};

struct ExportSummary {
    bool ok = false;
    std::string error;
    std::string jobId;
    std::string zipPath;
    uint64_t zipBytes = 0;
    std::string zipSha256;
    std::string chatId;
    std::string chatDisplayName;
    uint64_t messageCount = 0;
    uint64_t mediaTotal = 0;
    uint64_t mediaExported = 0;
    uint64_t mediaUnavailable = 0;
    uint64_t voiceCount = 0;
    uint64_t voiceTranscribed = 0;
    uint64_t videoCount = 0;
    uint64_t videoTranscribed = 0;
    uint32_t firstMessageTime = 0;
    uint32_t lastMessageTime = 0;
    double elapsedSeconds = 0.0;
};

class HeadlessExporter {
public:
    static std::string stagingDirectory();
    static void cleanupStaleStagingFiles(double maxAgeSeconds = 24.0 * 3600.0);
    static ExportSummary runExport(const ExportRequest& req);
};

} // namespace wxheadless
