// Linux serial IMU console. Build with build_binary.sh; no third-party libraries.
#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <glob.h>
#include <iomanip>
#include <iostream>
#include <memory>
#include <poll.h>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>
#include <vector>
#include <asm/termbits.h>
#include <asm/ioctls.h>

using Bytes = std::vector<uint8_t>;
using Clock = std::chrono::steady_clock;
static volatile sig_atomic_t interrupted = 0;
static void on_signal(int signum) { interrupted = signum; }
static double now() { return std::chrono::duration<double>(Clock::now().time_since_epoch()).count(); }
static void pause_ms(int ms) { std::this_thread::sleep_for(std::chrono::milliseconds(ms)); }
static void require(bool ok, const std::string& message) { if (!ok) throw std::runtime_error(message); }
static uint16_t u16(const uint8_t* p) { return p[0] | (uint16_t(p[1]) << 8); }
static int32_t i32(const uint8_t* p) {
    uint32_t v = uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
    int32_t result; std::memcpy(&result, &v, 4); return result;
}
static float f32(const uint8_t* p) {
    uint32_t v = uint32_t(i32(p)); float result; std::memcpy(&result, &v, 4); return result;
}
static std::array<uint8_t, 2> checksum(const uint8_t* p, size_t n) {
    uint8_t a = 0, b = 0;
    for (size_t i = 0; i < n; ++i) { a += p[i]; b += a; }
    return {a, b};
}
static bool yes_valid(const Bytes& b, size_t at, size_t n) {
    if (at + n > b.size()) return false;
    auto ck = checksum(b.data() + at + 2, n - 4);
    return ck[0] == b[at + n - 2] && ck[1] == b[at + n - 1];
}
static Bytes yes_command(int cls, int op, const Bytes& payload = {}) {
    require(payload.size() <= 8191 && op >= 0 && op <= 2, "无效的 Yesense 命令");
    size_t word = (payload.size() << 3) | op;
    Bytes b{0x59, 0x53, uint8_t(cls), uint8_t(word), uint8_t(word >> 8)};
    b.insert(b.end(), payload.begin(), payload.end());
    auto ck = checksum(b.data() + 2, b.size() - 2);
    b.insert(b.end(), ck.begin(), ck.end()); return b;
}
static uint16_t crc16(const uint8_t* p, size_t n, uint16_t crc = 0) {
    for (size_t i = 0; i < n; ++i) {
        crc ^= uint16_t(p[i]) << 8;
        for (int j = 0; j < 8; ++j) crc = uint16_t((crc << 1) ^ ((crc & 0x8000) ? 0x1021 : 0));
    }
    return crc;
}

// Frames share a sync word but output length and parameter length occupy different bits.
// Scan past incomplete candidates so a telemetry header cannot hide a later valid reply.
static bool take_yes(Bytes& b, Bytes& frame, bool parameter, int cls = -1, int op = -1) {
    size_t keep = b.size();
    for (size_t i = 0; i < b.size(); ++i) {
        if (b[i] != 0x59) continue;
        if (i + 1 == b.size()) { keep = std::min(keep, i); break; }
        if (b[i + 1] != 0x53) continue;
        if (i + 5 > b.size()) { keep = std::min(keep, i); continue; }
        size_t output_n = size_t(b[i + 4]) + 7;
        size_t param_n = size_t(u16(b.data() + i + 3) >> 3) + 7;
        bool output_ok = yes_valid(b, i, output_n);
        bool param_ok = yes_valid(b, i, param_n);
        bool wanted = parameter ? (param_ok && (cls < 0 || b[i + 2] == cls) &&
                                    (op < 0 || (b[i + 3] & 7) == op)) : output_ok;
        if (wanted) {
            size_t n = parameter ? param_n : output_n;
            frame.assign(b.begin() + i, b.begin() + i + n);
            b.erase(b.begin(), b.begin() + i + n); return true;
        }
        if (output_ok || param_ok) {
            size_t n = output_ok ? output_n : param_n;
            b.erase(b.begin(), b.begin() + i + n);
            return take_yes(b, frame, parameter, cls, op);
        }
        if (i + (parameter ? param_n : output_n) > b.size()) keep = std::min(keep, i);
    }
    b.erase(b.begin(), b.begin() + keep);
    return false;
}

static bool usb_yesense(const std::string& port);

class SerialDisconnected : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

