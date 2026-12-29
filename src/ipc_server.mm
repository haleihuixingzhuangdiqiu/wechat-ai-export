#import <Foundation/Foundation.h>

#include "ipc_server.hpp"
#include "wechat_bridge.hpp"
#include "exporter.hpp"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <cstring>
#include <ctime>
#include <sstream>
#include <unordered_map>
#include <vector>

namespace wxheadless {

namespace {

std::string generateTokenHex() {
    uint8_t bytes[32];
    arc4random_buf(bytes, sizeof(bytes));
    static const char kHex[] = "0123456789abcdef";
    std::string out(64, '0');
    for (int i = 0; i < 32; ++i) {
        out[i * 2] = kHex[(bytes[i] >> 4) & 0xf];
        out[i * 2 + 1] = kHex[bytes[i] & 0xf];
    }
    return out;
}

bool constantTimeEquals(const std::string& a, const std::string& b) {
    if (a.size() != b.size()) return false;
    uint8_t diff = 0;
    for (size_t i = 0; i < a.size(); ++i) {
        diff |= static_cast<uint8_t>(a[i] ^ b[i]);
    }
    return diff == 0;
}

std::string urlDecode(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); ++i) {
        if (s[i] == '%' && i + 2 < s.size()) {
            char hex[3] = {s[i + 1], s[i + 2], 0};
            char* end = nullptr;
            long val = std::strtol(hex, &end, 16);
            if (end == hex + 2) {
                out.push_back(static_cast<char>(val));
                i += 2;
                continue;
            }
        } else if (s[i] == '+') {
            out.push_back(' ');
            continue;
        }
        out.push_back(s[i]);
    }
    return out;
}

std::unordered_map<std::string, std::string> parseQueryString(const std::string& qs) {
    std::unordered_map<std::string, std::string> out;
    size_t i = 0;
    while (i < qs.size()) {
        size_t amp = qs.find('&', i);
        if (amp == std::string::npos) amp = qs.size();
        std::string pair = qs.substr(i, amp - i);
        size_t eq = pair.find('=');
        if (eq != std::string::npos) {
            out[urlDecode(pair.substr(0, eq))] = urlDecode(pair.substr(eq + 1));
        } else if (!pair.empty()) {
            out[urlDecode(pair)] = "";
        }
        i = (amp == qs.size()) ? amp : amp + 1;
    }
    return out;
}

NSString* toNS(const std::string& s) {
    return [[NSString alloc] initWithBytes:s.data() length:s.size() encoding:NSUTF8StringEncoding] ?: @"";
}

std::string jsonDump(id obj) {
    NSError* err = nil;
    NSData* d = [NSJSONSerialization dataWithJSONObject:obj options:NSJSONWritingSortedKeys error:&err];
    if (!d) return "{\"ok\":false,\"error\":\"json_encode_failed\"}";
    return std::string(static_cast<const char*>(d.bytes), d.length);
}

void sendHttpResponse(int fd, int statusCode, const char* statusText, const std::string& body) {
    std::ostringstream oss;
    oss << "HTTP/1.1 " << statusCode << " " << statusText << "\r\n"
        << "Content-Type: application/json; charset=utf-8\r\n"
        << "Content-Length: " << body.size() << "\r\n"
        << "Connection: close\r\n"
        << "Cache-Control: no-store\r\n"
        << "\r\n"
        << body;
    std::string resp = oss.str();
    const char* p = resp.data();
    size_t rem = resp.size();
    while (rem > 0) {
        ssize_t n = ::send(fd, p, rem, 0);
        if (n <= 0) break;
        p += n;
        rem -= static_cast<size_t>(n);
    }
}

