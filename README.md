# Rose ESP32 Platform

Rose 将 ESP32-C6 作为通用 GPIO、ADC、UART、BLE 与微秒级信号执行器，并通过局域网连接 Home Assistant。

## 组成

- `src/`、`include/`：ESP32 固件
- `platform/`：设备 TCP bridge 与通用 FastAPI
- `console/`：Platform 管理控制台
- `custom_components/rose/`：Rose Home Assistant 自定义集成的唯一源码和 HACS 标准目录
- `start-console.ps1`：构建 Console 并启动内置 Platform 后端

## Home Assistant 与 HACS

Rose 集成提供：

- UI 配置和设备管理，无需编辑 `configuration.yaml`
- TCL 红外空调 `climate`
- UART 灯 `light`
- 已知 BLE 设备动态 `device_tracker`
- 空调和灯的乐观状态恢复

### 通过 HACS 安装

1. HACS -> Integrations -> Custom repositories。
2. 仓库填写 `https://github.com/zxcvbnm3057/rose-esp32`。
3. 类型选择 `Integration`。
4. 安装 `Rose` 并重启 Home Assistant。
5. Settings -> Devices & services -> Add integration -> Rose。
6. 填写每台 ESP32 的主机名或 IPv4、TCP 端口（默认 `8080`）和刷写时设置的访问令牌。新条目直接连接 ESP32，不依赖 Platform。
7. 在对应 ESP32 条目下选择「添加 IO 设备」。IO 引导依次选择通讯协议、配置引脚、填写设备类型与参数。UART 端口、TX/RX 和串口参数在 IO 引导第二页配置，第三页填写开关指令（十六进制）。

Rose 最低要求 Home Assistant 2025.3。空调和 UART 灯使用 Config Subentry 原生管理，可在集成条目中分别添加、编辑和删除。