class Serial {
    int fd_ = -1;
    [[noreturn]] void fail(const std::string& operation, int code) const {
        std::string detail = path + ": " + operation + ": " + std::strerror(code) + "（errno=" + std::to_string(code) + "）";
        if (code == EIO || code == ENODEV || code == ENXIO || code == EBADF)
            throw SerialDisconnected(detail + "；连接已失效，请重新 scan 并选择设备，串口编号可能已变化");
        throw std::runtime_error(detail);
    }
public:
    std::string path;
    int baud;
    Serial(const std::string& name, int speed) : path(name), baud(speed) {
        fd_ = open(name.c_str(), O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
        if (fd_ < 0) fail("打开串口失败", errno);
        try {
            require(flock(fd_, LOCK_EX | LOCK_NB) == 0, name + ": 串口被占用");
            set_baud(speed);
            // Allow native Yesense CDC firmware to settle after open, also on reconnect.
            if (usb_yesense(name)) pause_ms(150);
        } catch (...) { close(fd_); fd_ = -1; throw; }
    }
    Serial(const Serial&) = delete;
    Serial& operator=(const Serial&) = delete;
    ~Serial() { if (fd_ >= 0) close(fd_); }
    void set_baud(int speed) {
        termios2 t{};
        if (ioctl(fd_, TCGETS2, &t) < 0) fail("无法读取串口属性", errno);
        t.c_iflag = 0; t.c_oflag = 0; t.c_lflag = 0;
        t.c_cflag = BOTHER | CS8 | CREAD | CLOCAL;
        t.c_ispeed = t.c_ospeed = speed; t.c_cc[VMIN] = 0; t.c_cc[VTIME] = 0;
        if (ioctl(fd_, TCSETS2, &t) < 0) fail("设置波特率失败", errno);
        baud = speed; clear();
    }
    void clear() {
        while (ioctl(fd_, TCFLSH, 0) < 0) {
            if (errno == EINTR && !interrupted) continue;
            fail("清理输入失败", errno);
        }
    }
    Bytes read_chunk(int ms = 40) {
        pollfd p{fd_, POLLIN, 0};
        int result = poll(&p, 1, ms);
        if (result < 0 && errno == EINTR) return {};
        if (result < 0) fail("poll 失败", errno);
        if (!result) return {};
        if (p.revents & (POLLERR | POLLHUP | POLLNVAL))
            throw SerialDisconnected(path + ": 设备已断开，请重新 scan 并选择设备，串口编号可能已变化");
        uint8_t buf[4096]; ssize_t n = read(fd_, buf, sizeof(buf));
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return {};
        if (n < 0) fail("读取失败", errno);
        return Bytes(buf, buf + n);
    }
    void write_all(const Bytes& b) {
        size_t offset = 0; double deadline = now() + 1;
        while (offset < b.size()) {
            require(!interrupted && now() < deadline, path + ": 写入超时或已中断");
            ssize_t n = write(fd_, b.data() + offset, b.size() - offset);
            if (n > 0) offset += size_t(n);
            else if (n < 0 && errno != EAGAIN && errno != EINTR) fail("写入失败", errno);
            else { pollfd p{fd_, POLLOUT, 0}; poll(&p, 1, 20); }
        }
    }
};
static void append(Bytes& b, const Bytes& chunk) { b.insert(b.end(), chunk.begin(), chunk.end()); }
static Bytes yes_request(Serial& s, int cls, int op = 0, const Bytes& payload = {},
                         double timeout = 0.65) {
    s.clear(); s.write_all(yes_command(cls, op, payload));
    Bytes b, frame; double deadline = now() + timeout;
    while (now() < deadline && !interrupted) {
        append(b, s.read_chunk());
        if (take_yes(b, frame, true, cls, op)) return Bytes(frame.begin() + 5, frame.end() - 2);
    }
    throw std::runtime_error("Yesense 无有效应答: class=" + std::to_string(cls));
}

static std::string hip_request(Serial& s, const std::string& command, double timeout = 1.5,
                               bool allow_silent = false) {
    s.clear(); std::string wire = command + "\r\n";
    s.write_all(Bytes(wire.begin(), wire.end()));
    std::string text, lines; Bytes b; double deadline = now() + timeout;
    while (now() < deadline && !interrupted) {
        append(b, s.read_chunk());
        // Exclude binary envelopes, including corrupt payloads, from ASCII ACK parsing.
        while (!b.empty()) {
            if (b[0] == 0x5a) {
                if (b.size() < 2) break;
                if (b[1] == 0xa5) {
                    if (b.size() < 6) break;
                    size_t n = u16(b.data() + 2) + 6;
                    if (n <= 512 && n > 6) {
                        if (b.size() < n) break;
                        // A telemetry frame can fall between fragments of one
                        // reply line. Preserve the line across valid frames.
                        const auto* p = b.data();
                        if (crc16(p + 6, n - 6, crc16(p, 4)) != u16(p + 4)) text.clear();
                        b.erase(b.begin(), b.begin() + n);
                        continue;
                    }
                }
            }
            uint8_t c = b.front(); b.erase(b.begin());
            if (c == '\n') {
                if (text == "ERR") throw std::runtime_error("HiPNUC 拒绝命令: " + command);
                if (text == "OK") return lines;
                if (text.find('=') != std::string::npos) lines += text + "\n";
                text.clear();
            } else if (c == '\r') { /* CRLF */ }
            else if (c >= 32 && c <= 126 && text.size() < 256) text += char(c);
            else text.clear();
        }
    }
    if (allow_silent && !interrupted) return lines;
    throw std::runtime_error("HiPNUC 无有效应答: " + command);
}
static std::string field(const std::string& lines, const std::string& key) {
    auto at = lines.find(key + "=");
    if (at == std::string::npos) return {};
    at += key.size() + 1; return lines.substr(at, lines.find('\n', at) - at);
}
static std::string product(const Bytes& p, int subtype) {
    if (p.size() < 2 || p[0] != subtype || p[1] == 0 || p[1] > p.size() - 2) return {};
    std::string name;
    for (size_t i = 2; i < size_t(p[1]) + 2 && p[i]; ++i) {
        if (p[i] < 32 || p[i] > 126) return {};
        name += char(p[i]);
    }
    return name;
}
static std::vector<std::string> paths(const std::string& pattern) {
    glob_t g{}; std::vector<std::string> result;
    if (glob(pattern.c_str(), 0, nullptr, &g) == 0)
        for (size_t i = 0; i < g.gl_pathc; ++i) result.emplace_back(g.gl_pathv[i]);
    globfree(&g); return result;
}
static bool usb_yesense(const std::string& port) {
    auto at = port.find_last_of('/');
    std::string base = "/sys/class/tty/" + port.substr(at + 1) + "/device/../";
    std::string vid, pid;
    std::ifstream(base + "idVendor") >> vid; std::ifstream(base + "idProduct") >> pid;
    return vid == "5953" && pid == "5543";
}
static const std::array<int, 5> bauds{115200, 230400, 256000, 460800, 921600};
enum State { Waiting, Running, Success, Failed, Skipped, OpenError };
using Grid = std::array<std::array<State, 2>, 5>;
static size_t display_width(const std::string& s) {
    size_t width = 0;
    for (size_t i = 0; i < s.size();) {
        uint32_t cp = uint8_t(s[i++]);
        if (cp >= 0xc0) {
            int extra = cp >= 0xf0 ? 3 : cp >= 0xe0 ? 2 : 1;
            cp &= (1u << (6 - extra)) - 1;
            while (extra-- && i < s.size()) cp = (cp << 6) | (uint8_t(s[i++]) & 63);
        }
        bool wide = (cp >= 0x2e80 && cp <= 0xa4cf) || (cp >= 0xac00 && cp <= 0xd7a3) ||
                    (cp >= 0xff01 && cp <= 0xff60) || (cp >= 0x20000 && cp <= 0x3ffff);
        width += wide ? 2 : 1;
    }
    return width;
}
static std::string cell(const std::string& s, size_t width) {
    return s + std::string(width > display_width(s) ? width - display_width(s) : 0, ' ');
}
static std::string table(const std::vector<std::string>& ports, const std::vector<Grid>& grids) {
    static const std::array<std::string, 6> labels{"等待", "检测中", "成功", "失败", "跳过", "打开失败"};
    std::ostringstream out;
    for (size_t p = 0; p < ports.size(); ++p) {
        out << ports[p] << "\n┌────────┬────────────────┬────────────────┐\n"
            << "│ " << cell("波特率", 6) << " │ " << cell("元生 Yesense", 14) << " │ " << cell("超核 HiPNUC", 14) << " │\n"
            << "├────────┼────────────────┼────────────────┤\n";
        for (size_t b = 0; b < bauds.size(); ++b)
            out << "│ " << cell(std::to_string(bauds[b]), 6) << " │ " << cell(labels[grids[p][b][0]], 14)
                << " │ " << cell(labels[grids[p][b][1]], 14) << " │\n";
        out << "└────────┴────────────────┴────────────────┘\n";
    }
    return out.str();
}
struct Match {
    std::unique_ptr<Serial> serial;
    std::string brand, model;
    int device_baud = 0;
    std::string port;
};
static int read_baud(Match& m) {
    try {
        if (m.brand == "Yesense") {
            auto reply = yes_request(*m.serial, 2, 0, {}, 0.3);
            const std::array<int, 10> values{0, 9600, 38400, 115200, 460800, 921600, 19200, 57600, 76800, 230400};
            if (reply.size() == 1 && reply[0] < values.size()) return values[reply[0]];
        } else {
            auto value = field(hip_request(*m.serial, "LOG COMCONFIG", 0.4), "BAUD");
            if (!value.empty() && value.size() <= 7 && value.find_first_not_of("0123456789") == std::string::npos)
                return std::stoi(value);
        }
    } catch (const std::exception&) {}
    return 0;
}
static std::vector<Match> scan(const std::vector<std::string>& ports) {
    require(!ports.empty(), "没有找到串口，请插入 IMU 或使用 -p 指定串口");
    std::cout << "[扫描] " << ports.size() << " 个串口并行检测\n";
    std::vector<Grid> grids(ports.size()); std::vector<std::string> errors(ports.size());
    std::vector<Match> results(ports.size());
    double started = now(); std::vector<std::thread> workers;
    // Each worker owns one port, its result and its table rows until join.
    for (size_t p = 0; p < ports.size(); ++p) workers.emplace_back([&, p] {
        bool prefer_yes = usb_yesense(ports[p]);
        for (size_t b : {4u, 0u, 3u, 1u, 2u}) {
            if (results[p].serial || interrupted) break;
            try {
                auto serial = std::make_unique<Serial>(ports[p], bauds[b]);
                for (int turn = 0; turn < 2 && !interrupted; ++turn) {
                    int brand = prefer_yes ? turn : 1 - turn;
                    grids[p][b][brand] = Running; std::string model;
                    try {
                        if (brand == 0) {
                            for (int subtype : {2, 4}) {
                                try { model = product(yes_request(*serial, 0, 0, {uint8_t(subtype)}, 0.3), subtype); }
                                catch (const std::exception&) {}
                                if (!model.empty() || interrupted) break;
                            }
                        } else {
                            // Binary probes at another baud can leave an unfinished ASCII command.
                            serial->write_all({'\r', '\n'}); pause_ms(20);
                            model = field(hip_request(*serial, "LOG VERSION", 0.3), "PNAME");
                        }
                    } catch (const std::exception&) {}
                    if (!model.empty()) {
                        results[p] = {std::move(serial), brand == 0 ? "Yesense" : "HiPNUC", model, 0, ports[p]};
                        grids[p][b][brand] = Success;
                        results[p].device_baud = read_baud(results[p]);
                        break;
                    }
                    grids[p][b][brand] = interrupted ? Skipped : Failed;
                }
            } catch (const std::exception& e) {
                errors[p] = e.what(); grids[p][b] = {OpenError, OpenError};
                break;
            }
        }
    });
    for (auto& worker : workers) worker.join();
    for (auto& grid : grids) for (auto& row : grid) for (auto& state : row)
        if (state == Waiting || state == Running) state = Skipped;
    std::cout << table(ports, grids);
    for (const auto& error : errors) if (!error.empty()) std::cerr << error << '\n';
    require(!interrupted, "检测已取消");
    std::vector<Match> matches;
    for (auto& result : results) if (result.serial) {
        std::cout << "识别成功: brand=" << result.brand << " model=" << result.model << " port=" << result.serial->path
                  << " 设备波特率=" << (result.device_baud ? std::to_string(result.device_baud) : "未知（参数读取失败）")
                  << " 连接波特率=" << result.serial->baud << '\n';
        matches.push_back(std::move(result));
    }
    require(!matches.empty(), "未识别到 Yesense 或 HiPNUC IMU（已校验参数响应；请检查接线或串口占用）");
    std::cout << "共识别 " << matches.size() << " 台 IMU，耗时 " << std::fixed << std::setprecision(2) << now() - started << " s\n";
    return matches;
}
static std::vector<Match> scan(const std::string& explicit_port) {
    if (!explicit_port.empty()) return scan(std::vector<std::string>{explicit_port});
    auto ports = paths("/dev/ttyUSB*"); auto acm = paths("/dev/ttyACM*");
    ports.insert(ports.end(), acm.begin(), acm.end()); std::sort(ports.begin(), ports.end());
    return scan(ports);
}

static void yes_write(Serial& s, int cls, const Bytes& payload, int op = 2) {
    auto reply = yes_request(s, cls, op, payload);
    if (reply == Bytes{0}) return;
    std::ostringstream error;
    error << "Yesense 写入失败: " << (reply == Bytes{0xff} ? "设备返回 0xFF，拒绝命令" : "应答格式异常，不能判定成功")
          << "; class=0x" << std::hex << std::setfill('0') << std::setw(2) << cls
          << "; 操作=" << (op == 2 ? "Flash" : "RAM") << "; 请求数据=";
    for (auto byte : payload) error << std::setw(2) << int(byte) << ' ';
    error << "; 应答数据=";
    if (reply.empty()) error << "<空>";
    for (auto byte : reply) error << std::setw(2) << int(byte) << ' ';
    if (cls == 5) error << "；该固件是否支持此校零指令、执行条件是否满足需进一步确认，不自动重试";
    throw std::runtime_error(error.str());
}
static void configure(Match& m, bool dry) {
    auto& s = *m.serial;
    if (dry) {
        std::cout << "只读识别完成；目标 921600 baud / " << (m.brand == "Yesense" ? 200 : 500) << " Hz，未写配置。\n";
        return;
    }
    std::cout << "[配置] 921600 baud / " << (m.brand == "Yesense" ? 200 : 500) << " Hz，保存并读回\n";
    if (m.brand == "Yesense") {
        s.clear(); s.write_all(yes_command(2, 2, {5})); pause_ms(100); s.set_baud(921600);
        yes_write(s, 3, {9});
        require(yes_request(s, 2) == Bytes{5}, "Yesense 波特率读回不符");
        require(yes_request(s, 3) == Bytes{9}, "Yesense 输出频率读回不符");
        std::string port = s.path; m.serial.reset(); pause_ms(150);
        m.serial = std::make_unique<Serial>(port, 921600);
        require(yes_request(*m.serial, 2) == Bytes{5}, "Yesense 重连后波特率读回不符");
        require(yes_request(*m.serial, 3) == Bytes{9}, "Yesense 重连后频率读回不符");
    } else {
      try {
        hip_request(s, "LOG DISABLE"); hip_request(s, "SERIALCONFIG 921600", 0.8);
        pause_ms(100); s.set_baud(921600); hip_request(s, "LOG DISABLE");
        hip_request(s, "LOG HI91 ONTIME 0.002"); hip_request(s, "SAVECONFIG");
        hip_request(s, "REBOOT", 0.3, true); pause_ms(1000);
        hip_request(s, "LOG DISABLE"); auto reply = hip_request(s, "LOG COMCONFIG");
        bool ok = field(reply, "BAUD") == "921600" &&
            (reply.find("HI91=2\n") != std::string::npos || reply.find("HI91, ONTIME=2\n") != std::string::npos || reply.find("HI91=ONTIME=2\n") != std::string::npos);
        hip_request(s, "LOG ENABLE"); require(ok, "HiPNUC 重启后配置读回不符: " + reply);
      } catch (...) {
        try { hip_request(s, "LOG ENABLE", 0.3); } catch (...) {}
        throw;
      }
    }
    m.device_baud = 921600;
    std::cout << "配置完成: port=" << m.serial->path << " 设备波特率=921600 输出频率="
              << (m.brand == "Yesense" ? 200 : 500) << " Hz，参数读回通过。\n";
}

struct Sample {
    std::array<double, 3> euler{NAN, NAN, NAN}, gyro{NAN, NAN, NAN}, accel{NAN, NAN, NAN};
    double temperature = NAN;
    int hip_status = -1;
};
static bool finite3(const std::array<double, 3>& v) {
    return std::all_of(v.begin(), v.end(), [](double x) { return std::isfinite(x); });
}
static Sample yes_sample(const Bytes& frame) {
    Sample s; size_t end = frame.size() - 2;
    for (size_t at = 5; at + 2 <= end;) {
        int id = frame[at], n = frame[at + 1]; at += 2;
        if (at + n > end) return Sample{};
        if (n == 12 && (id == 0x10 || id == 0x20 || id == 0x40)) {
            std::array<double, 3> v;
            for (size_t j = 0; j < 3; ++j) v[j] = i32(frame.data() + at + j * 4) * 1e-6;
            if (id == 0x40) { s.euler = {v[1], v[0], v[2]}; }
            else if (id == 0x20) s.gyro = v;
            else s.accel = v;
        } else if (id == 1 && n == 2) s.temperature = int16_t(u16(frame.data() + at)) * 0.01;
        at += size_t(n);
    }
    return s;
}
static bool take_hip(Bytes& b, Sample& sample) {
    size_t keep = b.size();
    for (size_t i = 0; i < b.size(); ++i) {
        if (b[i] != 0x5a) continue;
        if (i + 1 == b.size()) { keep = std::min(keep, i); break; }
        if (b[i + 1] != 0xa5) continue;
        if (i + 6 > b.size()) { keep = std::min(keep, i); continue; }
        size_t n = u16(b.data() + i + 2) + 6;
        if (n <= 6 || n > 512) continue;
        if (i + n > b.size()) { keep = std::min(keep, i); continue; }
        auto p = b.data() + i;
        if (crc16(p + 6, n - 6, crc16(p, 4)) != u16(p + 4)) continue;
        bool decoded = false; sample = Sample{};
        if (p[6] == 0x91 && n == 82) {
            sample.hip_status = u16(p + 7);
            sample.temperature = int8_t(p[9]);
            for (size_t j = 0; j < 3; ++j) {
                sample.accel[j] = f32(p + 18 + j * 4) * 9.8;
                sample.gyro[j] = f32(p + 30 + j * 4);
                sample.euler[j] = f32(p + 54 + j * 4);
            }
            decoded = true;
        }
        b.erase(b.begin(), b.begin() + i + n);
        if (decoded) return true;
        return take_hip(b, sample);
    }
    b.erase(b.begin(), b.begin() + keep); return false;
}
struct Stats {
    std::array<double, 3> euler{}, angle_last{}, angle_now{}, angle_min{}, angle_max{}, gyro_square{};
    double gyro_max = 0;
    unsigned hip_status = 0;
    size_t euler_count = 0, gyro_count = 0, frames = 0;
    void add(const Sample& s) {
        ++frames;
        if (s.hip_status >= 0) hip_status |= unsigned(s.hip_status);
        if (finite3(s.euler)) {
            ++euler_count;
            for (size_t j = 0; j < 3; ++j) {
                if (euler_count == 1) angle_now[j] = angle_min[j] = angle_max[j] = s.euler[j];
                else angle_now[j] += std::remainder(s.euler[j] - angle_last[j], 360.0);
                angle_last[j] = s.euler[j];
                angle_min[j] = std::min(angle_min[j], angle_now[j]);
                angle_max[j] = std::max(angle_max[j], angle_now[j]);
                euler[j] += (angle_now[j] - euler[j]) / double(euler_count);
            }
        }
        if (finite3(s.gyro)) {
            ++gyro_count;
            for (size_t j = 0; j < 3; ++j) {
                gyro_square[j] += s.gyro[j] * s.gyro[j];
                gyro_max = std::max(gyro_max, std::abs(s.gyro[j]));
            }
        }
    }
    double gyro_rms() const {
        return gyro_count ? std::sqrt(*std::max_element(gyro_square.begin(), gyro_square.end()) / double(gyro_count)) : NAN;
    }
    double angle_span() const {
        // shortcut: Euler ranges can overreject near pitch +/-90; use quaternions if those poses must be zeroed.
        double span = 0;
        for (size_t j = 0; j < 3; ++j) span = std::max(span, angle_max[j] - angle_min[j]);
        return span;
    }
};
static void print_sample(const Sample& s) {
    std::cout << std::fixed << std::setprecision(3);
    for (const auto& group : {s.euler, s.gyro, s.accel}) {
        for (double v : group) { if (std::isfinite(v)) std::cout << std::setw(11) << v; else std::cout << std::setw(11) << "--"; }
        std::cout << " |";
    }
    if (std::isfinite(s.temperature)) std::cout << std::setw(7) << s.temperature;
    else std::cout << std::setw(7) << "--";
    std::cout << '\n';
}
static Stats capture(Match& m, double duration, bool view = false) {
    auto& ser = *m.serial; ser.clear(); Bytes b, frame;
    Stats stats; Sample latest; double start = now(), next_display = start;
    while (!interrupted && (duration == 0 || now() - start < duration)) {
        append(b, ser.read_chunk()); Sample s;
        while (m.brand == "Yesense" ? take_yes(b, frame, false) : take_hip(b, s)) {
            if (m.brand == "Yesense") s = yes_sample(frame);
            if (!finite3(s.euler) && !finite3(s.gyro) && !finite3(s.accel)) continue;
            stats.add(s);
            if (finite3(s.euler)) latest.euler = s.euler;
            if (finite3(s.gyro)) latest.gyro = s.gyro;
            if (finite3(s.accel)) latest.accel = s.accel;
            if (std::isfinite(s.temperature)) latest.temperature = s.temperature;
        }
        if (view && stats.frames && now() >= next_display) { print_sample(latest); next_display = now() + 0.2; }
        require(now() - start < 2.0 || stats.frames, "没有有效数据，请检查输出报文（超核需 HI91）、波特率和串口占用");
    }
    require(!interrupted, "已取消");
    if (view) {
        require(stats.frames > 0, "没有有效 IMU 数据");
        std::cout << "结束: " << stats.frames << " 帧，" << std::setprecision(1) << stats.frames / (now() - start) << " Hz\n";
    } else {
        require(stats.euler_count > 0, "窗口内没有有效欧拉角，无法校验零点");
        for (auto& v : stats.euler) v = std::remainder(v, 360.0);
    }
    return stats;
}
struct Options {
    std::string port, command;
    std::filesystem::path firmware_path;
    int mode = 3;
    double window = 3, static_limit = 1, duration = 0;
    bool dry = false, yes = false, no_save = false;
};
static void report(const std::string& label, const Stats& s) {
    std::cout << label << ": roll=" << s.euler[0] << " pitch=" << s.euler[1] << " yaw=" << s.euler[2]
              << " deg；gyro RMS=" << s.gyro_rms() << " / 峰值=" << s.gyro_max
              << " deg/s；姿态变化=" << s.angle_span() << "°；" << s.euler_count << " 帧\n";
    if (s.hip_status & 8) std::cout << "[状态] HiPNUC 陀螺零偏尚未收敛（WB_CONV），建议继续静置；姿态设零不会校准陀螺零偏。\n";
}
static void check_static(const Stats& s, const Options& o) {
    require(s.gyro_count > 0, "缺少有效角速度，无法确认静止，拒绝校零");
    require(s.gyro_count >= 2 && s.euler_count >= 2, "有效采样不足，请延长 --window 后重试");
    require(!(s.hip_status & 0x60), "HiPNUC 窗口内存在加速度计或陀螺仪量程饱和，拒绝校零");
    require(!(s.hip_status & 0x80), "HiPNUC 姿态尚未收敛（ATT_CONV），请保持静止后重试");
    std::ostringstream error; error << std::fixed << std::setprecision(2);
    if (!(s.gyro_rms() <= o.static_limit)) {
        error << "角速度 RMS " << s.gyro_rms() << " deg/s 超过阈值 " << o.static_limit
              << " deg/s，静止检查未通过，拒绝继续校零";
        throw std::runtime_error(error.str());
    }
    // Engineering guard against slow rotation and brief moves; not a vendor universal limit.
    if (s.angle_span() > 1.0) {
        error << "窗口内姿态变化 " << s.angle_span() << "° 超过 1.00°，请保持参考姿态静止";
        throw std::runtime_error(error.str());
    }
    if (o.mode == 3 && !(std::max(std::abs(s.euler[0]), std::abs(s.euler[1])) < 5)) {
        error << "mode 3 要求 |roll|、|pitch| < 5°；当前 roll=" << s.euler[0]
              << " pitch=" << s.euler[1] << " deg，请先调平或检查安装方向";
        throw std::runtime_error(error.str());
    }
}
static bool zero_ok(const Stats& s, int mode) {
    return mode == 1 ? std::abs(s.euler[2]) <= 0.05 :
        std::max(std::abs(s.euler[0]), std::abs(s.euler[1])) <= 0.05;
}
static void calibrate(Match& m, const Options& o) {
    auto before = capture(m, o.window); report("当前姿态", before); check_static(before, o);
    if (!o.yes) {
        require(isatty(STDIN_FILENO), "非交互环境请使用 --yes 确认校零");
        std::cout << (o.mode == 3 ? "确认 IMU 已调平且静止，手已离开。" :
                      o.mode == 2 ? "将当前姿态设为相对零点，确认参考姿态正确、IMU 静止且手已离开。" :
                                    "将当前航向置零，确认 IMU 静止且手已离开。")
                  << "输入 yes 继续: " << std::flush;
        std::string answer; std::getline(std::cin, answer); require(answer == "yes", "已取消，未写设备");
    }
    auto recheck = capture(m, std::min(o.window, 1.0)); report("写入前复查", recheck); check_static(recheck, o);
    if (m.brand == "Yesense")
        yes_write(*m.serial, 5, {uint8_t(o.mode == 1 ? 0x12 : 0x11), 4, 0, 0, 0, 0}, o.no_save ? 1 : 2);
    else hip_request(*m.serial, "CONFIG ATT RST " + std::to_string(o.mode));
    pause_ms(300); auto after = capture(m, std::min(o.window, 2.0)); report("校零后", after);
    try {
        check_static(after, o);
        require(zero_ok(after, o.mode), "校零未达到 0.05° 容差");
    } catch (const std::exception& e) {
        throw std::runtime_error(std::string("校零后校验未通过: ") + e.what() +
            (m.brand == "Yesense" && !o.no_save ? "；设备已执行 Flash 操作，请检查" : "；未保存 Flash"));
    }
    bool temporary_heading = m.brand == "HiPNUC" && o.mode == 1;
    if (!o.no_save && m.brand == "HiPNUC" && !temporary_heading) hip_request(*m.serial, "SAVECONFIG");
    std::cout << "校零通过；" << (temporary_heading ? "超核航向复位仅临时生效，重启失效。" :
                                 o.no_save ? "仅 RAM，掉电失效。" : "已保存 Flash。") << '\n';
}
static void verify(Match& m, const Options& o) {
    auto baseline = capture(m, o.window); report("当前零点", baseline);
    if (m.brand == "Yesense") {
        require(zero_ok(baseline, o.mode), "零点检查未通过（0.05° 容差）");
        std::cout << "零点读回通过；元生无撤销校平命令，未做反证跳变。\n"; return;
    }
    check_static(baseline, o);
    std::cout << "[检查] 取消校平后重新校平并保存 Flash\n";
    hip_request(*m.serial, "CONFIG ATT RST 5");
    try {
        auto absolute = capture(m, o.window); report("绝对姿态", absolute); check_static(absolute, o);
        hip_request(*m.serial, "CONFIG ATT RST 3");
        auto after = capture(m, o.window); report("重新校平", after);
        check_static(after, o);
        require(zero_ok(after, 3), "重新校平未通过，未保存");
        hip_request(*m.serial, "SAVECONFIG");
        double delta = std::abs(absolute.euler[0] - baseline.euler[0]) + std::abs(absolute.euler[1] - baseline.euler[1]);
        std::cout << "取消校平后偏移 " << delta << "°；" << (delta > .1 ? "零点真实生效" : "偏移极小，请人工确认") << '\n';
    } catch (...) {
        // Restore leveling in RAM on failure; never save an unchecked pose.
        try { hip_request(*m.serial, "CONFIG ATT RST 3"); } catch (...) {}
        throw;
    }
}
static void help() {
    std::cout << "用法: imu-tool [-p 串口] [命令] [选项]\n"
              << "  firmware                  查询选中的超核 IMU 固件版本\n"
              << "  update 固件路径           使用指定的固件升级超核 IMU\n"
              << "                           恢复时加 -p 串口，可等待串口出现；提示后 60 秒内重新上电\n"
              << "  configure [--dry-run]    识别并配置；--dry-run 只读\n"
              << "  view [--duration 秒]     查看姿态、角速度、加速度和温度\n"
              << "  zero                     姿态设零（不修改陀螺零偏）、读回并保存\n"
              << "  setup                    配置后校零\n"
              << "  verify                   元生检查零点；超核撤销后重新校平并保存\n"
              << "  scan [-p 串口]           扫描并更新已发现设备列表\n"
              << "  devices                  查看已发现设备及当前选择\n"
              << "  select 编号              选中设备，后续动作持续使用它\n"
              << "  port [路径|auto]         查看/设置默认串口\n"
              << "  help / quit / exit       帮助 / 退出\n"
              << "校零选项: --mode 1|2|3 --window 秒 --static-limit deg/s --no-save --yes\n"
              << "静止检查: 每轴 gyro RMS ≤ static-limit（默认 1 deg/s），姿态变化 ≤ 1°。\n"
              << "mode 1 航向；mode 2 当前姿态设相对零点；mode 3 水平校平（roll/pitch < 5°）。\n"
              << "超核需姿态收敛；mode 1 重启失效，不写 Flash。\n"
              << "不带命令进入终端；Tab 补全命令、选项和串口，上下键查看历史。\n"
              << "先 scan，再 select 编号；选择保留到本次终端退出或重新扫描。\n";
}
static Options parse(const std::vector<std::string>& args, const std::string& default_port) {
    Options o; o.port = default_port;
    for (size_t i = 0; i < args.size(); ++i) {
        const auto& a = args[i];
        auto value = [&]() { require(i + 1 < args.size(), "缺少参数: " + a); return args[++i]; };
        auto number = [&]() {
            std::string v = value(); size_t n = 0; double x = std::stod(v, &n);
            require(n == v.size() && std::isfinite(x) && x > 0, "数值参数必须是有限正数: " + a); return x;
        };
        if (a == "-p" || a == "--port") o.port = value();
        else if (a == "-m" || a == "--mode") {
            auto v = value(); require(v == "1" || v == "2" || v == "3", "mode 仅支持 1、2、3"); o.mode = v[0] - '0';
        } else if (a == "--window") o.window = number();
        else if (a == "--static-limit") o.static_limit = number();
        else if (a == "--duration") o.duration = number();
        else if (a == "--dry-run") o.dry = true;
        else if (a == "--yes") o.yes = true;
        else if (a == "--no-save") o.no_save = true;
        else if (a == "-h" || a == "--help") o.command = "help";
        else {
            require(o.command.empty() && (a == "configure" || a == "setup" || a == "zero" ||
                a == "view" || a == "verify" || a == "help" || a == "shell" ||
                a == "scan" || a == "devices" || a == "update" || a == "firmware"),
                "未知命令或选项: " + a);
            o.command = a;
            if (o.command == "update") {
                require(i + 1 < args.size() && !args[i + 1].empty() && args[i + 1].front() != '-',
                        "用法: update 固件路径");
                o.firmware_path = std::filesystem::absolute(value());
                require(std::filesystem::is_regular_file(o.firmware_path),
                        "找不到固件文件: " + o.firmware_path.string());
            }
        }
    }
    require(!o.dry || o.command == "configure", "--dry-run 只用于 configure");
    if (o.port == "auto") o.port.clear();
    return o;
}

static std::filesystem::path update_script() {
    namespace fs = std::filesystem;
    const auto executable_dir = fs::canonical("/proc/self/exe").parent_path();
    for (const auto& directory : {executable_dir, executable_dir.parent_path()}) {
        auto script = directory / "config" / "imu_tool_update.py";
        if (fs::is_regular_file(script)) return script;
    }
    throw std::runtime_error("找不到 config/imu_tool_update.py，请安装完整的固件升级文件");
}

static void run_update_process(std::vector<std::string> arguments) {
    std::vector<char*> argv;
    for (auto& argument : arguments) argv.push_back(argument.data());
    argv.push_back(nullptr);
    require(!interrupted, "升级已取消");
    const pid_t pid = fork();
    require(pid >= 0, "无法启动固件升级程序");
    if (pid == 0) {
        execvp(argv.front(), argv.data());
        perror("启动 python3 失败");
        _exit(127);
    }
    int status = 0;
    pid_t result;
    do {
        result = waitpid(pid, &status, 0);
    } while (result < 0 && errno == EINTR);
    require(result == pid, "无法获取固件升级程序状态");
    require(WIFEXITED(status) && WEXITSTATUS(status) == 0,
            "升级程序未成功完成，请查看上方输出；恢复升级可指定原串口重试");
}

static std::string hipnuc_version(const std::string& identity) {
    auto version = field(identity, "APP_VER");
    return version.empty() ? field(identity, "SW_VERSION") : version;
}

static std::string hipnuc_identity(Match& match) {
    // LOG VERSION is read-only. Retry an acknowledged but incomplete reply.
    for (int attempt = 0; attempt < 3; ++attempt) {
        const auto identity = hip_request(*match.serial, "LOG VERSION");
        const auto model = field(identity, "PNAME");
        if (model.empty()) continue;
        require(model == match.model,
                "超核 IMU 型号不符（扫描: " + match.model + "，当前: " + model + "），请重新 scan");
        if (!hipnuc_version(identity).empty()) return identity;
    }
    throw std::runtime_error("超核 IMU 的版本应答不完整（缺少型号或版本），请重试 firmware");
}

static void show_firmware(Match& match) {
    require(match.brand == "HiPNUC", "firmware 目前支持超核 HiPNUC IMU");
    auto version = hipnuc_version(hipnuc_identity(match));
    if (version.size() == 3 &&
        std::all_of(version.begin(), version.end(), [](char c) { return c >= '0' && c <= '9'; })) {
        version.insert(2, ".");
        version.insert(1, ".");
    }
    std::cout << "当前固件版本: " << version << '\n';
}

static void update(const std::string& port, const Options& o,
                   const std::string& model = {}, int baudrate = 0) {
    const auto script = update_script();
    std::vector<std::string> arguments{
        "python3", "-B", script.string(), "--port", port,
        "--image", o.firmware_path.string()};
    if (!model.empty()) arguments.insert(arguments.end(), {"--model", model});
    if (baudrate) arguments.insert(arguments.end(), {"--baudrate", std::to_string(baudrate)});
    run_update_process(std::move(arguments));
}

static void act(Match& match, const Options& o) {
    require(bool(match.serial), "设备连接已失效，请重新 scan 并选择设备");
    std::cout << "[设备] " << match.brand << " " << match.model << " " << match.port << '\n';
    try {
        if (o.command == "firmware") { show_firmware(match); return; }
        if (o.command == "configure" || o.command == "setup") configure(match, o.dry);
        if (o.command == "zero" || o.command == "setup") calibrate(match, o);
        else if (o.command == "verify") verify(match, o);
        else if (o.command == "view") {
            std::cout << "       roll      pitch        yaw |         gx         gy         gz |         ax         ay         az |   temp\n"
                      << "              deg                |               deg/s              |               m/s²              |     °C\n";
            capture(match, o.duration, true);
        }
    } catch (const SerialDisconnected&) {
        match.serial.reset();
        throw;
    }
}
struct Session {
    std::vector<Match> devices;
    int selected = -1;
    std::string port;

