# 应用语音目标（按住遥控器按键，直接用别的软件自己的麦克风）

## 它解决什么问题

同一个话筒键已经能调用 WorkBuddy、豆包电脑版和 Codex 的自带语音（按住型）。但用户
还有一批软件只在输入框旁边放了"语音输入 / 语音听写"按钮，**没有全局快捷键**：

| 软件 | 自带语音入口 | 有无快捷键 |
| --- | --- | --- |
| 微信 | 语音输入文字 / 发语音（消息） | 有：`Ctrl+Win` / 右 `Alt`（输入框提示原文） |
| QQ | 语音输入文字 / 语音消息 | 有：语音输入文字 `Win+Alt`（按住）；语音消息无 |
| Hermes | 语音听写 | 无 |
| DeepSeek Harness | 开始语音输入 | 无 |

以前想让这些软件说话，必须先把窗口点到前台、再用鼠标点那个按钮，遥控器完全帮不上。
本次新增一个**独立的动作类型** `app_voice`：普通按键也能被指派成"按住就说 ×× 的语音"，
按下时自动把目标软件切到前台、触发它自己的语音入口，松手时撤销。

它和原有语音功能的关系：

- 话筒键 + 语音程序（搜狗 / 微信输入法 / 豆包输入法 / Chatterfly）**完全不变**，那条路径
  负责"把识别结果打进当前光标"。
- `app_voice` 是并行的第二层：**不接管识别**，只是替用户点目标软件自己的按钮。识别在目标
  软件里做，所以准确率、延迟、术语理解都跟那个软件自己说话时一模一样。

## 三种触发形状

注册表给每个目标声明一种 `trigger`，因为不同软件暴露的入口不一样：

- `hotkey`：软件自己有"按住"快捷键（微信 `Ctrl+Win` / 右 `Alt`、QQ `Win+Alt`）。按下 = 发
  keydown，松手 = 发 keyup。若软件只在自己输入框有光标时才认这个键（QQ 就是这样），目标同时
  声明 `composer_band`，按下前先点一下输入行。
- `hold`：软件只有按钮，而且按钮是按住型的。按下时在按钮上按下鼠标，松手时抬起。当前注册表
  里没有目标用它（QQ 有了自己的快捷键，就不去点工具条上的图标了），机制保留给没有快捷键的软件。
- `click`：软件只有按钮，点一下开始、再点一下停止（Hermes、DeepSeek Harness）。
- `focus`：软件既没有可点名的按钮，也不需要外挂驱动——只要把窗口切到前台、把光标点进
  输入框，**现有的语音管线**就会把识别结果打进这个窗口（豆包、Codex）。这一类只做
  "切前台 + 定位输入框"，开麦和一个字都不碰。

`native` 是保留值：豆包由内置 provider 那条通道负责，`app_voice` 会拒绝驱动它，避免两套
逻辑同时开麦。

### focus 类目标怎么定位输入框

不能靠 UI Automation 枚举：豆包那种 Chromium 大树上 `FindAll(Descendants)` 会跑几分钟都
不返回（实测过一次，直接把进程挂住）。所以按几何位置来——输入行固定在窗口底边往上某个
距离，`composer_band` 就是这个距离（豆包 95 像素，实测点进去后焦点落点 rect 与输入框
占位文字完全重合）。

落地前实测过：切前台 → 按坐标点输入行 → 用 unicode 注入打 `test1` → 豆包输入框里出现
`test1` 且光标可见，随后用退格清掉。说明"激活焦点"这一步是真的成立的，而不是只是把窗口
拉到前面。

## 会话切换（另一条腿，目前只有 Codex 有真值）

说话解决"说进当前这个输入框"，切换会话解决"说给哪一段对话"。这里刻意不复用点击侧边栏，
而是发目标软件自己的快捷键，因为侧边栏的结构每个主题都不一样。

注册表里有三个字段，空字符串一律表示**还没核实**，调用方会拒绝，绝不猜：

