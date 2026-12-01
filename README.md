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
7. 在对应 ESP32 条目下选择「添加 BLE 设备」或「添加 IO 设备」。IO 引导依次选择通讯协议、配置引脚、填写设备类型与参数。添加 UART 灯时选择条目中已绑定的 UART 端口，再填写开关指令（十六进制）。

Rose 最低要求 Home Assistant 2025.3。空调和 UART 灯使用 Config Subentry 原生管理，可在集成条目中分别添加、编辑和删除。

[在 HACS 中打开此仓库](https://my.home-assistant.io/redirect/hacs_repository/?owner=zxcvbnm3057&repository=rose-esp32&category=integration)

HACS 直接从仓库默认分支的 `custom_components/rose` 安装源码，不需要 GitHub Release、ZIP 安装包或 GitHub Actions。更新默认分支后，在 HACS 中重新下载 Rose 即可获取最新源码。

空调 Dashboard 可使用 Rose 自带的固定遥控器卡：[deploy/home-assistant/rose-climate-remote-card.yaml](deploy/home-assistant/rose-climate-remote-card.yaml)。卡片不依赖 Mushroom，只需配置主 `climate` 实体；使用步骤见 [deploy/README.md](deploy/README.md#空调遥控器卡)。

## 部署

在仓库根目录运行 `.\start-console.ps1`，输入设备地址和令牌，再打开 [Rose Console](http://127.0.0.1:8000/console/)。不需要 Docker 或单独启动 Vite；HA 的 Rose 直连条目也不依赖这个脚本。详见 [部署说明](deploy/README.md)。

## ESP32-C6 板端唤醒

使用 HA 直连时，在对应 Rose ESP32 条目下选择「添加 IO 设备」→「I²S」，为每项分配三个独立 GPIO（BCLK、WS 和数据），再选择麦克风或扬声器。HA 会排除已配置的 UART、红外、传感器和另一组音频引脚；固件也会拒绝已绑定的引脚。添加任一音频硬件后，该板只出现一个 **音频**开关，默认关闭；关闭会停止板上的音频输入和输出，不释放引脚。删除最后一项后开关移除。开启音频后可用 **测试扬声器**按钮验证 TX。

同一条目配齐麦克风和扬声器后，HA 会创建一个 Assist 卫星。开启音频并配置 HA 首选 Assist 管线（含 STT 和 TTS）后，说出板端唤醒词，再说指令。麦克风音频只在唤醒后上传，HA 的回复只回到发起会话的同一台板。断线或关闭音频时会话取消；重连后需重新开启音频。语音使用 Rose 的局域网 TCP 连接，连接未加密，请勿直接暴露到不可信网络。

固件使用 ESP-SR 2.6.0，PlatformIO 默认打包 `wn9_jarvis_tts`，唤醒词为「Jarvis」。接入 3.3 V 标准 Philips I²S 数字麦克风，在本地 `include/config.h` 中设置 `ROSE_MIC_BCLK_GPIO`、`ROSE_MIC_WS_GPIO` 和 `ROSE_MIC_DATA_GPIO`，然后使用 PlatformIO 的常规 Upload 烧写。Upload 会一并写入模型和分区表。未设置麦克风引脚时不启动唤醒任务。

麦克风默认读左声道、32-bit I²S 时隙，转换为 16 kHz、16-bit 单声道供模型推理。若麦克风的 L/R 选择脚接为右声道，设置 `ROSE_MIC_RIGHT_SLOT 1`。GPIO 不能与已有 UART、GPIO、ADC 或红外配置共用。接线示例见 [配置模板](include/config.TEMPLATE.h)。

首次验证时从 UART0 串口日志（当前 `COM4`，115200）查看 `Listening with wn9_jarvis_tts`，说出「Jarvis」后查看 `Wake word detected`。要回退到 WakeNet10s，把 `platformio.ini` 中的 `custom_wake_model` 改为 `wn10s_hilexin` 后完整 Upload。

启用麦克风后，默认在唤醒模型前使用 ESP-SR 的轻量单麦降噪。设置 `ROSE_MIC_NOISE_SUPPRESSION 0` 可用原始音频对比误唤醒和漏唤醒情况。ESP-SR 2.6.0 的 NSNet2/3 配置不支持 C6；扬声器回声消除（AEC）需要与麦克风同步的回放参考信号，留到播放链路接入时处理。

## 开发验证

```powershell
conda activate homeassistant
python -m json.tool hacs.json
python -m json.tool custom_components\rose\manifest.json
python -m compileall -q custom_components\rose
python -m pytest tests\test_ha_tcl_protocol.py platform\tests\test_ble.py platform\tests\test_security.py -q
npm --prefix console run build
```
