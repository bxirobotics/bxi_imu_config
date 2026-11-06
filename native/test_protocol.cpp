#define IMU_TOOL_TEST
#include "imu_tool.cpp"
#include <cassert>

static Bytes output(uint16_t tid, const Bytes& payload) {
    Bytes b{0x59, 0x53, uint8_t(tid), uint8_t(tid >> 8), uint8_t(payload.size())};
    append(b, payload); auto ck = checksum(b.data() + 2, b.size() - 2);
    b.insert(b.end(), ck.begin(), ck.end()); return b;
}
int main(int argc, char** argv) {
    if (argc == 3 && std::string(argv[1]) == "--replay") {
        std::ifstream input(argv[2], std::ios::binary); assert(input.good());
        Bytes data((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
        Stats stats; Sample sample;
        while (take_hip(data, sample)) stats.add(sample);
        report("HI91 离线回放", stats);
        Options options; options.mode = 2; check_static(stats, options);
        std::cout << "静止检查通过；未连接设备或写入零点\n";
        return 0;
    }
    if (argc > 1) {
        std::cout << std::unitbuf;
        bool console = std::string(argv[1]) == "--shell";
        auto matches = scan(std::vector<std::string>(argv + (console ? 2 : 1), argv + argc));
        if (console) {
            Session session; session.devices = std::move(matches); session.list();
            return shell(session);
        }
        return matches.size() == size_t(argc - 1) ? 0 : 1;
    }
    assert(yes_command(0, 0, {2}) == (Bytes{0x59, 0x53, 0, 8, 0, 2, 10, 26}));
    Bytes telemetry = output(0x1234, {0x10, 0x0c, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0});
    Bytes reply = yes_command(0, 0, {2, 3, 'Y', 'I', 'S'}), frame;
    Bytes b = telemetry; b.push_back(0x59);
    assert(!take_yes(b, frame, true, 0, 0)); assert(b == Bytes{0x59});
    b.insert(b.end(), reply.begin() + 1, reply.end());
    assert(take_yes(b, frame, true, 0, 0) && frame == reply && b.empty());
    b = {0x59, 0x53, 8, 0xf8, 0xff, 'x'}; append(b, reply);
    assert(take_yes(b, frame, true, 0, 0) && frame == reply);
    b = reply; b.back() ^= 1;
    assert(!take_yes(b, frame, true, 0, 0));
    b = yes_command(3, 2, {0}); append(b, yes_command(3, 0, {9}));
    assert(take_yes(b, frame, true, 3, 0) && frame[5] == 9);
    assert(product({2, 5, 'Y'}, 2).empty());
    auto s = yes_sample(output(1, {0x40, 12, 0x80, 0x84, 0x1e, 0, 0xc0, 0xbd, 0xf0, 0xff, 0x80, 0xc3, 0xc9, 1}));
    assert(std::abs(s.euler[0] + 1) < 1e-9 && std::abs(s.euler[1] - 2) < 1e-9 && std::abs(s.euler[2] - 30) < 1e-9);
    Bytes hip(82); hip[0] = 0x5a; hip[1] = 0xa5; hip[2] = 76; hip[6] = 0x91;
    float one = 1; std::memcpy(hip.data() + 54, &one, 4);
    auto crc = crc16(hip.data() + 6, 76, crc16(hip.data(), 4)); hip[4] = uint8_t(crc); hip[5] = uint8_t(crc >> 8);
    b.assign(hip.begin(), hip.begin() + 1); Sample decoded;
    assert(!take_hip(b, decoded)); b.insert(b.end(), hip.begin() + 1, hip.end());
    assert(take_hip(b, decoded) && decoded.euler[0] == 1);
    assert(decoded.hip_status == 0);
    Stats stats; Options options;
    bool refused = false; try { check_static(stats, options); } catch (...) { refused = true; }
    assert(refused);
    Sample sample; sample.euler = {1, 2, 179.9}; sample.gyro = {0, 0, 0};
    for (int i = 0; i < 20; ++i) {
        sample.gyro[1] = i == 0 ? 1.71 : i % 2 ? .5 : -.5;
        sample.euler[2] = i % 2 ? -179.9 : 179.9;
        stats.add(sample);
    }
    assert(stats.gyro_max == 1.71 && stats.gyro_rms() < 1 && stats.angle_span() < .21);
    assert(std::abs(std::abs(stats.euler[2]) - 180) < .001);
    stats.hip_status = 0x1808; check_static(stats, options); // WB_CONV is not ATT_CONV.
    for (unsigned status : {0x80, 0x20, 0x40}) {
        stats.hip_status = status; refused = false;
        try { check_static(stats, options); } catch (...) { refused = true; } assert(refused);
    }
    stats.hip_status = 0;
    stats.gyro_square[1] = 1.71 * 1.71 * stats.gyro_count; options.mode = 2;
    refused = false;
    try { check_static(stats, options); }
    catch (const std::exception& e) { refused = std::string(e.what()).find("1.71 deg/s 超过阈值 1.00") != std::string::npos; }
    assert(refused);
    stats.gyro_square[1] = .25 * stats.gyro_count; stats.euler = {-111.17, -24.10, 0}; options.mode = 3;
    refused = false;
    try { check_static(stats, options); }
    catch (const std::exception& e) { refused = std::string(e.what()).find("roll=-111.17 pitch=-24.10") != std::string::npos; }
    assert(refused);
    options.mode = 2; check_static(stats, options);
    for (bool burst : {false, true}) {
        Stats moving;
        for (int i = 0; i < 101; ++i) {
            sample.euler = {0, 0, burst ? (i == 50 ? 3.0 : 0.0) : i * .02};
            sample.gyro = {0, 0, .5}; moving.add(sample);
        }
        refused = false;
        try { check_static(moving, options); }
        catch (const std::exception& e) { refused = std::string(e.what()).find("窗口内姿态变化") != std::string::npos; }
        assert(refused);
    }
    refused = false; try { parse({"setup", "--dry-run"}, ""); } catch (...) { refused = true; } assert(refused);
    assert(split("view -p '/dev/pts/1'") == (std::vector<std::string>{"view", "-p", "/dev/pts/1"}));
    auto grid = table({"/dev/test"}, std::vector<Grid>(1));
    std::istringstream rows(grid); std::string line; std::getline(rows, line);
    size_t width = 0;
    while (std::getline(rows, line)) { if (!width) width = display_width(line); assert(width == display_width(line)); }
    std::cout << "协议、分片、损坏帧、静止保护和表格检查通过\n";
}