| 字段 | 含义 | 已知真值 |
| --- | --- | --- |
| `session_search` | 打开"搜索对话/会话"框，可再打字定位 | 豆包：`Ctrl+G`（豆包工作 → 设置 → 快捷键设置里的"搜索对话"） |
| `session_prev` | 上一个对话 | 豆包：`Ctrl+Shift+'`；Codex（ChatGPT 桌面端）：`Ctrl+Shift+[` |
| `session_next` | 下一个对话 | 豆包：`Ctrl+Shift+;`；Codex：`Ctrl+Shift+]` |

豆包那三组是照着客户端「设置 → 快捷键设置」页的原文抄的（同一页里还有
"快捷切换对话 1~9" = `Ctrl+1~9`，要直达第 N 个对话时比逐个翻更快）。Codex 那两组出自
OpenAI 的 Commands 参考页（Windows 一节）的 previous / next chat。

为什么空着也不填一个"看起来合理"的组合：这些按键是直接注入到**当前前台窗口**的，
猜错的代价是把一段乱码打进用户正在写的输入框。宁可在探针里报
`has no verified conversation ... shortcut yet`。

`open_session_search()` 与 `step_session()` 都会先解析快捷键、再切前台，解析失败时窗口
一步都不动。

## 配置

设置页 → 某个普通按键 → 动作下拉框新增分组 **「应用语音（按住直接说）」**：

- 豆包 语音（自动切前台）
- Codex 语音（自动切前台）
- 微信 语音转文字（按住 Ctrl+Win）
- 微信 语音消息（按住右 Alt）
- QQ 语音输入文字（按住 Win+Alt）
- Hermes 语音听写
- DeepSeek Harness 语音输入

落盘格式（`key_bindings.json`）：

```json
{ "kind": "app_voice", "keys": [], "voice_target": "wechat" }
```

`voice_target` 只接受小写 ASCII 标识（字母 / 数字 / 下划线，≤32 字符）。这不是装饰：
它让手改的绑定文件无法把路径或命令行塞进这一层，未知标识在按下时被拒绝并记日志。

单击是"按住说话"：按下即开始，松手即结束，长度由用户控制。双击 / 长按没有第二个边沿可
用来收尾，因此走"点一次、说一句、6 秒后自动收"的兜底路径（`_APP_VOICE_TAP_HOLD_SECONDS`）。

## 未启动的软件怎么办

`ensure_window()` 的解析顺序是：找活着的窗口 → 找不到窗口但有进程（托盘型应用，例如
Hermes 的主窗口是 `SW_HIDE`）→ 还原该窗口 → 都没有才启动 → 最多等 12 秒窗口出现 →
再等 0.9 秒渲染 → 2.5 秒内找控件。

失败不会静默：`AppVoiceSession.last_error` 带具体原因（未安装 / 启动超时 / 窗口没找到 /
控件没找到 / 窗口不在前台），日志里是一条 `app voice press failed: target=… error=…`。

## 安全边界

- **前台守卫**：真正点鼠标之前核对 `GetForegroundWindow()`，不是目标窗口就抛错，绝不把
  点击投递给用户正在用的其它窗口。
- **切前台**：`SetForegroundWindow` 经常"假成功"，所以 `focus_window()` 会
  `ShowWindow(SW_RESTORE)` → `SetForegroundWindow` → 用 `GetForegroundWindow` 核对 →
  失败则注入一次 Alt 键解锁前台锁 → 再核对 → 再 `SwitchToThisWindow` → 最后
  `AttachThreadInput` + `BringWindowToTop` + `SetFocus`。
- **不占输入主线程**：找窗口、找控件要几百毫秒，全部放到 worker 线程；松开边沿只置标志，
  由 worker 在按下完成后立即补一次松开。这样 Raw Input 回调不会被阻塞，热键不会卡住。
- **不用 `win32_input` 的鼠标/键盘按住接口**：那两个接口要求物理按键追踪器在跑（防止语音
  手势被卡住），独立动作没有这个上下文，会在"用户正好拖着东西"时报
  `MouseButtonInUseError`。本模块自己发最小 `SendInput`，热键路径同样自持，避免把
  `app_voice` 绑死在物理按键状态机上。
- **识别结果不进剪贴板**：会话搜索用 unicode 键盘事件直接打字，不改剪贴板内容。

## 代码位置