    void list() const {
        if (devices.empty()) { std::cout << "尚未发现设备，请输入 scan。\n"; return; }
        std::cout << "已发现设备（* 为当前设备）：\n";
        for (size_t i = 0; i < devices.size(); ++i) {
            const auto& d = devices[i];
            std::cout << (int(i) == selected ? " * " : "   ") << i + 1 << ") " << cell(d.brand, 7)
                      << "  " << d.port << "  设备波特率=" << (d.device_baud ? std::to_string(d.device_baud) : "未知")
                      << "  " << d.model << (d.serial ? "" : "  [已断开，请重新 scan]") << '\n';
        }
        if (selected < 0) std::cout << "尚未选择设备，输入 select 编号。\n";
    }
    void choose(const std::string& value) {
        require(!value.empty() && value.size() <= 6 && value.find_first_not_of("0123456789") == std::string::npos,
                "请输入有效设备编号，原选择未变");
        auto number = std::stoul(value);
        require(number >= 1 && number <= devices.size(), "设备编号不存在，原选择未变");
        selected = int(number - 1); port = devices[selected].port;
        std::cout << "当前设备: " << number << ") " << devices[selected].brand << " " << port << '\n';
    }
    void discover(const std::string& explicit_port) {
        devices.clear(); selected = -1; port.clear();
        devices = scan(explicit_port);
        if (devices.size() == 1) { selected = 0; port = devices[0].port; }
        list();
    }
    void update_device(const Options& o) {
        std::string target = o.port.empty() ? port : o.port;
        if (target.empty()) {
            if (devices.empty()) discover("");
            if (selected < 0) {
                list();
                require(isatty(STDIN_FILENO), "请先 select 编号，或用 -p 指定恢复串口");
                std::cout << "选择设备编号（其它输入取消）: " << std::flush;
                std::string choice;
                std::getline(std::cin, choice);
                choose(choice);
            }
            target = devices[selected].port;
        }
        std::error_code target_error;
        const auto resolved_target = std::filesystem::canonical(target, target_error);
        auto same_port = [&](const Match& device) {
            if (device.port == target) return true;
            if (target_error) return false;
            std::error_code error;
            const auto resolved = std::filesystem::canonical(device.port, error);
            return !error && resolved == resolved_target;
        };
        const auto found = std::find_if(devices.begin(), devices.end(), same_port);
        const int index = found == devices.end() ? -1 : int(found - devices.begin());
        std::string model;
        int baudrate = 0;
        if (index >= 0) {
            require(found->brand == "HiPNUC", "固件升级目前只支持超核 HiPNUC");
            model = found->model;
            if (found->serial) baudrate = found->serial->baud;
        }
        // Release handles for both the device path and aliases before the SDK
        // opens the port, including a stale selection after an interrupted update.
        for (auto& device : devices) if (same_port(device)) device.serial.reset();
        port = target;
        selected = index;
        std::cout << "[升级串口] " << target << '\n';
        update(target, o, model, baudrate);
        if (interrupted) return;
        try {
            auto matches = scan(target);
            require(matches.front().brand == "HiPNUC", "重连后未识别到超核 IMU");
            if (index >= 0) devices[index] = std::move(matches.front());
            else {
                devices.push_back(std::move(matches.front()));
                selected = int(devices.size() - 1);
            }
        } catch (const std::exception& e) {
            std::cerr << "升级命令已结束，重连失败，请重新 scan: " << e.what() << '\n';
        }
    }
    void execute(const Options& o) {
        if (o.command == "help") { help(); return; }
        if (o.command == "scan") { discover(o.port); return; }
        if (o.command == "devices") { list(); return; }
        if (o.command == "update") { update_device(o); return; }
        std::string target = o.port.empty() ? port : o.port;
        if (!target.empty()) {
            auto found = std::find_if(devices.begin(), devices.end(), [&](const Match& d) { return d.port == target; });
            if (found == devices.end()) {
                auto matches = scan(target);
                devices.push_back(std::move(matches.front()));
                selected = int(devices.size() - 1);
            } else selected = int(found - devices.begin());
            port = target;
        } else if (devices.empty()) discover("");
        if (selected < 0 && o.dry && o.command == "configure") {
            for (auto& device : devices) act(device, o);
            return;
        }
        if (selected < 0) {
            list();
            require(isatty(STDIN_FILENO), "请先 select 编号，或用 -p 指定设备");
            std::cout << "选择设备编号（其它输入取消）: " << std::flush;
            std::string choice; std::getline(std::cin, choice); choose(choice);
        }
        act(devices[selected], o);
    }
};
static int run(const Options& o) {
    Session session;
    if (o.command == "devices") session.discover(o.port);
    else session.execute(o);
    return 0;
}

static std::vector<std::string> split(const std::string& line) {
    std::vector<std::string> words; std::string word; char quote = 0; bool escape = false, active = false;
    for (char c : line) {
        if (escape) { word += c; escape = false; active = true; }
        else if (c == '\\' && quote != '\'') { escape = true; active = true; }
        else if (quote) { if (c == quote) quote = 0; else word += c; }
        else if (c == '\'' || c == '"') { quote = c; active = true; }
        else if (c == ' ' || c == '\t') { if (active) { words.push_back(word); word.clear(); active = false; } }
        else { word += c; active = true; }
    }
    require(!quote && !escape, "引号或转义未结束"); if (active) words.push_back(word); return words;
}
class Terminal {
    termios2 saved{}; bool active = false;
public:
    Terminal() {
        if (!isatty(STDIN_FILENO) || ioctl(STDIN_FILENO, TCGETS2, &saved) != 0) return;
        auto raw = saved; raw.c_lflag &= ~(ICANON | ECHO); raw.c_cc[VMIN] = 1; raw.c_cc[VTIME] = 0;
        active = ioctl(STDIN_FILENO, TCSETS2, &raw) == 0;
    }
    ~Terminal() { if (active) ioctl(STDIN_FILENO, TCSETS2, &saved); }
    bool enabled() const { return active; }
};
static bool input_line(const std::string& prompt, std::string& line, const std::vector<std::string>& history) {
    std::cout << prompt << std::flush; Terminal terminal;
    if (!terminal.enabled()) return bool(std::getline(std::cin, line));
    size_t index = history.size(); std::string draft;
    auto redraw = [&] { std::cout << "\r\033[2K" << prompt << line << std::flush; };
    while (!interrupted) {
        pollfd p{STDIN_FILENO, POLLIN, 0}; if (poll(&p, 1, 50) <= 0) continue;
        char c; if (read(STDIN_FILENO, &c, 1) != 1) return false;
        if (c == '\n' || c == '\r') { std::cout << '\n'; return true; }
        if (c == 4 && line.empty()) { std::cout << '\n'; return false; }
        if (c == 127 || c == 8) {
            if (!line.empty()) { do { c = line.back(); line.pop_back(); } while (!line.empty() && (uint8_t(c) & 0xc0) == 0x80); redraw(); }
        } else if (c == 27) {
            char seq[2];
            for (int j = 0; j < 2; ++j) { p.revents = 0; if (poll(&p, 1, 30) <= 0 || read(STDIN_FILENO, seq + j, 1) != 1) { seq[0] = 0; break; } }
            if (seq[0] != '[') continue;
            if (seq[1] == 'A' && index > 0) { if (index == history.size()) draft = line; line = history[--index]; redraw(); }
            else if (seq[1] == 'B' && index < history.size()) { ++index; line = index == history.size() ? draft : history[index]; redraw(); }
        } else if (c == '\t') {
            size_t start = line.find_last_of(' '); start = start == std::string::npos ? 0 : start + 1;
            std::string prefix = line.substr(start);
            std::vector<std::string> choices;
            if (start == 0) choices = {"scan", "devices", "select", "configure", "setup", "zero", "view", "verify", "firmware", "update", "port", "help", "quit", "exit"};
            else if (line.substr(0, 5) == "port " || (start >= 3 && line.substr(start - 3, 3) == "-p ") || (start >= 7 && line.substr(start - 7, 7) == "--port ")) {
                choices = paths("/dev/ttyUSB*"); auto acm = paths("/dev/ttyACM*"); choices.insert(choices.end(), acm.begin(), acm.end()); choices.push_back("auto");
            } else if (line.rfind("update ", 0) != 0 && line.rfind("firmware ", 0) != 0) {
                choices = {"--dry-run", "--duration", "--mode", "--window", "--static-limit", "--no-save", "--yes", "--port"};
            }
            choices.erase(std::remove_if(choices.begin(), choices.end(), [&](const std::string& s) { return s.compare(0, prefix.size(), prefix) != 0; }), choices.end());
            if (choices.size() == 1) { line.replace(start, std::string::npos, choices[0] + " "); redraw(); }
            else if (!choices.empty()) { std::cout << '\n'; for (const auto& s : choices) std::cout << s << "  "; std::cout << '\n'; redraw(); }
        } else if (uint8_t(c) >= 32) { line += c; std::cout << c << std::flush; }
    }
    std::cout << '\n'; return true;
}
static int shell(Session& session) {
    std::cout << "IMU 控制终端 · 输入 scan 探测设备，devices 查看列表，select 编号选择，help 查看帮助。\n";
    std::vector<std::string> history; std::string line;
    while (true) {
        if (interrupted == SIGTERM) return 143;
        if (!line.empty()) std::cout << '\n';
        interrupted = 0; line.clear();
        std::string current = session.port;
        if (session.selected >= 0) current = std::to_string(session.selected + 1) + ":" + current;
        if (!input_line(current.empty() ? "imu> " : "imu[" + current + "]> ", line, history)) break;
        if (interrupted) continue;
        try {
            auto words = split(line); if (words.empty()) continue;
            history.push_back(line);
            if (words[0] == "quit" || words[0] == "exit") break;
            if (words[0] == "select") {
                require(words.size() <= 2, "用法: select [设备编号]");
                if (words.size() == 1) session.list();
                else session.choose(words[1]);
                continue;
            }
            if (words[0] == "port") {
                require(words.size() <= 2, "用法: port [路径|auto]");
                if (words.size() == 2) {
                    session.port = words[1] == "auto" ? "" : words[1]; session.selected = -1;
                    for (size_t i = 0; i < session.devices.size(); ++i)
                        if (session.devices[i].port == session.port) session.selected = int(i);
                }
                std::cout << (session.port.empty() ? "自动扫描/选择" : session.port) << '\n'; continue;
            }
            auto command = parse(words, "");
            require(!command.command.empty() && command.command != "shell", "请输入命令，help 查看帮助");
            session.execute(command);
        } catch (const std::exception& e) { std::cerr << (interrupted ? "操作已取消" : e.what()) << '\n'; }
    }
    return 0;
}
int main(int argc, char** argv) {
    struct sigaction action{}; action.sa_handler = on_signal; sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, nullptr); sigaction(SIGTERM, &action, nullptr);
    std::cout << std::unitbuf;
    try {
        auto o = parse(std::vector<std::string>(argv + 1, argv + argc), "");
        if (!o.command.empty() && o.command != "shell") return run(o);
        Session session; session.port = o.port;
        return shell(session);
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n'; return interrupted ? 128 + interrupted : 1;
    }
}