[在 HACS 中打开此仓库](https://my.home-assistant.io/redirect/hacs_repository/?owner=zxcvbnm3057&repository=rose-esp32&category=integration)

HACS 直接从仓库默认分支的 `custom_components/rose` 安装源码，不需要 GitHub Release、ZIP 安装包或 GitHub Actions。更新默认分支后，在 HACS 中重新下载 Rose 即可获取最新源码。

空调 Dashboard 可使用 Rose 自带的固定遥控器卡：[deploy/home-assistant/rose-climate-remote-card.yaml](deploy/home-assistant/rose-climate-remote-card.yaml)。卡片不依赖 Mushroom，只需配置主 `climate` 实体；使用步骤见 [deploy/README.md](deploy/README.md#空调遥控器卡)。

## 部署

在仓库根目录运行 `.\start-console.ps1`，输入设备地址和令牌，再打开 [Rose Console](http://127.0.0.1:8000/console/)。不需要 Docker 或单独启动 Vite；HA 的 Rose 直连条目也不依赖这个脚本。详见 [部署说明](deploy/README.md)。

## ESP32-C6 语音卫星

使用 HA 直连时，选择「添加 IO 设备」→「I²S」，分别为麦克风和扬声器分配 BCLK、WS 和数据引脚。在卫星设备页选择 **Device info → Open configuration URL**，进入语音调试页的「卫星操作」，即可开始语音对话、测试麦克风或播放扬声器测试音。麦克风测试会更新 10 秒的音量和唤醒词检测状态，两项状态同时显示在调试页和原有 HA 传感器中。首选 Assist 管线未显式指定引擎时，Rose 使用 HA 的默认唤醒引擎。

管理员可以在卫星设备页的 **Device info → Open configuration URL** 打开语音调试页，查看最近的唤醒词检测和复核结果、模型转写与实时 PCM 码率，并播放或下载麦克风测试、模型输入和模型输出的 WAV。码率显示最近一秒通过 Rose 和 Rose Assistant 接口的 PCM 数据量。每台卫星在 HA 内存中保留最近一次麦克风录音和通话抓包，通话每条音轨保留前 120 秒。「清理所有抓包」会清除所有卫星的录音和诊断记录，且当前通话继续进行。也可上传最长 20 秒的 16 位单声道或立体声 PCM WAV（8–96 kHz），直接通过空闲卫星的扬声器播放。

通过 HTTPS 或 localhost 打开 HA 后，可在「浏览器测试与播放」点击「用浏览器麦克风测试 Hey Jarvis」。授权后录制约 5 秒，独立的「唤醒词测试」区会显示检测和 Voice Support 复核结果。测试音频仅用于本次检测，不保存录音或启动通话。

音频开关同时控制麦克风和扬声器，关闭状态会在重启后保留。配齐麦克风和扬声器并开启音频后，HA 唤醒引擎可用时，卫星经控制端口 + 1 的未加密 TCP 连接持续传输待机音频。点击「开始语音对话」会直接接入此卫星所选的 Rose Assistant 模型，已有的待机音频连接会用于对话。唤醒引擎不可用时，卫星在点击按钮后才建立对话的音频连接，在对话结束后关闭连接。HA 建立和关闭音频连接时会向板端发送相应的启动和停止指令。需要支持 Rose 双工音频接口的固件。

1. 在 HA 添加并启用 Wyoming openWakeWord。Rose 固定请求 **Hey Jarvis**（模型 ID 为 `hey_jarvis`），无需在 HA 界面选词。使用多个唤醒引擎时，可在首选 Assist 管线中指定 openWakeWord。要启用自动唤醒，请在 HA 2026.12 或更新版本的 Labs 中开启 Next-generation voice，并连接支持 Hey Jarvis 的 Voice Support。Voice Support 确认后才会启动对话。若未开聊，「语音会话」会区分复核拒绝、超时和服务不可用等状态。每台卫星使用独立的 VAD 和检测流。也可点击「开始语音对话」直接进入所选模型。
2. 在同一个 HA 实例启用 [Rose Assistant](https://github.com/zxcvbnm3057/ha-realtime-audio) 0.2.0 或更新版本，并启用至少一个允许语音对话的模型。Rose 用 HA 的内部 URL 访问该集成。
3. 打开「设置 → 设备与服务 → Rose → 此 ESP32 的配置」，为卫星选择 Rose Assistant 模型，并按需开启 HA 降噪。Rose 从复核返回的边界开始发送指令音频。自动轮次模式、开场问候和播放后空闲断开时间均由 Rose Assistant 的模型配置决定。请同步更新两个集成以使用自动轮次和播放完成回执。模型 WebSocket 断开即结束通话，卫星按唤醒引擎状态恢复待机。Rose Assistant 每个 HA 实例只接受一条活动会话。

从旧版 Realtime Voice 升级时，删除旧集成条目，在 Rose Assistant 中重新添加模型，再回到 Rose 卫星配置重新选择模型。

语音卫星使用 16 kHz、有符号 16 位、单声道 PCM。

上传的 WAV 由 HA 转换成上述 PCM 格式，再按 10 ms 一帧发送到 ESP32。若串口报告 `Audio capture buffer full`，表示麦克风上行 TCP 已积压并导致双工连接关闭。排查时可对照同一时刻 HA 的 Rose 音频日志。

在控制台的 I²S 音频面板设置麦克风引脚和声道，再更新绑定。麦克风默认读左声道、32 位 I²S 时隙，转换为 16 位 PCM 输出，无板端降噪。GPIO 不能与已有 UART、GPIO、ADC 或红外配置共用。

板载回声消除的编译开关为 `ROSE_LIVE_AEC`，默认值为 `0`。在本地 `include/config.h` 设为 `1` 后重新编译并刷写即可开启。参见 [配置模板](include/config.TEMPLATE.h)。

语音调试页的「卫星操作」可停止通话，也可保存 HA 回声消除和降噪设置。保存后卫星会重载。上传 WAV 播放时，HA 会同时录下板端上传的音频和经过 HA 处理后的音频，两份录音均可在「录音」区播放或下载。板载 AEC 状态由固件编译配置决定。卫星和浏览器的唤醒提示均在一秒后复位，并保留最近一次检测时间。「语音会话」也会显示模型输入开始时间和对话转写时间。

每个卫星可以在 Rose 条目配置中独立开启 Home Assistant 回声消除，默认关闭。HA 以发给 ESP32 的播放 PCM 作为参考，在降噪前估计并扣除麦克风回声。即使固件启用了 `ROSE_LIVE_AEC=1`，HA 也会继续处理上行音频。滤波器覆盖约 300 毫秒的总延迟和回声路径，实际效果受网络抖动和扬声器缓冲影响。

## 开发验证

```powershell
conda activate homeassistant
python -m json.tool hacs.json
python -m json.tool custom_components\rose\manifest.json
python -m compileall -q custom_components\rose
python -m pytest tests\test_ha_tcl_protocol.py platform\tests\test_ble.py platform\tests\test_security.py -q
npm --prefix console run build
```