bool readHttpRequest(int fd,
                     std::string& method,
                     std::string& path,
                     std::string& query,
                     std::unordered_map<std::string, std::string>& headers,
                     std::string& body) {
    struct timeval tv{};
    tv.tv_sec = 10;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    std::string raw;
    raw.reserve(4096);
    char buf[4096];
    size_t headerEnd = std::string::npos;
    while (raw.size() < 64 * 1024) {
        ssize_t n = ::recv(fd, buf, sizeof(buf), 0);
        if (n <= 0) break;
        raw.append(buf, static_cast<size_t>(n));
        headerEnd = raw.find("\r\n\r\n");
        if (headerEnd != std::string::npos) break;
    }
    if (headerEnd == std::string::npos) return false;

    std::string head = raw.substr(0, headerEnd);
    body = raw.substr(headerEnd + 4);

    std::istringstream iss(head);
    std::string reqLine;
    if (!std::getline(iss, reqLine)) return false;
    if (!reqLine.empty() && reqLine.back() == '\r') reqLine.pop_back();

    std::istringstream rl(reqLine);
    std::string target, proto;
    if (!(rl >> method >> target >> proto)) return false;

    size_t qpos = target.find('?');
    if (qpos != std::string::npos) {
        path = target.substr(0, qpos);
        query = target.substr(qpos + 1);
    } else {
        path = target;
        query.clear();
    }

    std::string line;
    size_t contentLen = 0;
    while (std::getline(iss, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        size_t colon = line.find(':');
        if (colon == std::string::npos) continue;
        std::string k = line.substr(0, colon);
        for (char& c : k) {
            if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
        }
        std::string v = line.substr(colon + 1);
        while (!v.empty() && (v.front() == ' ' || v.front() == '\t')) v.erase(v.begin());
        headers[k] = v;
        if (k == "content-length") {
            contentLen = static_cast<size_t>(std::strtoull(v.c_str(), nullptr, 10));
        }
    }

    if (contentLen > 1024 * 1024) return false;
    while (body.size() < contentLen) {
        ssize_t n = ::recv(fd, buf, sizeof(buf), 0);
        if (n <= 0) break;
        body.append(buf, static_cast<size_t>(n));
    }
    if (body.size() > contentLen && contentLen > 0) {
        body.resize(contentLen);
    }
    return true;
}

} // namespace

IpcServer& IpcServer::shared() {
    static IpcServer* inst = new IpcServer();
    return *inst;
}

IpcServer::~IpcServer() {
    stop();
}

void IpcServer::markShuttingDown() {
    shuttingDown_.store(true, std::memory_order_release);
}

bool IpcServer::start() {
    std::lock_guard<std::mutex> lk(lifecycleMutex_);
    if (shuttingDown_.load(std::memory_order_acquire)) return false;
    if (running_.load(std::memory_order_acquire)) return true;

    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return false;

    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes));

    struct sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK); // 127.0.0.1 ONLY
    addr.sin_port = htons(0);                      // ephemeral port

    if (::bind(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) != 0) {
        close(fd);
        return false;
    }
    socklen_t alen = sizeof(addr);
    if (::getsockname(fd, reinterpret_cast<struct sockaddr*>(&addr), &alen) != 0) {
        close(fd);
        return false;
    }
    if (::listen(fd, 16) != 0) {
        close(fd);
        return false;
    }

    listenFd_.store(fd, std::memory_order_release);
    port_ = ntohs(addr.sin_port);
    token_ = generateTokenHex();

    @autoreleasepool {
        NSArray<NSString*>* dirs = NSSearchPathForDirectoriesInDomains(NSApplicationSupportDirectory, NSUserDomainMask, YES);
        NSString* base = dirs.firstObject ?: NSTemporaryDirectory();
        NSString* dir = [base stringByAppendingPathComponent:@"WXHeadlessExport"];
        [[NSFileManager defaultManager] createDirectoryAtPath:dir
                                  withIntermediateDirectories:YES
                                                   attributes:@{NSFilePosixPermissions: @(0700)}
                                                        error:nil];
        NSString* statePath = [dir stringByAppendingPathComponent:@"server.json"];
        stateFilePath_ = std::string(statePath.fileSystemRepresentation);
    }

    writeStateFile();
    running_.store(true, std::memory_order_release);
    acceptThread_ = std::thread(&IpcServer::acceptLoop, this);
    return true;
}

