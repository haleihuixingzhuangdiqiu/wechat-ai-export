#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace wxheadless {

struct ZipEntryRecord {
    std::string name;
    uint64_t uncompressedSize = 0;
    uint64_t compressedSize = 0;
    uint32_t crc32 = 0;
    std::string sha256;
};

// Minimal, zero-dependency ZIP writer using system zlib (DEFLATE or STORE).
// Supports ZIP64 when offsets/sizes exceed 32-bit boundaries.
class ZipWriter {
public:
    ZipWriter() = default;
    ~ZipWriter();

    ZipWriter(const ZipWriter&) = delete;
    ZipWriter& operator=(const ZipWriter&) = delete;

    bool open(const std::string& path, std::string& errOut);
    bool addBytes(const std::string& entryPath,
                  const uint8_t* data,
                  size_t size,
                  bool compress,
                  ZipEntryRecord* outRecord,
                  std::string& errOut);
    bool addString(const std::string& entryPath,
                   const std::string& content,
                   bool compress,
                   ZipEntryRecord* outRecord,
                   std::string& errOut);
    bool addFile(const std::string& entryPath,
                 const std::string& filePath,
                 bool compress,
                 ZipEntryRecord* outRecord,
                 std::string& errOut);
    bool finish(std::string& errOut);
    void abortAndRemove();

    const std::vector<ZipEntryRecord>& entries() const { return records_; }

    static std::string sha256Hex(const uint8_t* data, size_t size);

private:
    struct CentralHeader {
        std::string name;
        uint16_t method = 0;
        uint32_t crc = 0;
        uint64_t compSize = 0;
        uint64_t uncompSize = 0;
        uint64_t localHeaderOffset = 0;
        uint16_t modTime = 0;
        uint16_t modDate = 0;
    };

    bool writeAll(const void* buf, size_t len, std::string& errOut);
    static std::string sanitizeEntryPath(const std::string& raw);

    int fd_ = -1;
    std::string path_;
    uint64_t offset_ = 0;
    bool finished_ = false;
    std::vector<CentralHeader> headers_;
    std::vector<ZipEntryRecord> records_;
};

} // namespace wxheadless
