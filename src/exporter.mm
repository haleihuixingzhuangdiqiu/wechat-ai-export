#import <Foundation/Foundation.h>
#import <AVFoundation/AVFoundation.h>

#include "exporter.hpp"
#include "wechat_bridge.hpp"
#include "zip_writer.hpp"

#include <CommonCrypto/CommonDigest.h>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <sstream>
#include <sys/stat.h>
#include <unistd.h>

extern "C" {
int32_t wxhl_transcribe_audio_file(const char* cPath,
                                   const char* cLocale,
                                   int32_t timeoutSeconds,
                                   char** outText,
                                   char** outError);
}

namespace wxheadless {

namespace {

std::string formatTimeLocal(uint32_t epoch, const char* fmt) {
    if (epoch == 0) return "";
    std::time_t t = static_cast<std::time_t>(epoch);
    std::tm tm{};
    localtime_r(&t, &tm);
    char buf[64];
    std::strftime(buf, sizeof(buf), fmt, &tm);
    return std::string(buf);
}

std::string formatTimeISO8601(uint32_t epoch) {
    if (epoch == 0) return "";
    std::time_t t = static_cast<std::time_t>(epoch);
    std::tm tm{};
    localtime_r(&t, &tm);
    char buf[64];
    std::strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%S%z", &tm);
    return std::string(buf);
}

std::string sanitizeFilenameComponent(const std::string& raw, size_t maxLen = 64) {
    std::string out;
    out.reserve(std::min(raw.size(), maxLen));
    size_t i = 0;
    while (i < raw.size()) {
        unsigned char c = static_cast<unsigned char>(raw[i]);
        size_t charLen = 1;
        if (c < 0x80) {
            charLen = 1;
        } else if ((c & 0xE0) == 0xC0 && i + 1 < raw.size() && (static_cast<unsigned char>(raw[i + 1]) & 0xC0) == 0x80) {
            charLen = 2;
        } else if ((c & 0xF0) == 0xE0 && i + 2 < raw.size() &&
                   (static_cast<unsigned char>(raw[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(raw[i + 2]) & 0xC0) == 0x80) {
            charLen = 3;
        } else if ((c & 0xF8) == 0xF0 && i + 3 < raw.size() &&
                   (static_cast<unsigned char>(raw[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(raw[i + 2]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(raw[i + 3]) & 0xC0) == 0x80) {
            charLen = 4;
        } else {
            // Skip invalid UTF-8 byte so APFS never rejects filename with EILSEQ/EPERM
            ++i;
            continue;
        }
        if (out.size() + charLen > maxLen) break;
        if (charLen == 1 && (c == '/' || c == '\\' || c == ':' || c == '*' || c == '?' ||
                             c == '"' || c == '<' || c == '>' || c == '|' || c < 0x20 || c == 0x7f)) {
            out.push_back('_');
        } else {
            out.append(raw, i, charLen);
        }
        i += charLen;
    }
    while (!out.empty() && (out.front() == '.' || out.front() == ' ')) out.erase(out.begin());
    while (!out.empty() && (out.back() == '.' || out.back() == ' ')) out.pop_back();
    return out.empty() ? "file" : out;
}

std::string makeJobId() {
    uint8_t rnd[8];
    arc4random_buf(rnd, sizeof(rnd));
    char buf[48];
    std::time_t now = std::time(nullptr);
    std::tm tm{};
    localtime_r(&now, &tm);
    std::snprintf(buf, sizeof(buf), "%04d%02d%02d_%02d%02d%02d_%02x%02x%02x%02x",
                  tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                  tm.tm_hour, tm.tm_min, tm.tm_sec,
                  rnd[0], rnd[1], rnd[2], rnd[3]);
    return std::string(buf);
}

NSString* nsStr(const std::string& s) {
    NSString* r = [[NSString alloc] initWithBytes:s.data() length:s.size() encoding:NSUTF8StringEncoding];
    if (r) return r;
    // Lossy UTF-8 fallback if invalid bytes exist
    NSData* d = [NSData dataWithBytes:s.data() length:s.size()];
    return [[NSString alloc] initWithData:d encoding:NSISOLatin1StringEncoding] ?: @"";
}

std::string serializeJSON(id obj, bool pretty) {
    if (!obj) return "{}";
    NSError* err = nil;
    NSJSONWritingOptions opts = NSJSONWritingSortedKeys;
    if (pretty) opts |= NSJSONWritingPrettyPrinted;
    NSData* data = [NSJSONSerialization dataWithJSONObject:obj options:opts error:&err];
    if (!data) return "{}";
    return std::string(static_cast<const char*>(data.bytes), data.length);
}

bool writeTempFile(const std::string& dir, const std::string& name, const std::vector<uint8_t>& bytes, std::string& outPath) {
    outPath = dir + "/" + name;
    int fd = ::open(outPath.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (fd < 0) return false;
    size_t written = 0;
    while (written < bytes.size()) {
        ssize_t n = ::write(fd, bytes.data() + written, bytes.size() - written);
        if (n < 0) {
            if (errno == EINTR) continue;
            close(fd);
            unlink(outPath.c_str());
            return false;
        }
        written += static_cast<size_t>(n);
    }
    close(fd);
    return true;
}

bool extractAudioFromVideoToM4A(const std::string& mp4Path, const std::string& m4aPath, int timeoutSec, std::string& errOut) {
    @autoreleasepool {
        NSURL* inUrl = [NSURL fileURLWithPath:nsStr(mp4Path)];
        NSURL* outUrl = [NSURL fileURLWithPath:nsStr(m4aPath)];
        [[NSFileManager defaultManager] removeItemAtURL:outUrl error:nil];

        AVURLAsset* asset = [AVURLAsset URLAssetWithURL:inUrl options:nil];
        __block NSArray<AVAssetTrack*>* audioTracks = nil;
        dispatch_semaphore_t trackSem = dispatch_semaphore_create(0);
        [asset loadTracksWithMediaType:AVMediaTypeAudio completionHandler:^(NSArray<AVAssetTrack*>* tracks, NSError* error) {
            audioTracks = tracks;
            dispatch_semaphore_signal(trackSem);
        }];
        if (dispatch_semaphore_wait(trackSem, dispatch_time(DISPATCH_TIME_NOW, 10 * NSEC_PER_SEC)) != 0 || audioTracks.count == 0) {
            errOut = "video has no audio track";
            return false;
        }

        AVAssetExportSession* session = [AVAssetExportSession exportSessionWithAsset:asset
                                                                          presetName:AVAssetExportPresetAppleM4A];
        if (!session) {
            errOut = "AVAssetExportSession init failed";
            return false;
        }
        session.outputURL = outUrl;
        session.outputFileType = AVFileTypeAppleM4A;

        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [session exportAsynchronouslyWithCompletionHandler:^{
            dispatch_semaphore_signal(sem);
        }];

        long waited = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, static_cast<int64_t>(timeoutSec) * NSEC_PER_SEC));
        if (waited != 0) {
            [session cancelExport];
            errOut = "video audio extraction timed out";
            return false;
        }
        if (session.status != AVAssetExportSessionStatusCompleted) {
            errOut = session.error ? std::string(session.error.localizedDescription.UTF8String) : "video audio export failed";
            return false;
        }
        return true;
    }
}

bool runSpeechTranscription(const std::string& audioPath,
                            const std::string& locale,
                            int timeoutSec,
                            std::string& outText,
                            std::string& outErr) {
    outText.clear();
    outErr.clear();
    char* textPtr = nullptr;
    char* errPtr = nullptr;
    int32_t rc = wxhl_transcribe_audio_file(audioPath.c_str(), locale.c_str(), timeoutSec, &textPtr, &errPtr);
    if (textPtr) {
        outText = textPtr;
        free(textPtr);
    }
    if (errPtr) {
        outErr = errPtr;
        free(errPtr);
    }
    return rc == 0;
}

} // namespace

std::string HeadlessExporter::stagingDirectory() {
    @autoreleasepool {
        NSString* tmp = NSTemporaryDirectory();
        NSString* dir = [tmp stringByAppendingPathComponent:@"wxheadless_exports"];
        NSDictionary* attrs = @{NSFilePosixPermissions: @(0700)};
        [[NSFileManager defaultManager] createDirectoryAtPath:dir
                                  withIntermediateDirectories:YES
                                                   attributes:attrs
                                                        error:nil];
        return std::string(dir.fileSystemRepresentation);
    }
}

void HeadlessExporter::cleanupStaleStagingFiles(double maxAgeSeconds) {
    @autoreleasepool {
        NSString* dir = nsStr(stagingDirectory());
        NSFileManager* fm = [NSFileManager defaultManager];
        NSArray<NSString*>* items = [fm contentsOfDirectoryAtPath:dir error:nil];
        NSDate* now = [NSDate date];
        for (NSString* item in items) {
            NSString* full = [dir stringByAppendingPathComponent:item];
            NSDictionary* attrs = [fm attributesOfItemAtPath:full error:nil];
            NSDate* mtime = attrs[NSFileModificationDate];
            if (mtime && [now timeIntervalSinceDate:mtime] > maxAgeSeconds) {
                [fm removeItemAtPath:full error:nil];
            }
        }
    }
}

ExportSummary HeadlessExporter::runExport(const ExportRequest& req) {
    auto t0 = std::chrono::steady_clock::now();
    ExportSummary sum;
    sum.jobId = makeJobId();

    auto& bridge = WeChatBridge::shared();
    SessionInfo session;
    std::string err;
    if (!bridge.resolveSession(req.chatId, req.chatName, session, err)) {
        sum.error = err;
        return sum;
    }
    sum.chatId = session.id;
    sum.chatDisplayName = session.displayName;

    std::string stageDir = stagingDirectory();
    std::string workTmpDir = stageDir + "/work_" + sum.jobId;
    mkdir(workTmpDir.c_str(), 0700);

    std::string zipPath = stageDir + "/wechat_ai_" + sum.jobId + ".zip";

    ZipWriter zip;
    if (!zip.open(zipPath, err)) {
        rmdir(workTmpDir.c_str());
        sum.error = err;
        return sum;
    }

    bool ok = false;
    @autoreleasepool {
        NSMutableArray* jsonMessages = [NSMutableArray array];
        NSMutableArray* unavailableAttachments = [NSMutableArray array];
        std::ostringstream md;
        std::ostringstream jsonl;

        md << "# 微信聊天记录导出（分析与溯源版）\n\n";
        md << "- **会话名称**：" << session.displayName << "\n";
        md << "- **会话 ID**：`" << session.id << "`\n";
        md << "- **会话类型**：" << (session.isChatroom ? "群聊" : "私聊") << "\n";
        md << "- **导出时间**：" << formatTimeISO8601(static_cast<uint32_t>(std::time(nullptr))) << "\n";
        md << "- **导出任务 ID**：`" << sum.jobId << "`\n";
        if (req.sinceEpoch > 0 || req.untilEpoch > 0) {
            md << "- **时间范围**：`"
               << (req.sinceEpoch > 0 ? formatTimeLocal(req.sinceEpoch, "%Y-%m-%d %H:%M:%S") : "最早")
               << "` ～ `"
               << (req.untilEpoch > 0 ? formatTimeLocal(req.untilEpoch, "%Y-%m-%d %H:%M:%S") : "最新")
               << "`\n";
        }
        md << "\n---\n\n";

        MediaExtractOptions mOpts;
        mOpts.includeMedia = req.includeMedia;
        mOpts.downloadMissing = req.downloadMissingMedia;
        mOpts.perMediaTimeoutMs = req.perMediaTimeoutMs;

        std::string currentDay;

        ok = bridge.queryAndProcessMessages(
            session.id,
            req.sinceEpoch,
            req.untilEpoch,
            req.limit,
            req.lastN,
            [&](std::vector<MessageRecord>& recs, const std::vector<const void*>& livePtrs) -> bool {
                sum.messageCount = recs.size();
                if (!recs.empty()) {
                    sum.firstMessageTime = recs.front().createTime;
                    sum.lastMessageTime = recs.back().createTime;
                }

                for (size_t i = 0; i < recs.size(); ++i) {
                    const auto& m = recs[i];
                    const void* livePtr = livePtrs[i];

                    std::string dayStr = formatTimeLocal(m.createTime, "%Y-%m-%d");
                    std::string timeStr = formatTimeLocal(m.createTime, "%Y-%m-%d %H:%M:%S");
                    std::string isoStr = formatTimeISO8601(m.createTime);
                    if (dayStr != currentDay && !dayStr.empty()) {
                        currentDay = dayStr;
                        md << "## " << currentDay << "\n\n";
                    }

                    // Extract media & transcribe if applicable
                    bool isMediaType = (m.type == 3 || m.type == 34 || m.type == 43 || m.type == 44 ||
                                        (m.type == 49 && m.subType == 6));

                    NSMutableArray* msgAttachments = [NSMutableArray array];
                    std::string voiceOrVideoTranscript;
                    std::string transcriptStatus = "not_applicable";
                    std::string transcriptError;

                    if (isMediaType && req.includeMedia) {
                        sum.mediaTotal++;
                        if (m.type == 34) sum.voiceCount++;
                        if (m.type == 43 || m.type == 44) sum.videoCount++;

                        ExtractedMedia media;
                        bool extracted = bridge.extractMedia(m, livePtr, mOpts, media);

                        if (extracted && !media.originalBytes.empty()) {
                            sum.mediaExported++;
                            char prefixBuf[64];
                            std::snprintf(prefixBuf, sizeof(prefixBuf), "%05llu_svr%lld",
                                          static_cast<unsigned long long>(m.index),
                                          static_cast<long long>(m.svrId));
                            std::string prefix(prefixBuf);

                            std::string subDir = "attachments/files";
                            if (media.kind == "image") subDir = "attachments/images";
                            else if (media.kind == "voice") subDir = "attachments/voice";
                            else if (media.kind == "video") subDir = "attachments/video";

                            std::string origEntry;
                            if (media.kind == "file" && !media.originalFilename.empty()) {
                                origEntry = subDir + "/" + prefix + "_" + sanitizeFilenameComponent(media.originalFilename, 80);
                            } else {
                                origEntry = subDir + "/" + prefix + "." + media.originalExt;
                            }

                            ZipEntryRecord origRec;
                            std::string zErr;
                            // Store already-compressed formats (jpg/png/mp4/wxgf), deflate silk/wav/other
                            bool shouldCompress = (media.originalExt == "silk" || media.originalExt == "wav" ||
                                                   media.originalExt == "txt" || media.originalExt == "json");
                            if (!zip.addBytes(origEntry, media.originalBytes.data(), media.originalBytes.size(),
                                              shouldCompress, &origRec, zErr)) {
                                err = zErr;
                                return false;
                            }

                            std::string viewableEntry = origEntry;
                            ZipEntryRecord viewableRec = origRec;

                            // Dual-preserve decoded viewable/playable file when separate (WXGF -> png/jpg, SILK -> wav)
                            if (media.hasSeparateViewable && !media.viewableBytes.empty()) {
                                viewableEntry = subDir + "/" + prefix + "." + media.viewableExt;
                                if (viewableEntry == origEntry) {
                                    viewableEntry = subDir + "/" + prefix + "_decoded." + media.viewableExt;
                                }
                                bool compView = (media.viewableExt == "wav");
                                if (!zip.addBytes(viewableEntry, media.viewableBytes.data(), media.viewableBytes.size(),
                                                  compView, &viewableRec, zErr)) {
                                    err = zErr;
                                    return false;
                                }
                            }

                            // Speech transcription for voice (from decoded WAV) and video (from extracted M4A)
                            if (media.kind == "voice") {
                                if (!req.transcribeVoice) {
                                    transcriptStatus = "skipped_by_option";
                                } else if (!media.hasSeparateViewable || media.viewableBytes.empty()) {
                                    transcriptStatus = "decode_failed";
                                    transcriptError = media.error;
                                } else {
                                    std::string tmpWav;
                                    if (writeTempFile(workTmpDir, prefix + ".wav", media.viewableBytes, tmpWav)) {
                                        if (runSpeechTranscription(tmpWav, req.speechLocale, req.perSpeechTimeoutSec,
                                                                   voiceOrVideoTranscript, transcriptError)) {
                                            transcriptStatus = voiceOrVideoTranscript.empty() ? "empty" : "ok";
                                            sum.voiceTranscribed++;
                                        } else {
                                            transcriptStatus = "error";
                                        }
                                        unlink(tmpWav.c_str());
                                    } else {
                                        transcriptStatus = "error";
                                        transcriptError = "failed writing temp wav";
                                    }
                                }
                            } else if (media.kind == "video") {
                                if (!req.transcribeVideo || !req.transcribeVoice) {
                                    transcriptStatus = "skipped_by_option";
                                } else {
                                    std::string tmpMp4;
                                    if (writeTempFile(workTmpDir, prefix + ".mp4", media.originalBytes, tmpMp4)) {
                                        std::string tmpM4a = workTmpDir + "/" + prefix + ".m4a";
                                        std::string audioErr;
                                        if (extractAudioFromVideoToM4A(tmpMp4, tmpM4a, 20, audioErr)) {
                                            if (runSpeechTranscription(tmpM4a, req.speechLocale, req.perSpeechTimeoutSec,
                                                                       voiceOrVideoTranscript, transcriptError)) {
                                                transcriptStatus = voiceOrVideoTranscript.empty() ? "empty" : "ok";
                                                sum.videoTranscribed++;
                                            } else {
                                                transcriptStatus = "error";
                                            }
                                            unlink(tmpM4a.c_str());
                                        } else {
                                            transcriptStatus = "no_audio_or_extract_failed";
                                            transcriptError = audioErr;
                                        }
                                        unlink(tmpMp4.c_str());
                                    }
                                }
                            }

                            NSMutableDictionary* attObj = [NSMutableDictionary dictionary];
                            attObj[@"kind"] = nsStr(media.kind);
                            attObj[@"source_status"] = nsStr(media.sourceStatus);
                            attObj[@"original_path"] = nsStr(origRec.name);
                            attObj[@"original_bytes"] = @(origRec.uncompressedSize);
                            attObj[@"original_sha256"] = nsStr(origRec.sha256);
                            attObj[@"viewable_path"] = nsStr(viewableRec.name);
                            attObj[@"viewable_bytes"] = @(viewableRec.uncompressedSize);
                            attObj[@"viewable_sha256"] = nsStr(viewableRec.sha256);
                            if (!media.originalFilename.empty()) {
                                attObj[@"original_filename"] = nsStr(media.originalFilename);
                            }
                            if (media.kind == "voice" || media.kind == "video") {
                                attObj[@"transcript"] = nsStr(voiceOrVideoTranscript);
                                attObj[@"transcript_status"] = nsStr(transcriptStatus);
                                if (!transcriptError.empty()) {
                                    attObj[@"transcript_error"] = nsStr(transcriptError);
                                }
                            }
                            if (!media.error.empty()) {
                                attObj[@"note"] = nsStr(media.error);
                            }
                            [msgAttachments addObject:attObj];
                        } else {
                            sum.mediaUnavailable++;
                            NSDictionary* miss = @{
                                @"index": @(m.index),
                                @"svr_id": @(m.svrId),
                                @"local_id": @(m.localId),
                                @"kind": nsStr(media.kind.empty() ? "media" : media.kind),
                                @"source_status": nsStr(media.sourceStatus.empty() ? "missing" : media.sourceStatus),
                                @"error": nsStr(media.error),
                            };
                            [unavailableAttachments addObject:miss];
                            [msgAttachments addObject:miss];
                        }
                    }

                    // Build structured JSON message record (full audit & provenance fields)
                    NSMutableDictionary* msgDict = [NSMutableDictionary dictionary];
                    msgDict[@"index"] = @(m.index);
                    msgDict[@"local_id"] = @(m.localId);
                    msgDict[@"svr_id"] = [NSString stringWithFormat:@"%lld", static_cast<long long>(m.svrId)];
                    msgDict[@"sort_seq"] = @(m.sortSeq);
                    msgDict[@"create_time"] = @(m.createTime);
                    msgDict[@"create_time_iso"] = nsStr(isoStr);
                    msgDict[@"type"] = @(m.type);
                    msgDict[@"sub_type"] = @(m.subType);
                    msgDict[@"status"] = @(m.status);
                    msgDict[@"is_self"] = @(m.isSelf);
                    msgDict[@"sender_id"] = nsStr(m.senderId);
                    msgDict[@"sender_name"] = nsStr(m.senderName);
                    msgDict[@"real_sender_id"] = @(m.realSenderId);
                    msgDict[@"text"] = nsStr(m.text);
                    msgDict[@"raw_content"] = nsStr(m.rawContent);
                    if (!m.appTitle.empty()) msgDict[@"app_title"] = nsStr(m.appTitle);
                    if (!m.appUrl.empty()) msgDict[@"app_url"] = nsStr(m.appUrl);
                    if (!m.appDesc.empty()) msgDict[@"app_desc"] = nsStr(m.appDesc);
                    if (m.quote.present) {
                        msgDict[@"quote"] = @{
                            @"refer_svr_id": nsStr(m.quote.referSvrId),
                            @"refer_type": @(m.quote.referType),
                            @"refer_from_user": nsStr(m.quote.referFromUser),
                            @"refer_display_name": nsStr(m.quote.referDisplayName),
                            @"refer_content": nsStr(m.quote.referContent),
                            @"refer_create_time": @(m.quote.referCreateTime),
                        };
                    }
                    if (msgAttachments.count > 0) {
                        msgDict[@"attachments"] = msgAttachments;
                    }
                    if (!voiceOrVideoTranscript.empty()) {
                        msgDict[@"transcript"] = nsStr(voiceOrVideoTranscript);
                    }

                    [jsonMessages addObject:msgDict];
                    jsonl << serializeJSON(msgDict, false) << "\n";

                    // Render human + AI readable Markdown line with full provenance anchors
                    md << "### [#" << m.index << " | " << timeStr
                       << " | svr_id=" << m.svrId << " | local_id=" << m.localId << "] "
                       << m.senderName << " (`" << m.senderId << "`)"
                       << (m.isSelf ? " *(我)*" : "") << "\n";

                    if (m.quote.present) {
                        md << "> **引用**";
                        if (!m.quote.referSvrId.empty()) md << " (`refer_svr_id=" << m.quote.referSvrId << "`)";
                        if (!m.quote.referDisplayName.empty()) md << " **" << m.quote.referDisplayName << "**";
                        md << ": " << m.quote.referContent << "\n>\n";
                    }

                    if (!m.text.empty()) {
                        md << m.text << "\n";
                    }

                    for (NSDictionary* att in msgAttachments) {
                        NSString* kind = att[@"kind"] ?: @"media";
                        NSString* origPath = att[@"original_path"];
                        NSString* viewPath = att[@"viewable_path"];
                        NSString* origSha = att[@"original_sha256"];
                        NSString* tr = att[@"transcript"];
                        NSString* trStatus = att[@"transcript_status"];
                        if (origPath) {
                            NSString* shortSha = (origSha.length >= 12) ? [origSha substringToIndex:12] : (origSha ?: @"");
                            md << "- **附件 (" << kind.UTF8String << ")**：源文件 `" << origPath.UTF8String
                               << "` (`sha256:" << shortSha.UTF8String << "`)";
                            if (viewPath && ![viewPath isEqualToString:origPath]) {
                                md << " ｜ 可读/可播放文件 `" << viewPath.UTF8String << "`";
                            }
                            md << "\n";
                            if (tr && tr.length > 0) {
                                md << "- **转文字**：" << tr.UTF8String << "\n";
                            } else if (trStatus && ![trStatus isEqualToString:@"not_applicable"] && ![trStatus isEqualToString:@"skipped_by_option"]) {
                                md << "- **转文字状态**：`" << trStatus.UTF8String << "`\n";
                            }
                        } else {
                            NSString* missErr = att[@"error"] ?: @"unavailable";
                            md << "- **附件缺失 (" << kind.UTF8String << ")**：" << missErr.UTF8String << "\n";
                        }
                    }
                    md << "\n";
                }
                return true;
            },
            err);

        // Clean up temp work dir
        [[NSFileManager defaultManager] removeItemAtPath:nsStr(workTmpDir) error:nil];

        if (!ok) {
            zip.abortAndRemove();
            sum.error = err.empty() ? "query/export failed" : err;
            return sum;
        }

        // Write messages.md, messages.json, messages.jsonl
        std::string zErr;
        if (!zip.addString("messages.md", md.str(), true, nullptr, zErr) ||
            !zip.addString("messages.jsonl", jsonl.str(), true, nullptr, zErr)) {
            zip.abortAndRemove();
            sum.error = zErr;
            return sum;
        }

        NSDictionary* rootJson = @{
            @"schema_version": @(1),
            @"format": @"wechat-headless-ai-export",
            @"job_id": nsStr(sum.jobId),
            @"exported_at": nsStr(formatTimeISO8601(static_cast<uint32_t>(std::time(nullptr)))),
            @"conversation": @{
                @"id": nsStr(session.id),
                @"display_name": nsStr(session.displayName),
                @"is_chatroom": @(session.isChatroom),
            },
            @"query": @{
                @"since": @(req.sinceEpoch),
                @"until": @(req.untilEpoch),
                @"limit": @(req.limit),
                @"last": @(req.lastN),
                @"include_media": @(req.includeMedia),
                @"download_missing_media": @(req.downloadMissingMedia),
                @"transcribe_voice": @(req.transcribeVoice),
                @"transcribe_video": @(req.transcribeVideo),
            },
            @"stats": @{
                @"message_count": @(sum.messageCount),
                @"media_total": @(sum.mediaTotal),
                @"media_exported": @(sum.mediaExported),
                @"media_unavailable": @(sum.mediaUnavailable),
                @"voice_count": @(sum.voiceCount),
                @"voice_transcribed": @(sum.voiceTranscribed),
                @"video_count": @(sum.videoCount),
                @"video_transcribed": @(sum.videoTranscribed),
                @"first_message_time": @(sum.firstMessageTime),
                @"last_message_time": @(sum.lastMessageTime),
            },
            @"unavailable_attachments": unavailableAttachments,
            @"messages": jsonMessages,
        };
        if (!zip.addString("messages.json", serializeJSON(rootJson, true), true, nullptr, zErr)) {
            zip.abortAndRemove();
            sum.error = zErr;
            return sum;
        }

        // Write manifest.json with full per-entry SHA-256 checksums for provenance verification
        NSMutableArray* fileManifest = [NSMutableArray array];
        for (const auto& entry : zip.entries()) {
            [fileManifest addObject:@{
                @"path": nsStr(entry.name),
                @"bytes": @(entry.uncompressedSize),
                @"sha256": nsStr(entry.sha256),
            }];
        }
        NSDictionary* manifest = @{
            @"schema_version": @(1),
            @"format": @"wechat-headless-ai-export",
            @"job_id": nsStr(sum.jobId),
            @"exported_at": nsStr(formatTimeISO8601(static_cast<uint32_t>(std::time(nullptr)))),
            @"wechat_version": nsStr(bridge.status().wechatVersion),
            @"conversation": @{
                @"id": nsStr(session.id),
                @"display_name": nsStr(session.displayName),
                @"is_chatroom": @(session.isChatroom),
            },
            @"stats": rootJson[@"stats"],
            @"unavailable_attachments": unavailableAttachments,
            @"files": fileManifest,
        };
        if (!zip.addString("manifest.json", serializeJSON(manifest, true), true, nullptr, zErr)) {
            zip.abortAndRemove();
            sum.error = zErr;
            return sum;
        }

        if (!zip.finish(zErr)) {
            zip.abortAndRemove();
            sum.error = zErr;
            return sum;
        }
    }

    // Stream-compute final ZIP size & SHA-256 with fixed 1MB buffer (avoids OOM on large exports)
    struct stat st{};
    if (stat(zipPath.c_str(), &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0) {
        unlink(zipPath.c_str());
        sum.error = "failed to stat finalized zip";
        return sum;
    }
    sum.zipBytes = static_cast<uint64_t>(st.st_size);

    int rfd = ::open(zipPath.c_str(), O_RDONLY | O_NOFOLLOW);
    if (rfd < 0) {
        unlink(zipPath.c_str());
        sum.error = "failed to open finalized zip for sha256 verification";
        return sum;
    }
    CC_SHA256_CTX shaCtx;
    CC_SHA256_Init(&shaCtx);
    std::vector<uint8_t> chunkBuf(1024 * 1024);
    uint64_t totalRead = 0;
    bool readErr = false;
    while (totalRead < sum.zipBytes) {
        ssize_t n = ::read(rfd, chunkBuf.data(), chunkBuf.size());
        if (n < 0) {
            if (errno == EINTR) continue;
            readErr = true;
            break;
        }
        if (n == 0) break;
        CC_SHA256_Update(&shaCtx, chunkBuf.data(), static_cast<CC_LONG>(n));
        totalRead += static_cast<uint64_t>(n);
    }
    close(rfd);
    if (readErr || totalRead != sum.zipBytes) {
        unlink(zipPath.c_str());
        sum.error = "failed reading finalized zip completely for sha256 verification";
        return sum;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &shaCtx);
    static const char kHex[] = "0123456789abcdef";
    sum.zipSha256.assign(CC_SHA256_DIGEST_LENGTH * 2, '0');
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i) {
        sum.zipSha256[i * 2] = kHex[(digest[i] >> 4) & 0xf];
        sum.zipSha256[i * 2 + 1] = kHex[digest[i] & 0xf];
    }

    auto t1 = std::chrono::steady_clock::now();
    sum.elapsedSeconds = std::chrono::duration<double>(t1 - t0).count();
    sum.zipPath = zipPath;
    sum.ok = true;
    return sum;
}

} // namespace wxheadless
