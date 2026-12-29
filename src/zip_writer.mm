#include "zip_writer.hpp"

#include <CommonCrypto/CommonDigest.h>
#include <zlib.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <ctime>
#include <cerrno>
#include <cstring>
#include <cstdio>

namespace wxheadless {

namespace {

void appendU16(std::vector<uint8_t>& out, uint16_t v) {
    out.push_back(static_cast<uint8_t>(v & 0xff));
    out.push_back(static_cast<uint8_t>((v >> 8) & 0xff));
}

void appendU32(std::vector<uint8_t>& out, uint32_t v) {
    out.push_back(static_cast<uint8_t>(v & 0xff));
    out.push_back(static_cast<uint8_t>((v >> 8) & 0xff));
    out.push_back(static_cast<uint8_t>((v >> 16) & 0xff));
    out.push_back(static_cast<uint8_t>((v >> 24) & 0xff));
}

void appendU64(std::vector<uint8_t>& out, uint64_t v) {
    for (int i = 0; i < 8; ++i) {
        out.push_back(static_cast<uint8_t>((v >> (i * 8)) & 0xff));
    }
}

void currentDosDateTime(uint16_t& dosTime, uint16_t& dosDate) {
    std::time_t now = std::time(nullptr);
    std::tm tm{};
    localtime_r(&now, &tm);
    int year = tm.tm_year + 1900;
    if (year < 1980) year = 1980;
    dosDate = static_cast<uint16_t>(((year - 1980) << 9) | ((tm.tm_mon + 1) << 5) | tm.tm_mday);
    dosTime = static_cast<uint16_t>((tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec / 2));
}

bool deflateRaw(const uint8_t* src, size_t srcLen, std::vector<uint8_t>& dst) {
    z_stream zs{};
    if (deflateInit2(&zs, Z_DEFAULT_COMPRESSION, Z_DEFLATED, -MAX_WBITS, 8, Z_DEFAULT_STRATEGY) != Z_OK) {
        return false;
    }
    dst.resize(compressBound(static_cast<uLong>(srcLen)) + 64);
    zs.next_in = const_cast<Bytef*>(src);
    zs.avail_in = static_cast<uInt>(srcLen);
    zs.next_out = dst.data();
    zs.avail_out = static_cast<uInt>(dst.size());

    int rc = deflate(&zs, Z_FINISH);
    size_t outLen = zs.total_out;
    deflateEnd(&zs);
    if (rc != Z_STREAM_END) {
        return false;
    }
    dst.resize(outLen);
    return true;
}

} // namespace

std::string ZipWriter::sha256Hex(const uint8_t* data, size_t size) {
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
    size_t pos = 0;
    while (pos < size) {
        size_t chunk = (size - pos > 0x40000000ULL) ? 0x40000000ULL : (size - pos);
        CC_SHA256_Update(&ctx, data + pos, static_cast<CC_LONG>(chunk));
        pos += chunk;
    }
    CC_SHA256_Final(digest, &ctx);
    static const char kHex[] = "0123456789abcdef";
    std::string out(CC_SHA256_DIGEST_LENGTH * 2, '0');
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i) {
        out[i * 2] = kHex[(digest[i] >> 4) & 0xf];
        out[i * 2 + 1] = kHex[digest[i] & 0xf];
    }
    return out;
}

std::string ZipWriter::sanitizeEntryPath(const std::string& raw) {
    std::string s;
    s.reserve(raw.size());
    for (char c : raw) {
        if (c == '\\') c = '/';
        if (static_cast<unsigned char>(c) < 0x20) continue;
        s.push_back(c);
    }
    while (!s.empty() && s.front() == '/') s.erase(s.begin());
    // Reject path traversal segments
    std::string out;
    size_t i = 0;
    while (i < s.size()) {
        size_t j = s.find('/', i);
        if (j == std::string::npos) j = s.size();
        std::string seg = s.substr(i, j - i);
        if (!seg.empty() && seg != "." && seg != "..") {
            if (!out.empty()) out.push_back('/');
            out += seg;
        }
        i = (j == s.size()) ? j : j + 1;
    }
    return out.empty() ? "unnamed" : out;
}

ZipWriter::~ZipWriter() {
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
}

bool ZipWriter::open(const std::string& path, std::string& errOut) {
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
    path_ = path;
    offset_ = 0;
    finished_ = false;
    headers_.clear();
    records_.clear();
    fd_ = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (fd_ < 0) {
        errOut = std::string("open zip failed: ") + std::strerror(errno);
        return false;
    }
    return true;
}

bool ZipWriter::writeAll(const void* buf, size_t len, std::string& errOut) {
    const uint8_t* p = static_cast<const uint8_t*>(buf);
    size_t rem = len;
    while (rem > 0) {
        ssize_t n = ::write(fd_, p, rem);
        if (n < 0) {
            if (errno == EINTR) continue;
            errOut = std::string("write zip failed: ") + std::strerror(errno);
            return false;
        }
        p += n;
        rem -= static_cast<size_t>(n);
        offset_ += static_cast<uint64_t>(n);
    }
    return true;
}

