#pragma once

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>

namespace wxheadless {

// Sandbox-compatible local-only HTTP IPC server (127.0.0.1:ephemeral + 256-bit Bearer token).
// Strictly read-only endpoints: GET /v1/status, GET /v1/sessions, POST /v1/export, POST /v1/cleanup.
class IpcServer {
public:
    static IpcServer& shared();

    bool start();
    void stop();
    void markShuttingDown();
    bool isShuttingDown() const { return shuttingDown_.load(std::memory_order_acquire); }

    uint16_t port() const { return port_; }
    std::string stateFilePath() const { return stateFilePath_; }

private:
    IpcServer() = default;
    ~IpcServer();
    void acceptLoop();
    void handleClient(int clientFd);
    bool verifyBearerToken(const std::string& authHeader) const;
    void writeStateFile() const;
    void removeStateFile() const;

    std::atomic<int> listenFd_{-1};
    uint16_t port_ = 0;
    std::string token_;
    std::string stateFilePath_;
    std::atomic<bool> running_{false};
    std::atomic<bool> shuttingDown_{false};
    std::thread acceptThread_;
    std::mutex lifecycleMutex_;
    std::mutex clientsMutex_;
    std::condition_variable clientsCv_;
    int activeClients_ = 0;
    std::mutex exportMutex_;
};

} // namespace wxheadless
