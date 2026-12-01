# Rose Console 与 Home Assistant 部署

## 网络边界

HA 的 Rose 直连条目不依赖 Console。独立 Console 则由内置 Platform 后端连接 ESP32，浏览器与后端使用同一个本机地址。同一台 ESP32 同时只允许一个控制端；切换前先停用原控制端，避免自动重连争用。只允许可信局域网访问设备端口，不要转发到公网：直连令牌和协议没有传输加密。

复制 `include/config.TEMPLATE.h` 为 `include/config.h`，保留你的 Wi-Fi 配置，并为每台板设置不同的名字和令牌：

```c
#define DEVICE_HOSTNAME "rose-livingroom"
#define ROSE_LISTEN_PORT 8080
#define ROSE_ACCESS_TOKEN "<为本设备生成的随机令牌>"
```

令牌必须是 1–64 个不含空格的可打印 ASCII 字符，请替换整个占位符。重新构建并烧录后，ESP32 通过 mDNS 发布 `rose-livingroom.local`，不发布 `_rose._tcp.local.` 服务。它也会向 DHCP 服务器申报 `rose-livingroom`；要使用 `rose-livingroom.lan`，路由器需启用 DHCP 租约到本地 DNS 的注册，或添加 DHCP 保留和本地 DNS 记录。拿不到这两种名字时直接填 IPv4。不要提交 `include/config.h`。

## 启动独立 Console（Windows）

需要 Node.js/npm 和安装了后端依赖的 Python。脚本优先使用仓库内的 `.conda`，否则使用 Conda 的 `homeassistant` 环境；未安装 Conda 时使用 PATH 上的 Python。首次安装依赖时，在对应 Python 环境运行 `python -m pip install -r requirements.txt`。

在仓库根目录执行：

```powershell
.\start-console.ps1 -DeviceHost esp32-livingroom.local
```