bool ZipWriter::addBytes(const std::string& entryPath,
                         const uint8_t* data,
                         size_t size,
                         bool compress,
                         ZipEntryRecord* outRecord,
                         std::string& errOut) {
    if (fd_ < 0 || finished_) {
        errOut = "zip writer not open";
        return false;
    }
    std::string clean = sanitizeEntryPath(entryPath);
    uLong crc = crc32(0L, Z_NULL, 0);
    if (size > 0) {
        size_t pos = 0;
        while (pos < size) {
            size_t chunk = (size - pos > 0x40000000ULL) ? 0x40000000ULL : (size - pos);
            crc = crc32(crc, data + pos, static_cast<uInt>(chunk));
            pos += chunk;
        }
    }
    std::string sha = sha256Hex(data, size);

    const uint8_t* payload = data;
    size_t payloadLen = size;
    uint16_t method = 0; // STORE
    std::vector<uint8_t> compBuf;
    if (compress && size > 64 && size <= 0x3fffffffULL) {
        if (deflateRaw(data, size, compBuf) && compBuf.size() < size) {
            payload = compBuf.data();
            payloadLen = compBuf.size();
            method = 8; // DEFLATE
        }
    }

    uint16_t dosTime = 0, dosDate = 0;
    currentDosDateTime(dosTime, dosDate);

    uint64_t localOff = offset_;
    bool needZip64Sizes = (size >= 0xffffffffULL || payloadLen >= 0xffffffffULL);

    std::vector<uint8_t> extra;
    if (needZip64Sizes) {
        appendU16(extra, 0x0001);
        appendU16(extra, 16);
        appendU64(extra, size);
        appendU64(extra, payloadLen);
    }

    std::vector<uint8_t> hdr;
    hdr.reserve(30 + clean.size() + extra.size());
    appendU32(hdr, 0x04034b50);
    appendU16(hdr, needZip64Sizes ? 45 : 20);
    appendU16(hdr, 0x0800); // UTF-8 filename flag
    appendU16(hdr, method);
    appendU16(hdr, dosTime);
    appendU16(hdr, dosDate);
    appendU32(hdr, static_cast<uint32_t>(crc));
    appendU32(hdr, needZip64Sizes ? 0xffffffffU : static_cast<uint32_t>(payloadLen));
    appendU32(hdr, needZip64Sizes ? 0xffffffffU : static_cast<uint32_t>(size));
    appendU16(hdr, static_cast<uint16_t>(clean.size()));
    appendU16(hdr, static_cast<uint16_t>(extra.size()));
    hdr.insert(hdr.end(), clean.begin(), clean.end());
    hdr.insert(hdr.end(), extra.begin(), extra.end());

    if (!writeAll(hdr.data(), hdr.size(), errOut)) return false;
    if (payloadLen > 0 && !writeAll(payload, payloadLen, errOut)) return false;

    CentralHeader ch;
    ch.name = clean;
    ch.method = method;
    ch.crc = static_cast<uint32_t>(crc);
    ch.compSize = payloadLen;
    ch.uncompSize = size;
    ch.localHeaderOffset = localOff;
    ch.modTime = dosTime;
    ch.modDate = dosDate;
    headers_.push_back(std::move(ch));

    ZipEntryRecord rec;
    rec.name = clean;
    rec.uncompressedSize = size;
    rec.compressedSize = payloadLen;
    rec.crc32 = static_cast<uint32_t>(crc);
    rec.sha256 = std::move(sha);
    records_.push_back(rec);
    if (outRecord) *outRecord = rec;
    return true;
}

bool ZipWriter::addString(const std::string& entryPath,
                          const std::string& content,
                          bool compress,
                          ZipEntryRecord* outRecord,
                          std::string& errOut) {
    return addBytes(entryPath,
                    reinterpret_cast<const uint8_t*>(content.data()),
                    content.size(),
                    compress,
                    outRecord,
                    errOut);
}

bool ZipWriter::addFile(const std::string& entryPath,
                        const std::string& filePath,
                        bool compress,
                        ZipEntryRecord* outRecord,
                        std::string& errOut) {
    int rfd = ::open(filePath.c_str(), O_RDONLY);
    if (rfd < 0) {
        errOut = std::string("open source file failed: ") + std::strerror(errno);
        return false;
    }
    struct stat st{};
    if (fstat(rfd, &st) != 0 || !S_ISREG(st.st_mode)) {
        close(rfd);
        errOut = "source is not a regular file";
        return false;
    }
    if (st.st_size < 0 || static_cast<uint64_t>(st.st_size) > 512ULL * 1024ULL * 1024ULL) {
        close(rfd);
        errOut = "source file exceeds 512MB safety cap";
        return false;
    }
    std::vector<uint8_t> buf(static_cast<size_t>(st.st_size));
    size_t got = 0;
    while (got < buf.size()) {
        ssize_t n = ::read(rfd, buf.data() + got, buf.size() - got);
        if (n < 0) {
            if (errno == EINTR) continue;
            close(rfd);
            errOut = std::string("read source file failed: ") + std::strerror(errno);
            return false;
        }
        if (n == 0) break;
        got += static_cast<size_t>(n);
    }
    close(rfd);
    buf.resize(got);
    return addBytes(entryPath, buf.data(), buf.size(), compress, outRecord, errOut);
}