| 文件 | 内容 |
| --- | --- |
| `src/ovb_rc003/app_voice_targets.py` | 目标注册表、判活、启动、切前台、UIA 找控件、按下/松开、`AppVoiceRouter` |
| `src/ovb_rc003/key_mapping.py` | `ActionKind.APP_VOICE`、`ButtonAction.voice_target`、`normalize_voice_target` |
| `src/ovb_rc003/settings_ui.py` | 设置页分组与标签互转 |
| `src/ovb_rc003/app.py` | 按下/松开边沿接入；双击/长按的兜底点击路径 |
| `scripts/app_voice_probe.py` | 命令行探针：`list / status / press / release / cycle / session / step` |
| `tests/test_app_voice_targets.py` | 注册表、覆盖规则、路由顺序、绑定格式 |

## 探针怎么用

```powershell
$env:PYTHONPATH = "apps\windows\rc003\src"
python apps\windows\rc003\scripts\app_voice_probe.py list
python apps\windows\rc003\scripts\app_voice_probe.py status wechat
python apps\windows\rc003\scripts\app_voice_probe.py press wechat
python apps\windows\rc003\scripts\app_voice_probe.py release
```

`--override '{"wechat": {"hotkey": "rctrl+rwin"}}'` 可以在不改代码的前提下试别的组合键。

## 按键安全（不能让 Alt 卡住）

注入按键最大的事故不是"没唤起来"，是"按下去了没松开"。Alt 被逻辑按住时，记事本、Electron
编辑器里所有字母键都会变成菜单快捷键——看起来像"键盘坏了"，而微信这种自己处理输入的应用
还正常，很容易误判。这里加了三道保险：

1. **扩展键必须带 `KEYEVENTF_EXTENDEDKEY`**：右 Alt、右 Ctrl、左右 Win、Insert/Delete/方向键
   都是扩展键，按下和抬起必须带同一个标志。之前右 Alt 抬起时漏了这个标志，键就没清掉。
2. **每次抬起都扫一遍所有修饰键**：`release_all_modifiers()` 无条件给 11 个修饰键发 key-up，
   不依赖"我记得刚才按了什么"。抬起逻辑在独立进程里跑时（探针 CLI）也能清干净。
3. **按住上限 60 秒**：`AppVoiceRouter` 每次按下都挂一个看门狗，超时就自己松开并写一条警告，
   防止松手边沿丢失后键一直按着。

## 加一个新软件

在 `app_voice_targets.py` 的 `TARGETS` 里补一条：进程名、窗口类名、`trigger`、控件名
（或快捷键）、以及启动命令。控件名用 UI Automation 的 `Name`，探针的 `status` /
`cycle` 子命令能把窗口里所有带名字的按钮列出来。

## 已知限制（检查点待实测）

- **单击按住时长**：微信按住式的松手收尾已实测（松手后语音条消失）。QQ 语音输入文字也已
  实测：按住 `Win+Alt` 期间输入条最后一枚图标变蓝并保持，松手立刻复位、光标留在输入框。
  前提是**光标必须在 QQ 输入框里**——面板态（只有 360 px 会话列表、没有输入框）按这个组合
  键没有任何反应，所以 `qq` 目标声明了 `composer_band=140`：先点输入行再发键。
- **QQ 语音消息**：工具条那枚麦克风按钮打开的是"按住空格键开始说话"的录音面板，属于语音
  消息，不是语音转文字；QQ 也没有给它快捷键。本次不驱动它，需要时用 `hold` 触发器单独加
  一个目标即可（面板里靠空格录，鼠标按住没用）。
- **DeepSeek Harness**：按钮能被找到（`开始语音输入`，坐标稳定），点击注入成功但界面没有
  可见状态变化，原因未定；已排除 `InvokePattern`、`LegacyIAccessible`、`Toggle` 三种模式
  （该按钮对三者都返回 NULL），也排除了"必须长按"的猜测。可能是它需要先让输入框 DOM
  获得焦点，或麦克风权限弹窗被系统静默处理。**在修好之前，`dsh` 目标建议先不要绑定。**
- **前台抢占**：切前台会让用户当前的窗口失去焦点，这是"用别人的语音"的固有代价；不想被
  抢焦点时，应改用内置 provider 那条路。
- **未做真机长时间验收**：按键到语音的端到端只在桌面环境用注入方式验证，真实遥控器连打
  与长时间按住仍待验收。
