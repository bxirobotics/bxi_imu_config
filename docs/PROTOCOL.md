# 协议与排错

## Yesense 姿态设零

当前 roll/pitch 设零、Flash 写入帧：

```text
59 53 05 32 00 11 04 00 00 00 00 4C 37
```

| 字段 | 含义 |
| --- | --- |
| `59 53` | 参数帧头 |
| `05` | 校准参数类 |
| `32 00` | 小端字段：数据长 6 字节、操作 2（Flash） |
| `11` | 姿态设置子类型 |
| `04` | 后续参数长度 4 字节 |
| `00 00 00 00` | 两项姿态参数为零 |
| `4C 37` | 两字节校验和 |

按协议构造的单字节结果应答如下，不能将它们当作某次真机抓包记录：

```text
# 成功，结果 00
59 53 05 0A 00 00 0F 32

# 失败，结果 FF
59 53 05 0A 00 FF 0E 31
```

工具匹配参数类与操作并验证校验和。`class=5` 是参数类别，不是设备错误码 5。仅在有效参数应答的数据段出现单字节 `FF` 时，才认定为设备拒绝；原始数据流中任意出现 `FF` 不代表失败。

这条指令与本地核对过的厂商配套 ROS v1.3 示例、YIS Manager 2.8.7 的姿态重置构造一致。配套通讯协议 v2.3 定义 `00` 成功、`FF` 失败，但没有公开列出姿态子类型 `11/12` 的细节或拒绝条件。因此，不能把旧软件使用该指令解释为所有型号、固件都支持。

已知现场 `YIS320T-AQMI / V01.02.05` 对上述 Flash 请求返回 `FF`，具体原因未确认。固件支持、参数格式、执行条件或持久化故障都需要进一步证据，不能仅凭 FF 下结论。建议用同一设备的官方 YIS Manager 对比姿态重置结果和发送序列；避免反复盲写 Flash。

工具中元生 mode 2 / 3 使用同一设备指令，区别是主机端水平检查；mode 2 不能强制设备接受命令。`--no-save` 改用 RAM 操作。航向分支沿用旧工具的 `0x12` 构造，当前没有该固件的真机成功验收。

## 混合数据流和波特率

Yesense 数据帧和参数帧共享 `59 53` 帧头，但长度字段布局不同。程序分别校验，保留跨读取的帧头片段，并跳过完整数据帧，避免错误长度堵住参数响应。

HiPNUC 同时输出二进制数据和 ASCII 命令应答，程序排除二进制包中的伪 ACK。身份查询前用换行结束探测遗留的半条 ASCII 输入。

USB CDC 的主机连接波特率不一定等于设备 UART 配置。以设备参数读回为准，读回失败显示未知。

## USB 重连与输入清理失败

USB 拔插或重新枚举后，原串口文件描述符失效，设备也可能从 `ttyUSB0` 变成 `ttyUSB1`；即使名称相同，也要重新连接。

工具在检测到断开或 EIO / ENODEV 等错误后释放旧连接，保留系统错误和 errno，并在列表标记已断开。恢复步骤：

```text
scan
devices
select 新编号
view
```

失败的写入不自动重试。更新二进制后须退出旧终端再启动。

## 姿态设零与陀螺零偏

姿态设零改变参考姿态，陀螺零偏校准修正静止角速度偏置，两者不能混用。当前 `zero` 只执行前者；不会为通过检查而自动更改安装方向、输出轴向或陀螺用户零偏。

本工具用角速度 RMS 与姿态变化共同判断静止。RMS 含均值，持续转动不能因正负抵消而通过；原始峰值保留显示。欧拉角逐帧跨界处理，但 pitch 接近 ±90° 时仍可能保守拒绝。

超核检查 `MAIN_STATUS` 的 ATT_CONV（bit7）和加速度 / 陀螺饱和（bit5/6）。WB_CONV（bit3）单独提示继续静置，不与姿态收敛混淆；不强制要求所有固件的 STATIC 位置位。mode 1 航向复位仅临时生效，重启失效；其它模式读回检查合格再保存。

## 厂商依据

以下官方资料于 2026-11-06 核对；各品牌的命令、预热时间、门限和保存规则不直接通用。

- [HiPNUC：坐标、安装与零点](https://download.hipnuc.com/products/imu/cum/orient.html)：RST 的前置条件、模式、水平限制及保存规则。
- [HiPNUC：数据字典与状态字](https://download.hipnuc.com/products/imu/cum/data.html)：HI91 单位和状态位定义。
- [Movella/Xsens：MTi 系列 AGV/AMR 应用说明](https://www.movella.com/hubfs/Automation%20and%20Mobility%20-%20Application%20Notes/Indoor%20Mobile%20Robots/Xsens%20MTi%20Series%20for%20AGV-AMR%20Applications.pdf)：§5.4 陀螺零偏估计、§5.6 姿态参考重置。
- [MicroStrain：Tare Orientation](https://lord-microstrain.github.io/mip_sdk_documentation/v3.0.0/group__filter__tare__orientation__c.html)：姿态有效、滤波器初始化等要求。
- [MicroStrain：Capture Gyro Bias](https://s3.amazonaws.com/files.microstrain.com/GV7_INS_Manual/Content/external_content/dcp/Commands/0x0c/data/0x39.htm)：静止低振动采样与单独保存。
- 元生厂商配套的《Yesense 通讯协议 v2.3》、ROS v1.3 示例和 YIS Manager 2.8.7。原资料不随仓库分发，可从 [元生官网](https://www.yesense.com/) 联系厂商获取。
