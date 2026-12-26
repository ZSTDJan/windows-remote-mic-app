# 无线麦 macOS 版（RemoteMic for macOS）

把 [ZSTDJan/windows-remote-mic-app](https://github.com/ZSTDJan/windows-remote-mic-app) 的「蓝牙语音遥控器 → 电脑」能力搬到 **macOS（Mac mini Apple Silicon）**：

- 遥控器按键 → Mac 上的键盘/媒体键/鼠标/打开 App/运行脚本
- 遥控器语音键 **按住说话** → 解码 ATVV 语音流 → 写进虚拟声卡 **BlackHole 2ch**，任何 App 把麦克风选成 BlackHole 就能收语音
- 可选：录音落盘 WAV → 本地 whisper 转文字 → 自动“打字”到当前焦点输入框

本目录是 macOS 版的独立源码工程，位于仓库 `apps/macos/`；Windows 版见 [`apps/windows/rc003`](../windows/rc003)。

上游是 Windows 专用的（WinRT/UI Automation/VB-CABLE/Frida），这里没有逐行移植，而是按同样的设备协议重写了 macOS 原生实现，协议参数（ATVV UUID、命令码、ADPCM 解码、手势时值、RC003/Chromecast 报告布局）与上游保持一致。

**默认适配谷歌 Chromecast Remote 遥控器**（Google TV / Chromecast with Google TV 附带的蓝牙语音遥控器），开箱即用；也保留了小米蓝牙语音遥控器 2 Pro（RC003）的支持，改配置里的 `device` 即可。

> 运行 `bash scripts/build_app.sh` 会生成 `dist/RemoteMic.app`，之后 `open dist/RemoteMic.app` 或双击即可；仓库不提交构建产物。

```
apps/macos/
├── remotemic_mac/
│   ├── atvv.py            ATVV 常量 / 能力协商 / IMA-ADPCM / 后处理
│   ├── atvv_session.py    控制事件解析、PCM 统计
│   ├── devices.py         遥控器档案与 HID 报告解码（RC003 / Chromecast）
│   ├── events.py          边沿检测、单击/双击/长按/连发状态机
│   ├── mapping.py         配置模型、默认映射、加载/保存
│   ├── actions.py         CGEvent 键盘/文本/媒体键/鼠标/open/shell 执行器
│   ├── hid.py             hidapi 读取遥控器原始报告
│   ├── ble.py             bleak 扫描/匹配
│   ├── atvv_client.py     GATT 连接、能力协商；小米=主机开麦，Chromecast=遥控器发起推流
│   ├── audio.py           BlackHole 输出 / WAV / 空输出，设备发现
│   ├── transcribe.py      本地 whisper 转写
│   ├── daemon.py          worker + HID + BLE 线程编排
│   ├── menubar.py         原生 NSStatusItem 菜单栏（PyObjC，不依赖 rumps）
│   ├── doctor.py          一键体检
│   └── __main__.py        CLI
├── tests/                 纯逻辑测试（无需硬件；含 Chromecast 假 BLE 传输测试）
└── scripts/
    ├── build_app.sh       打成 dist/RemoteMic.app（Swift 启动器 + 运行期副本，独立 TCC 身份）
    └── launcher.swift     原生启动器源码
```

## 1. 安装

要求：macOS 14+（这里在 macOS 27.2.1 / arm64 上验证），Python ≥ 3.10，已安装 [Homebrew](https://brew.sh)。

```bash
cd apps/macos
python3.12 -m venv .venv          # 或任意 3.10+ 的 python
source .venv/bin/activate
pip install -e .

# 虚拟麦克风：没有它，“按住说话”的声音送不进其它 App；安装时需要输入 Mac 开机密码
brew install --cask blackhole-2ch
# 装完 BlackHole 后如果「系统设置 → 声音」里还没出现，执行：
sudo killall coreaudiod
```

> 还没装 BlackHole 也不会静默丢语音：录音会自动退化为 WAV 落盘到 `~/Library/Logs/remotemic-mac/voice/`，日志会提示缺少虚拟声卡；装好 BlackHole、执行 `sudo killall coreaudiod` 后重启 App 即恢复“虚拟麦克风”输出。（想让无 BlackHole 时也能自动转文字上屏，可在配置里把 `voice.transcribe` 设为 `true` 并安装 whisper-cpp。）

可选：本地语音转文字（说话直接上屏）

```bash
brew install whisper-cpp
mkdir -p ~/models
curl -L -o ~/models/ggml-base.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin
```

## 2. 配对遥控器

支持（与上游同一份档案）：

| 设备 | 蓝牙名 | HID VID/PID | 语音 |
|---|---|---|---|
| Chromecast Remote（默认） | `Chromecast Remote` / `Gigaset G-tag` / `Chromecast Voice Remote` | `0x18D1 / 0x9450` | ATVV BLE 上行语音（设备发起） |
| 小米蓝牙语音遥控器 2 Pro（RC003） | `MI RC` / `Xiaomi Bluetooth Remote 2 Pro` / `小米蓝牙语音遥控器` | `0x2717 / 0x32B8` | ATVV BLE 上行语音（主机开麦） |

两款遥控器的按键都作为 BLE HID 键盘上报，语音则走同一个 ATVV 服务（`AB5E0001-…`），但“谁先开口”不同：

- **Chromecast**：按住语音键时，遥控器自己向主机的 CONTROL 特征（`AB5E0004`）发 `AUDIO_START (04 03 02 <stream>)`，随后在 AUDIO 特征（`AB5E0003`）推 ADPCM 音频；松开时发 `AUDIO_STOP (00 02)`。主机只负责收流、解码，并回一帧 `MIC_CLOSE (0D <stream>)` 确认收尾，**不会也不能**主动发 `MIC_OPEN`。长时间按住且一直有声音时主机每 20 秒发 `0E <stream>` 保活；部分批次约 15 秒后由遥控器自动结束（以设备实际 `AUDIO_STOP` 为准）。语音键不产生 HID 报告，默认映射里没有 `mic` 按键项。
- **小米 RC003**：主机写 `MIC_OPEN` / `MIC_CLOSE` 到 TX 特征（`AB5E0002`），设备在 CONTROL/AUDIO 上推送状态与音频。默认映射里 `mic` → `voice_hold`。

协议方向对两款一致：**主机只写 `AB5E0002` TX；订阅 `AB5E0003` AUDIO 与 `AB5E0004` CONTROL 两条通知。**

1. 按遥控器组合键进入配对（Chromecast：同时按住 主页 + 返回 约 3 秒直到指示灯闪烁；RC003：同时按住 主页 + 菜单）。
2. 系统设置 → 蓝牙 → 连接遥控器。
3. 连接后跑一次体检确认（在 `apps/macos` 目录、激活 venv 后执行）：

```bash
remotemic doctor
```

看到 `✓ 遥控器(HID)` 和 `✓ 蓝牙(BLE)` 即硬件链路就绪。如果 HID 有、BLE 没有，按键仍可用，只是语音不可用（先按一下遥控器按键唤醒它再试）。

## 3. 权限（一次性）

macOS 对后台输入/蓝牙/录音有 TCC 授权，逐个在 **系统设置 → 隐私与安全性** 里打开：

- **蓝牙**：给运行 `remotemic` 的 App（推荐下面的 `RemoteMic.app`，或终端/iTerm）
- **辅助功能**：同上，否则注入的按键会被系统静默丢弃
- **麦克风**：给目标应用（不是给 remotemic；remotemic 只写不录），以便它从 BlackHole 取音

如果重启后权限丢失或想有独立身份，打包成 App：

```bash
bash scripts/build_app.sh          # 生成 dist/RemoteMic.app
open dist/RemoteMic.app
```

首次运行 App 时系统会弹出蓝牙/辅助功能授权，按提示允许即可。如果没看到弹窗：打开 系统设置 → 隐私与安全性 → 蓝牙 / 辅助功能，手动把 `RemoteMic` 打开，然后退出并重新打开 App。

> `scripts/build_app.sh` 会把 Python 虚拟环境和源码克隆到 `~/Library/Application Support/RemoteMic/runtime` 再启动（macOS 会拦截 LaunchServices 启动的 ad-hoc 应用读取 `~/Desktop` 下的文件，导致进程卡死），所以 App 不依赖桌面上的源码目录也能运行。

## 4. 运行

```bash
remotemic run                      # 菜单栏 App（🎤 图标，点开看状态/重连/改配置/看日志）
remotemic run --headless           # 纯后台（适合 launchd）
remotemic run --headless --dry-run # 只打日志不真的按键（第一次调映射时用）
```

菜单栏图标含义：🎤 就绪；🔴 正在录音；🎤? 语音链路未连接；🎤̶ 遥控器未连接；🧪 dry-run。

## 5. 使用

### 按键

默认映射（可在配置里随便改）：

| 遥控器键 | 动作 |
|---|---|
| 上/下/左/右 | 方向键（按住连发） |
| OK | 回车 |
| 返回 | Esc |
| 主页 | ⌘Tab（切换 App） |
| 音量 +/−/静音 | 系统音量 |
| 语音键（Chromecast） | 按住说话：由遥控器 ATVV 推流自动开始/结束，无需映射到 `mic` |
| 电源 / YouTube / Netflix / 输入源（Chromecast） | 未绑定 |
| 菜单 / TV（小米 RC003） | 播放暂停 / 未绑定 |

以上是默认映射，全部可以在配置里改。

### 按住说话 → 虚拟麦克风

1. **按住**遥控器语音键，说话，**松开**。
2. 声音被写进 `BlackHole 2ch`；在微信/输入法/录音软件里把**麦克风**选成 `BlackHole 2ch`。
3. 日志（或菜单栏）会显示本次录音时长、帧数、峰值与判定；正常应为 `signal`。

> Mac mini 没有内置麦克风，所以系统默认没有可用输入设备；装好 BlackHole 后“系统设置 → 声音 → 输入”里会多出 BlackHole 2ch，这就是我们的虚拟麦克风回环。

### 说话直接上屏（可选）

配置里打开 `voice.transcribe = true`，每次松开后会在后台跑 whisper，然后把识别文字注入当前焦点输入框：

```json
"voice": {
  "mode": "hold",
  "sink": "blackhole",
  "blackhole_name": "BlackHole",
  "gain_db": 10.0,
  "max_seconds": 0.0,
  "transcribe": true,
  "transcribe_model": "~/models/ggml-base.bin",
  "type_text": true
}
```

录音 WAV 保存在 `~/Library/Logs/remotemic-mac/voice/`，可用来复听或手动喂给 whisper。

## 6. 配置

默认路径 `~/.config/remotemic-mac/config.json`（首次运行自动生成；任何子命令都可 `remotemic --config <路径> …` 指定）。改完保存，后台 2 秒内自动重载；菜单栏也有「重载配置」。

```bash
remotemic show-config > ~/.config/remotemic-mac/config.json   # 看全部字段
```

结构：

```json
{
  "version": 1,
  "device": "chromecast-remote",
  "options": { "double_click_seconds": 0.3, "long_press_seconds": 0.55, "repeat": true },
  "voice": { "mode": "hold", "sink": "blackhole", "blackhole_name": "BlackHole", "gain_db": 10.0, "max_seconds": 0.0, "transcribe": false, "type_text": true, "...": "..." },
  "buttons": {
    "ok": { "single": { "kind": "return" } },
    "home": { "single": { "kind": "key_combo", "keys": ["cmd", "tab"] } },
    "youtube": { "single": { "kind": "open_url", "target": "https://www.youtube.com" } },
    "power": { "single": { "kind": "open_app", "target": "Safari" } }
  }
}
```

动作种类 `kind`：

- `none` ／ `arrow_up|down|left|right` ／ `return` / `escape` / `delete` / `tab` / `space`
- `key_combo`：`keys: ["cmd","shift","p"]`，修饰键 `cmd ctrl alt shift fn`
- `media`：`volume_up|volume_down|volume_mute|play_pause|next_track|previous_track|fast_forward|rewind|brightness_up|brightness_down`
- `mouse`：`value: "left|right|middle"`，`text: "2"` 表示双击次数
- `text`：直接注入 Unicode 文本（中文可以）
- `open_app`：`target: "Safari"`
- `open_url`：`target: "https://…"` 或 `file:///…`
- `shell`：`value: "命令"`
- `voice_hold` / `voice_toggle`：绑定到语音键才生效

任意按键可配 `double` / `long`（长按 ≥0.55s，单击会被延迟 0.3s）；配了双击或长按后该键不再连发（与上游一致）。

## 7. 自检命令

```bash
remotemic doctor              # 体检 + 修复建议（--no-ble 跳过蓝牙扫描）
remotemic sniff               # 扫 BLE，看遥控器是否在广播；★ 表示可识别
remotemic hid                 # 打印遥控器原始 HID 报告和解析出的按键（按几下遥控器）
remotemic simulate ok         # 不用硬件走一遍映射（默认 dry-run）；--real 真的按键
remotemic simulate ok --hold 0.6   # 按住 0.6 秒，验证长按
remotemic mic-test            # 录 3 秒 BlackHole 输入，看 peak/verdict
remotemic show-config         # 打印生效配置
```

排查顺序建议：`doctor` → `hid` → `sniff` → `run --dry-run` → `mic-test`。

## 8. 与 Windows 版的差异

| 能力 | Windows 版 | macOS 版（本仓库） |
|---|---|---|
| 按键采集 | Raw Input + Frida HID tap | hidapi 读 IOHID 报告（无需注入） |
| 心跳/键鼠注入 | SendInput / UI Automation | Quartz CGEvent + NSEvent 媒体键 |
| 虚拟麦克风 | VB-CABLE | BlackHole 2ch（`brew install --cask blackhole-2ch`）；缺失时自动退化为 WAV 落盘 |
| 语音协议 | ATVV BLE GATT（RC003 主机开麦；Chromecast 设备发起） | 同一套（UUID/命令方向/ADPCM 解码/增益后处理一致；Chromecast 用 bleak 实现设备发起流 + 0E 保活） |
| 转写 | 接 whisper | 本地 whisper.cpp 命令行，可换任意 `transcribe_command` |
| FRP/诊断探针等硬件实验 | 有 | 未移植（macOS 上一般不需要） |
| 设置界面 | Qt 大窗口 | 菜单栏 + JSON 配置 |

## 9. 已知限制

- ATVV 16 kHz IMA-ADPCM 路径两型号通用；设备若协商到 8 kHz，会报 `UnsupportedSampleRateError` 并拒绝解码（不猜）。
- Chromecast 语音是“遥控器发起”：必须在遥控器上**按住语音键**才会开始录音，对着 Mac 说话；说完松开（或等待设备自动 `AUDIO_STOP`）即结束并写入 BlackHole。BLE 中途断开时会把已录到的部分正常收尾落盘。
- Chromecast 遥控器在 macOS 蓝牙里通常以 `Chromecast Remote` 广播；如果系统里显示的是其它名字，把名字加进 `remotemic_mac/devices.py` 的 `bluetooth_names` 即可被自动识别。
- **验证范围**：108 个自动化测试全部通过，其中 Chromecast 的设备发起流、畸形帧过滤、重复 START、强制收尾、**设备 STOP 后主机自动回 `MIC_CLOSE`**、写响应回退、0E 保活/静音停发等都用假 BLE 传输做了线上协议级验证；BlackHole 缺失时的 WAV 回退也有单测；但开发机现场未发现真实的 Chromecast Remote / 小米遥控器，因此真机语音的端到端录音尚未实测。实际使用时请先看 `~/Library/Logs/remotemic-mac/app.log` 是否出现 `BLE 已连接` / `ATVV` 调试日志。
- 遥控器不在广播/未连接时 `doctor` 的 BLE 项会是 `!`，不代表代码坏了；按任意键唤醒遥控器后重试。
- App 若一直扫描超时（日志提示“蓝牙扫描超时”），是系统还没给 `RemoteMic` 蓝牙权限：到 系统设置 → 隐私与安全性 → 蓝牙 里打开，或直接在终端里运行一次 `remotemic run` 让终端获得授权。
- BlackHole 是系统音频驱动，安装要管理员密码，本项目不会也无法替你静默安装；未安装时语音只进 `~/Library/Logs/remotemic-mac/voice/*.wav`（日志会报“打开 BlackHole 失败…本次语音改为 WAV 落盘”），装好并用 `sudo killall coreaudiod` 重启音频服务后再重启 App 即可。
- 无麦克风权限的 App 读不到 BlackHole；需要在目标 App 里授予麦克风权限。
- 注入文本到某些 Electron/终端/密码框可能无效，这是 macOS 辅助功能自身限制。
- Shell 动作以当前用户身份执行 `~/.zshrc` 登录 shell，请只写自己信任的命令。
- 首次通过脚本启动时，TCC 可能把权限记到终端上；要独立授权请用 `scripts/build_app.sh` 生成 App 并从访达打开。

## 10. 测试

```bash
pip install -e .[dev]
pytest -q
```

108 个纯逻辑测试（无需硬件）覆盖：ATVV 能力协商/命令/ADPCM/后处理、会话级控制包与音频帧流（AUDIO_START/STOP/SYNC、迟到包抑制、增益）、**Chromecast 设备发起式语音流**（TX 写入方向、AUDIO/CONTROL 订阅、CAPS 门控、重复/畸形帧过滤、设备松手后主机 `MIC_CLOSE`、丢 STOP 时强制收尾、0E 保活及断流停发、无响应写入回退、小米旧路径回归、BLE 选型不连错型号、VoiceLink→Daemon 录音联动、BlackHole 缺失时 VoiceSession 自动退化为 WAV 且不重复写文件）、RC003 与 Chromecast 报告解码、手势状态机（单击/双击/长按/连发/边沿）、配置读写与动作派发（dry-run）、转写命令模板与失败路径。

## 第三方组件

本目录只包含源码，不随仓库分发 Python 包或 `.app`。按 `pyproject.toml` 安装/打包时会使用：

| 组件 | 用途 | 许可证 |
|---|---|---|
| [bleak](https://github.com/hbldh/bleak) | BLE 扫描与 GATT（macOS 走 CoreBluetooth） | MIT |
| [cython-hidapi](https://github.com/trezor/cython-hidapi) | 读取遥控器 HID 报告（hidapi） | GPL-3.0 / BSD-3-Clause / 原始许可 三选一 |
| [python-sounddevice](https://github.com/spatialaudio/python-sounddevice) + PortAudio | 写 BlackHole / WAV | MIT |
| [NumPy](https://github.com/numpy/numpy) | PCM 与 ADPCM 处理 | BSD-3-Clause（另含 0BSD/MIT/Zlib/CC0 组件） |
| [PyObjC](https://github.com/ronaldoussoren/pyobjc)（Cocoa / Quartz） | 菜单栏、CGEvent、系统 API | MIT |
| [pytest](https://github.com/pytest-dev/pytest) | 仅开发/测试 | MIT |
| [BlackHole](https://github.com/ExistentialAudio/BlackHole) | 外部虚拟声卡（用户自行安装，不随本项目分发） | GPL-3.0 |

可选转写调用用户自行安装的 [whisper.cpp](https://github.com/ggerganov/whisper.cpp)（MIT）或任意命令模板。

## 致谢

协议与设备档案来自 [ZSTDJan/windows-remote-mic-app](https://github.com/ZSTDJan/windows-remote-mic-app)（GPL-3.0）。本移植同样以 GPL-3.0 发布。