void IpcServer::stop() {
    shuttingDown_.store(true, std::memory_order_release);
    std::lock_guard<std::mutex> lk(lifecycleMutex_);
    if (!running_.exchange(false, std::memory_order_acq_rel)) {
        removeStateFile();
        return;
    }
    int fd = listenFd_.load(std::memory_order_acquire);
    if (fd >= 0) {
        ::shutdown(fd, SHUT_RDWR);
    }
    if (acceptThread_.joinable()) {
        acceptThread_.join();
    }
    fd = listenFd_.exchange(-1, std::memory_order_acq_rel);
    if (fd >= 0) {
        ::close(fd);
    }
    // Wait briefly for in-flight client handlers to finish cleanly
    {
        std::unique_lock<std::mutex> clk(clientsMutex_);
        clientsCv_.wait_for(clk, std::chrono::seconds(5), [&]() { return activeClients_ == 0; });
    }
    removeStateFile();
}

void IpcServer::writeStateFile() const {
    @autoreleasepool {
        auto st = WeChatBridge::shared().status();
        NSDictionary* d = @{
            @"pid": @(getpid()),
            @"host": @"127.0.0.1",
            @"port": @(port_),
            @"token": toNS(token_),
            @"wechat_version": toNS(st.wechatVersion),
            @"ready": @(st.ready),
            @"staging_dir": toNS(HeadlessExporter::stagingDirectory()),
            @"started_at": @(static_cast<long long>(std::time(nullptr))),
        };
        std::string payload = jsonDump(d);
        std::string tmpPath = stateFilePath_ + ".tmp";
        int fd = ::open(tmpPath.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
        if (fd >= 0) {
            (void)::write(fd, payload.data(), payload.size());
            close(fd);
            ::rename(tmpPath.c_str(), stateFilePath_.c_str());
        }
    }
}

void IpcServer::removeStateFile() const {
    if (!stateFilePath_.empty()) {
        ::unlink(stateFilePath_.c_str());
    }
}

bool IpcServer::verifyBearerToken(const std::string& authHeader) const {
    static const std::string kPrefix = "Bearer ";
    if (authHeader.size() <= kPrefix.size()) return false;
    if (authHeader.compare(0, kPrefix.size(), kPrefix) != 0) return false;
    return constantTimeEquals(authHeader.substr(kPrefix.size()), token_);
}

void IpcServer::acceptLoop() {
    static constexpr int kMaxConcurrentClients = 8;
    while (running_.load(std::memory_order_acquire)) {
        int lfd = listenFd_.load(std::memory_order_acquire);
        if (lfd < 0) break;

        struct pollfd pfd{};
        pfd.fd = lfd;
        pfd.events = POLLIN;
        int prc = ::poll(&pfd, 1, 200);
        if (prc <= 0) continue;
        if (!running_.load(std::memory_order_acquire)) break;

        struct sockaddr_in peer{};
        socklen_t plen = sizeof(peer);
        int cfd = ::accept(lfd, reinterpret_cast<struct sockaddr*>(&peer), &plen);
        if (cfd < 0) {
            if (!running_.load(std::memory_order_acquire)) break;
            continue;
        }
        int yes = 1;
        setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes));

        // Double-check loopback peer address
        if (ntohl(peer.sin_addr.s_addr) != INADDR_LOOPBACK) {
            close(cfd);
            continue;
        }

        {
            std::lock_guard<std::mutex> clk(clientsMutex_);
            if (activeClients_ >= kMaxConcurrentClients || !running_.load(std::memory_order_acquire)) {
                sendHttpResponse(cfd, 503, "Service Unavailable", "{\"ok\":false,\"error\":\"too_many_connections\"}");
                close(cfd);
                continue;
            }
            activeClients_++;
        }

        std::thread([this, cfd]() {
            handleClient(cfd);
            close(cfd);
            {
                std::lock_guard<std::mutex> clk(clientsMutex_);
                activeClients_--;
            }
            clientsCv_.notify_all();
        }).detach();
    }
}