脚本会在缺少前端依赖时安装依赖、构建页面，再启动本地后端。令牌未通过 `ROSE_DEVICE_TOKEN` 提供时会提示掩码输入。设备端口默认 `8080`，可用 `-DevicePort` 修改；只看页面可加 `-Offline`。浏览器打开 [Rose Console](http://127.0.0.1:8000/console/)，按 Ctrl+C 停止服务。不需要 Docker 或另开 Vite。

SQLite 默认固定使用 `platform/rose_iot.db`，不随启动目录变化，数据库不纳入 Git。如需使用原部署数据库，先备份并将其复制到本机，再通过 `ROSE_DATABASE_URL` 指向副本。

## 安装 Home Assistant 集成

### HACS 自定义仓库

1. 将源码推送到公开仓库 `https://github.com/zxcvbnm3057/rose-esp32` 的默认分支。
2. HACS -> Integrations -> Custom repositories。
3. 添加仓库 URL，类型选择 `Integration`。
4. 安装 `Rose` 并重启 Home Assistant。

HACS 会直接安装默认分支中 `custom_components/rose` 的源码，不需要 tag、GitHub Release、ZIP 安装包或 GitHub Actions。

### 手动安装

集成的唯一源码位于仓库的 `custom_components/rose`。手动安装时，将该目录放到 HA 的以下位置：

```text
/config/custom_components/rose
```

HA OS 可通过 Samba share、Studio Code Server 或 SSH add-on 写入 `/config`。然后重启 HA。

## 配置 Home Assistant

无需编辑 `configuration.yaml`：

1. Settings -> Devices & services -> Add integration。
2. 搜索 `Rose`。
3. 填写 ESP32 的 `.local`、`.lan` 或 IPv4、端口和访问令牌。
4. 打开对应 Rose ESP32 条目，选择「添加 IO 设备」，或使用 BLE 配对开关接入蓝牙设备。
5. IO 引导先单选通讯协议，再配置引脚，最后选择设备类型并填写参数。UART 端口、TX/RX 和串口参数均在第二页配置。
6. 每个空调和 UART 灯都是独立 Config Subentry，可在 Rose 集成条目中直接编辑或删除。

ESP32-C6 固件日志走 UART0（115200、8N1）。PlatformIO 的刷写和监视端口设为 `COM4`，应连接板上的 USB-to-UART 接口；如果 Windows 分配了其他端口，请先核对设备管理器。UART0 保留给调试，外设使用 UART1；不要复用 UART0 的 GPIO16/GPIO17。

Rose 最低要求 Home Assistant 2025.3。设备配置已从旧 `entry.options` 模型直接切换为 Config Subentry，不迁移旧数据；升级后旧版中添加的空调和 UART 灯不会继续加载，需要在 Rose 集成条目中重新添加。

新增 IO 设备时自动生成稳定标识。升级现有子条目时保留原有标识和设备归属。名称、厂商协议、GPIO、首次使用默认温度、重复参数和 UART 指令可通过对应子条目的编辑入口修改。

直连不会转换旧 Platform URL 条目。已有的 URL 条目仍可使用原 REST/WS，但不要让 Platform 与 HA 直连条目争用同一台板。

主要实体：

- `binary_sensor.rose_platform_esp32_connection`
- `climate.bedroom_ac`（实体 ID 由 HA 名称规则生成）
- 客厅灯与卧室灯 `light` 实体
- 直连 ESP32 自动创建主板子条目，其中只显示主板及其连接状态。BLE 子条目即使没有配对设备也会保留，其中的 BLE Controller 提供配对开关和只读 PIN；已配对设备继续单独显示在同一子条目下。

配对 PIN 会作为 HA 实体状态公开给有权查看实体的用户。若使用 Recorder，在 `recorder.exclude.entities` 中加入各板的 PIN 传感器实际实体 ID，避免保存历史；关闭配对、到期或断线会清空当前 PIN。

空调和 UART 灯都是单向控制，HA 显示的是最后一次成功发送的乐观状态。

## 空调遥控器卡

Rose 自带专用 Lovelace 空调遥控器卡，按实体遥控器样式固定展示温度显示区、运行状态、模式、风速、扫风和扩展功能按键，不依赖 Mushroom：

- [rose-climate-remote-card.yaml](home-assistant/rose-climate-remote-card.yaml)

集成会自动加载 `custom:rose-climate-remote-card`，无需手动添加 Dashboard Resource。重启 Home Assistant 后：

1. 打开目标 Dashboard，进入编辑模式。
2. 添加“手动”卡片。
3. 将示例 YAML 粘贴到卡片编辑器中。
4. 只需把 `climate.living_room_ac` 替换为设备页显示的实际主空调实体 ID。

卡片会根据主实体的 Rose unique ID 自动查找同一设备下的扩展开关和定时器，不再需要手工填写 `switch.*` 或 `number.*` 实体 ID。

组合卡会尽量完整展示以下控制：

- 开关、自动、制冷、制热、除湿、送风模式
- 目标温度加减
- 自动、静音、低、中、高风速
- 关闭、上下、左右、全向扫风
- 省电、健康、强力、灯光、辅热、睡眠
- 定时关闭

协议不支持或实体未启用的按键会固定保留并显示为禁用，遥控器布局不会因品牌能力不同而改变。模式、风速和扫风按键会在每次点击时循环到下一档；点击定时按钮会打开对应定时器详情。

## 持久化与备份边界

Home Assistant 自身保存并随 HA 备份的内容：

- ESP32 连接设置、UART 配置和 BLE 跟踪名单（旧条目仍保存 Platform URL）
- UI 中添加的空调和 UART 灯配置
- HA 设备/实体注册表
- 空调完整乐观状态：开关、最后模式、目标温度、风速、扫风、省电、健康、强力、面板灯、定时和辅热
- UART 灯最后一次成功发送的开关状态

不进入 Home Assistant 备份的内容：

- 独立 Console 的 SQLite 数据（BLE 显示名称、Pin/UART 配置等）
- ESP32 NVS 中的 BLE bond、芯片配置和固件配置

这些数据由 PVE/NFS 与 ESP32 自己管理；Rose HA 集成不会复制或备份它们。

## BLE 在场与用户绑定

BLE 配对由 ESP32 负责。直连时开启板上的配对开关并读取 PIN；收到配对模式关闭事件后，HA 会用 `0x56` 读取板上的配对记录。离开范围只改变在场状态。在 HA 删除一个 BLE 设备会要求 ESP32 解除这条配对；板端确认后才移除。直连自动同步需要支持读取配对记录的固件；旧 URL 条目的手动同步只维护 HA 跟踪列表，不修改 ESP32 的配对记录。

每个设备在 HA 中表现为 `device_tracker`：

- 进入范围：`home`
- 离开范围：`not_home`
- Rose platform 或 ESP32 断线：实体变为 unavailable，不误判为离家
- RSSI：保存在实体属性 `rssi`

在 HA 的 Settings -> People 中，把属于家庭用户的 tracker 绑定到对应 `person`。未绑定到 `person` 的 tracker 只是“未绑定用户设备”；业务上可以把它归类为客人或陌生用户，但 Rose 集成本身不会推断设备持有者身份。

进入和离开还会触发 `rose_ble_presence` 事件，字段包括 `name`、`mac`、`home` 和 `rssi`。例如监听所有已知设备进入范围：

```yaml
trigger:
  - platform: event
    event_type: rose_ble_presence
    event_data:
      home: true
action:
  - action: notify.notify
    data:
      message: "检测到已知 BLE 设备进入范围：{{ trigger.event.data.name }}"
```

如果只希望处理客人/陌生用户，请在 HA 中维护相应 tracker 实体列表或 Group，并在自动化条件中排除已绑定家庭用户的 tracker。

扩展 TCL 功能通过服务调用：

```yaml
action: rose.send_tcl
data:
  climate: bedroom
  turbo: true
  light: false
  timer_minutes: 30
  aux_heat: false
```