bool ZipWriter::finish(std::string& errOut) {
    if (fd_ < 0 || finished_) {
        errOut = "zip writer not open";
        return false;
    }
    uint64_t cdStart = offset_;
    for (const auto& ch : headers_) {
        bool needUncomp64 = ch.uncompSize >= 0xffffffffULL;
        bool needComp64 = ch.compSize >= 0xffffffffULL;
        bool needOff64 = ch.localHeaderOffset >= 0xffffffffULL;
        bool need64 = needUncomp64 || needComp64 || needOff64;

        std::vector<uint8_t> extra;
        if (need64) {
            std::vector<uint8_t> payload64;
            if (needUncomp64) appendU64(payload64, ch.uncompSize);
            if (needComp64) appendU64(payload64, ch.compSize);
            if (needOff64) appendU64(payload64, ch.localHeaderOffset);
            appendU16(extra, 0x0001);
            appendU16(extra, static_cast<uint16_t>(payload64.size()));
            extra.insert(extra.end(), payload64.begin(), payload64.end());
        }

        std::vector<uint8_t> cde;
        cde.reserve(46 + ch.name.size() + extra.size());
        appendU32(cde, 0x02014b50);
        appendU16(cde, need64 ? 45 : 20);
        appendU16(cde, need64 ? 45 : 20);
        appendU16(cde, 0x0800); // UTF-8
        appendU16(cde, ch.method);
        appendU16(cde, ch.modTime);
        appendU16(cde, ch.modDate);
        appendU32(cde, ch.crc);
        appendU32(cde, needComp64 ? 0xffffffffU : static_cast<uint32_t>(ch.compSize));
        appendU32(cde, needUncomp64 ? 0xffffffffU : static_cast<uint32_t>(ch.uncompSize));
        appendU16(cde, static_cast<uint16_t>(ch.name.size()));
        appendU16(cde, static_cast<uint16_t>(extra.size()));
        appendU16(cde, 0); // comment len
        appendU16(cde, 0); // disk start
        appendU16(cde, 0); // internal attr
        appendU32(cde, 0); // external attr
        appendU32(cde, needOff64 ? 0xffffffffU : static_cast<uint32_t>(ch.localHeaderOffset));
        cde.insert(cde.end(), ch.name.begin(), ch.name.end());
        cde.insert(cde.end(), extra.begin(), extra.end());

        if (!writeAll(cde.data(), cde.size(), errOut)) return false;
    }
    uint64_t cdSize = offset_ - cdStart;
    uint64_t count = headers_.size();
    bool needZip64Eocd = (count >= 0xffffULL || cdSize >= 0xffffffffULL || cdStart >= 0xffffffffULL);

    if (needZip64Eocd) {
        uint64_t z64Off = offset_;
        std::vector<uint8_t> z64;
        appendU32(z64, 0x06064b50);
        appendU64(z64, 44);
        appendU16(z64, 45);
        appendU16(z64, 45);
        appendU32(z64, 0);
        appendU32(z64, 0);
        appendU64(z64, count);
        appendU64(z64, count);
        appendU64(z64, cdSize);
        appendU64(z64, cdStart);
        if (!writeAll(z64.data(), z64.size(), errOut)) return false;

        std::vector<uint8_t> loc;
        appendU32(loc, 0x07064b50);
        appendU32(loc, 0);
        appendU64(loc, z64Off);
        appendU32(loc, 1);
        if (!writeAll(loc.data(), loc.size(), errOut)) return false;
    }

    std::vector<uint8_t> eocd;
    appendU32(eocd, 0x06054b50);
    appendU16(eocd, 0);
    appendU16(eocd, 0);
    appendU16(eocd, count >= 0xffffULL ? 0xffffU : static_cast<uint16_t>(count));
    appendU16(eocd, count >= 0xffffULL ? 0xffffU : static_cast<uint16_t>(count));
    appendU32(eocd, cdSize >= 0xffffffffULL ? 0xffffffffU : static_cast<uint32_t>(cdSize));
    appendU32(eocd, cdStart >= 0xffffffffULL ? 0xffffffffU : static_cast<uint32_t>(cdStart));
    appendU16(eocd, 0);
    if (!writeAll(eocd.data(), eocd.size(), errOut)) return false;

    if (fsync(fd_) != 0) {
        // non-fatal on some fs, ignore
    }
    close(fd_);
    fd_ = -1;
    finished_ = true;
    return true;
}

void ZipWriter::abortAndRemove() {
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
    if (!path_.empty()) {
        unlink(path_.c_str());
    }
}

} // namespace wxheadless