void IpcServer::handleClient(int clientFd) {
    @autoreleasepool {
        std::string method, path, query, body;
        std::unordered_map<std::string, std::string> headers;
        if (!readHttpRequest(clientFd, method, path, query, headers, body)) {
            sendHttpResponse(clientFd, 400, "Bad Request", "{\"ok\":false,\"error\":\"malformed_http\"}");
            return;
        }

        auto authIt = headers.find("authorization");
        if (authIt == headers.end() || !verifyBearerToken(authIt->second)) {
            sendHttpResponse(clientFd, 401, "Unauthorized", "{\"ok\":false,\"error\":\"unauthorized\"}");
            return;
        }

        if (method == "GET" && path == "/v1/status") {
            auto st = WeChatBridge::shared().status();
            NSDictionary* resp = @{
                @"ok": @(true),
                @"pid": @(getpid()),
                @"wechat_version": toNS(st.wechatVersion),
                @"ready": @(st.ready),
                @"logged_in": @(st.loggedIn),
                @"wechat_guards_ok": @(st.wechatGuardsOK),
                @"wxgf_decoder_ready": @(st.mmdynReady),
                @"silk_decoder_ready": @(st.silkReady),
                @"staging_dir": toNS(HeadlessExporter::stagingDirectory()),
                @"error": toNS(st.error),
            };
            sendHttpResponse(clientFd, 200, "OK", jsonDump(resp));
            return;
        }

        if (method == "GET" && path == "/v1/sessions") {
            auto qs = parseQueryString(query);
            std::string q = qs.count("query") ? qs["query"] : "";
            size_t limit = qs.count("limit") ? static_cast<size_t>(std::strtoull(qs["limit"].c_str(), nullptr, 10)) : 50;
            bool includeSystem = qs.count("include_system") && (qs["include_system"] == "1" || qs["include_system"] == "true");
            bool withLast = !(qs.count("fast") && (qs["fast"] == "1" || qs["fast"] == "true"));

            std::vector<SessionInfo> sessions;
            std::string err;
            if (!WeChatBridge::shared().listSessions(q, limit, includeSystem, withLast, sessions, err)) {
                NSDictionary* resp = @{@"ok": @(false), @"error": toNS(err)};
                sendHttpResponse(clientFd, 503, "Service Unavailable", jsonDump(resp));
                return;
            }
            NSMutableArray* arr = [NSMutableArray arrayWithCapacity:sessions.size()];
            for (const auto& s : sessions) {
                [arr addObject:@{
                    @"id": toNS(s.id),
                    @"display_name": toNS(s.displayName),
                    @"is_chatroom": @(s.isChatroom),
                    @"is_system": @(s.isSystem),
                    @"last_create_time": @(s.lastCreateTime),
                    @"last_preview": toNS(s.lastPreview),
                }];
            }
            NSDictionary* resp = @{
                @"ok": @(true),
                @"count": @(sessions.size()),
                @"sessions": arr,
            };
            sendHttpResponse(clientFd, 200, "OK", jsonDump(resp));
            return;
        }

        if (method == "POST" && path == "/v1/export") {
            NSData* bodyData = [NSData dataWithBytes:body.data() length:body.size()];
            NSError* jsonErr = nil;
            id parsed = [NSJSONSerialization JSONObjectWithData:bodyData options:0 error:&jsonErr];
            if (![parsed isKindOfClass:[NSDictionary class]]) {
                sendHttpResponse(clientFd, 400, "Bad Request", "{\"ok\":false,\"error\":\"invalid_json_body\"}");
                return;
            }
            NSDictionary* j = parsed;
            ExportRequest req;
            if ([j[@"chat_id"] isKindOfClass:[NSString class]]) req.chatId = [j[@"chat_id"] UTF8String];
            if ([j[@"chat_name"] isKindOfClass:[NSString class]]) req.chatName = [j[@"chat_name"] UTF8String];
            if ([j[@"since"] isKindOfClass:[NSNumber class]]) req.sinceEpoch = [j[@"since"] unsignedIntValue];
            if ([j[@"until"] isKindOfClass:[NSNumber class]]) req.untilEpoch = [j[@"until"] unsignedIntValue];
            if ([j[@"limit"] isKindOfClass:[NSNumber class]]) req.limit = [j[@"limit"] unsignedIntValue];
            if ([j[@"last"] isKindOfClass:[NSNumber class]]) req.lastN = [j[@"last"] unsignedIntValue];
            if ([j[@"include_media"] isKindOfClass:[NSNumber class]]) req.includeMedia = [j[@"include_media"] boolValue];
            if ([j[@"download_missing_media"] isKindOfClass:[NSNumber class]]) req.downloadMissingMedia = [j[@"download_missing_media"] boolValue];
            if ([j[@"transcribe_voice"] isKindOfClass:[NSNumber class]]) req.transcribeVoice = [j[@"transcribe_voice"] boolValue];
            if ([j[@"transcribe_video"] isKindOfClass:[NSNumber class]]) req.transcribeVideo = [j[@"transcribe_video"] boolValue];
            if ([j[@"speech_locale"] isKindOfClass:[NSString class]]) req.speechLocale = [j[@"speech_locale"] UTF8String];
            if ([j[@"per_media_timeout_ms"] isKindOfClass:[NSNumber class]]) req.perMediaTimeoutMs = [j[@"per_media_timeout_ms"] intValue];

            std::unique_lock<std::mutex> lk(exportMutex_, std::try_to_lock);
            if (!lk.owns_lock()) {
                sendHttpResponse(clientFd, 409, "Conflict", "{\"ok\":false,\"error\":\"another_export_in_progress\"}");
                return;
            }

            HeadlessExporter::cleanupStaleStagingFiles();
            ExportSummary sum = HeadlessExporter::runExport(req);
            if (!sum.ok) {
                NSDictionary* resp = @{@"ok": @(false), @"error": toNS(sum.error)};
                sendHttpResponse(clientFd, 422, "Unprocessable Entity", jsonDump(resp));
                return;
            }

            NSDictionary* resp = @{
                @"ok": @(true),
                @"job_id": toNS(sum.jobId),
                @"zip_path": toNS(sum.zipPath),
                @"zip_bytes": @(sum.zipBytes),
                @"zip_sha256": toNS(sum.zipSha256),
                @"chat_id": toNS(sum.chatId),
                @"chat_display_name": toNS(sum.chatDisplayName),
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
                @"elapsed_seconds": @(sum.elapsedSeconds),
            };
            sendHttpResponse(clientFd, 200, "OK", jsonDump(resp));
            return;
        }

        if (method == "POST" && path == "/v1/cleanup") {
            NSData* bodyData = [NSData dataWithBytes:body.data() length:body.size()];
            id parsed = [NSJSONSerialization JSONObjectWithData:bodyData options:0 error:nil];
            if ([parsed isKindOfClass:[NSDictionary class]] && [parsed[@"filename"] isKindOfClass:[NSString class]]) {
                NSString* fn = parsed[@"filename"];
                // Strict basename only (no slashes or traversal)
                if ([fn rangeOfString:@"/"].location == NSNotFound &&
                    [fn rangeOfString:@".."].location == NSNotFound &&
                    [fn hasSuffix:@".zip"]) {
                    std::string full = HeadlessExporter::stagingDirectory() + "/" + std::string(fn.UTF8String);
                    ::unlink(full.c_str());
                    sendHttpResponse(clientFd, 200, "OK", "{\"ok\":true}");
                    return;
                }
            }
            sendHttpResponse(clientFd, 400, "Bad Request", "{\"ok\":false,\"error\":\"invalid_filename\"}");
            return;
        }

        sendHttpResponse(clientFd, 404, "Not Found", "{\"ok\":false,\"error\":\"not_found\"}");
    }
}

} // namespace wxheadless
