# 无线麦 · 把想法轻松说完整

**[下载 Windows 版](#下载与版本)** · [功能演示](#能做什么) · [选遥控器](#支持的设备) · [第一次使用](#第一次使用) · [交流与反馈](#交流与反馈)

**把蓝牙语音遥控器当作电脑上的无线麦克风。** 在 Windows 上点进输入框，按住话筒键，像聊天一样说话打字。无线麦免费开源，支持谷歌 Chromecast 遥控器和小米遥控器2 Pro。

给 AI 提修改意见，写全了动辄几百字，想写短点又得琢磨怎么概括。等第一句捋顺了，下一条却忘了。不妨边看边说，先把想法说完整，再让本地模型整理成清单。

<details>
<summary>English overview · Wireless voice typing for Windows</summary>

Use a compatible Chromecast Voice Remote or Xiaomi Remote 2 Pro to dictate into a Windows text field. Hold the microphone button to talk, then release it to finish. You can use a local speech model, organize long notes with optional text cleanup, or assign shortcuts and reusable phrases to buttons.

[Download for Windows](https://github.com/ZSTDJan/windows-remote-mic-app/releases/latest) · [Watch the demo in Chinese](https://www.bilibili.com/video/BV18B2hz6Ek2/) · [Setup guide in Chinese](apps/windows/rc003/README.md)

</details>

<p><a href="https://www.bilibili.com/video/BV18B2hz6Ek2/"><img src="docs/screenshots/intro/cover.webp" width="26%" align="middle" alt="无线麦宣传片封面，点击前往哔哩哔哩"></a>&nbsp; <strong><a href="https://www.bilibili.com/video/BV18B2hz6Ek2/">▶ 在 B 站看演示</a></strong> <sub>02:56 · <a href="docs/screenshots/intro/cover.png">高清封面</a></sub></p>

<table>
<tr>
<td width="50%"><a href="docs/screenshots/intro/feedback.png"><img src="docs/screenshots/intro/feedback.webp" alt="给 AI 提修改意见，边看初稿边说，保留临时补充的细节" width="480"></a><br>把没来得及打出来的细节说完</td>
<td width="50%"><a href="docs/screenshots/intro/voice.png"><img src="docs/screenshots/intro/voice.webp" alt="点进输入框，按住遥控器的话筒键说话，用无线麦转写" width="480"></a><br>按住说话，松手结束录音</td>
</tr>
</table>

## 下载与版本

支持 **64 位 Windows 10（1809 起）和 Windows 11**。部分 Windows 10 电脑的蓝牙兼容性仍在验证。

**[下载正式版 1.0.152](https://github.com/ZSTDJan/windows-remote-mic-app/releases/download/v1.0.152/RemoteMicRC003-1.0.152-portable-unsigned.zip)** · [版本说明](https://github.com/ZSTDJan/windows-remote-mic-app/releases/tag/v1.0.152) · [对应源码](https://github.com/ZSTDJan/windows-remote-mic-app/tree/v1.0.152) · [SHA256SUMS.txt](https://github.com/ZSTDJan/windows-remote-mic-app/releases/download/v1.0.152/SHA256SUMS.txt)

当前正式版为 **1.0.152**。修复部分谷歌遥控器关麦后无法再次录音、长按误触单击的问题。新增豆包输入法 1.2.2.16 语音适配，以及微信输入法 3.0.4.51、3.0.5.21 的开关型自动关麦适配。

旧版可在 [历史版本](https://github.com/ZSTDJan/windows-remote-mic-app/releases) 中下载。

升级前请完全退出旧版并备份配置，将新 ZIP 解压到新文件夹，再运行新版。同一台电脑、同一个 Windows 账户下会沿用原配置，无需手动复制。

完整解压 ZIP 后运行其中的 `无线麦 win版 <版本号>.exe`，不要只取出 EXE。程序未签名，Windows 可能弹出安全提示。请从本仓库下载。

## 能做什么

### 把一段口述整理成清单

“那个新手教程的入口放到页尾吧，哦不对，还是放在视频旁边吧。”说到一半改了口，整理后只保留最后的安排。下图用本地模型把 233 字口述整理成了 5 条修改意见，点击可查看原图。

<a href="docs/screenshots/intro/polish.png"><img src="docs/screenshots/intro/polish.webp" alt="233 字口述整理成 5 条修改意见，保留改口后的新手教程位置和只隐藏不删除的要求" width="960"></a>

想沿用输入法的语音功能，可以选「输入法转写」。想离线使用，可以下载识别模型，再按需开启「智能润色」。**多行清单会留在结果气泡里**，核对后点「复制全文」，再粘贴到输入框。

### 给常用动作留一颗键

在「按键」页，给同一颗键分别设置单击、双击和长按。例如单击确定键填入“先说说你打算怎么改”，看过文字后再决定是否发送。还可以用其他键切换窗口、翻页、调音量、操作鼠标、打开程序或触发 Quicker 动作。

<a href="docs/screenshots/intro/buttons.png"><img src="docs/screenshots/intro/buttons.webp" alt="谷歌遥控器的确定键可设置为单击填常用语、双击回车、长按 Esc" width="960"></a>

当前按键映射会自动保存。可以在「管理按键配置」里为写作和审稿各存一套，按需切换，也可以导出备份。

## 支持的设备

<table>
<tr>
<td width="50%"><a href="docs/screenshots/intro/remotes.png"><img src="docs/screenshots/intro/remotes.webp" alt="谷歌 Chromecast 语音遥控器和小米遥控器 2 Pro 的录音方式与版本差异" width="480"></a><br>两款遥控器怎么选</td>
<td width="50%"><a href="docs/screenshots/intro/connect.png"><img src="docs/screenshots/intro/connect.webp" alt="第一次使用，配对、连接测试、选择转写方式后在记事本试说" width="480"></a><br>连接后在记事本试说第一句</td>
</tr>
</table>

- **谷歌 Chromecast 语音遥控器**　想长段口述，推荐下方电池仓实拍图最左边的 A 款。按住说话时，遥控器本身不限时。也可以选开关型，按一下开始，再按一下结束。开关型可在软件里设置自动停麦时间。使用谷歌款时，Windows 只能有一个可用的蓝牙适配器。
- **小米遥控器 2 Pro**　按住说话，松手结束，单次最长 60 秒。需要自定义映射时，在「按键」页开启「增强按键」，按提示安装驱动。

**买谷歌款前，先请卖家拍电池仓。** 外观相同的遥控器可能使用不同主板，A 是这里的对照标记。有些版本只能按住说约 15 秒，请同时确认实际批次的录音时长和开关型支持情况。如果设备页提示录音限时，请选「按住型」分段说话。

![谷歌 Chromecast 电池仓实拍，推荐对照最左边的 A 款](docs/images/chromecast-battery-compartments.jpg)

<details>
<summary>查看谷歌和小米遥控器的正面实拍</summary>

![图示谷歌与小米遥控器实物对比](docs/images/remote-comparison.png)

</details>

## 第一次使用

首次试说建议用记事本，方便检查出字效果。只用按键可以跳过语音设置。

### 一、连遥控器

1. 打开 Windows 蓝牙设置，添加遥控器。小米同时长按“主页键 + 菜单键”，谷歌同时长按“返回键 + 主页键”，指示灯闪烁后在列表里选中遥控器。
2. 打开无线麦，在“设备”页点“选择设备”，选中刚配对的遥控器，再点“使用此设备”。
3. 点“连接遥控”。使用谷歌遥控器时，如提示开启蓝牙详细事件，请按提示允许。出现未就绪提示，按页面说明处理。
4. 连接后到“按键”页点“测试遥控器按键”，按几个键检查是否有响应。点“停止测试”后，选中要修改的键，设置单击、双击或长按动作，点“完成”保存。

![无线麦设备选择与连接状态](docs/screenshots/device-ready-status.jpg)

关闭设置窗口后，无线麦通常会在通知区域继续运行。需要退出时，请从通知区域选择“完全退出”。

### 二、语音转文字

#### 用输入法说话打字

1. 到“语音”页选择“输入法转写”，点“安装音频”。首次安装 VB-CABLE 后**重启电脑**，重新打开无线麦并连上遥控器。
2. 在无线麦里点“选推荐端点”，确认输出端点为 **`CABLE Input`**。在“选择程序”中选中已安装的转文字软件，打开它，把里面的麦克风设为 **`CABLE Output`**。
3. 第一次建议选“按住型”。**通过快捷键启动**的软件，要核对两边的语音快捷键。点“语音按键”旁的刷新图标，读取失败可手动录入。Chatterfly 由无线麦**直接控制录音**，不用设置快捷键。
4. 打开记事本，点一下空白处。按住遥控器话筒键说一句，松开后确认文字出现。支持“开关型”的遥控器也可以按一次开始，再按一次结束，切换后要核对对应的快捷键。

#### 模型转写和智能润色

1. 在“语音”页选“模型转写”。本地识别有三款模型，默认千问 0.6B，首次下载约 870 MB。下载后能离线使用，无需另装输入法或虚拟声卡。
2. 想把模型放在 D 盘，下载前点模型右侧的“··· → 更改存放位置”。三款识别模型共用一个位置，润色模型可单独选。换盘时会一起移动已有模型和未完成的下载。
3. 需要整理口述内容时打开“智能润色”。本地千问 2B 首次下载约 1.31 GB。点“编辑指令”可修改润色要求。
4. 在“录音与输入”里选“自动输入”或“仅显示结果”。选「自动输入」时，单行文字会尝试填入当前输入框，不代按回车。选「仅显示结果」时，文字留在气泡里，方便核对和复制。

选择在线服务需要配置密钥，服务商可能收费。在线识别会上传录音，在线润色会发送识别文字、润色指令和词典中的全部词条。首次选择模型转写时使用本地识别，润色默认关闭。

#### 应用自带语音

在“语音”页选“输入法转写”和“按住型”，在“应用自带语音”打开对应开关，让目标应用使用 `CABLE Output`。切回应用，点进输入框，按住话筒键说话。

**如果开启了列表中中文名称的聊天应用，松手后会直接发送消息。** WorkBuddy 和 Codex 会把文字留在草稿里。想先核对文字时，请先关闭这个应用的自带语音开关，改用输入法转写。

### 三、常见问题

- **连不上**　按方向键唤醒，在“选择设备”里点“刷新”。部分 USB 蓝牙适配器会在开麦后断连，可换用内置蓝牙或另一只适配器对照。
- **谷歌按键没反应或提示“按键数据不完整”**　保持连接，先结束录音和按键测试。到“支持”页，在“备用按键驱动”一栏点“安装驱动”。按系统提示操作后，到“按键”页点“测试遥控器按键”。
- **说话没出字**　在“设备”页找到“话筒测试”，点“开始测试”，按住话筒键说一句。未通过先查连接。通过后再用记事本试说。输入法转写请核对麦克风权限和两处音频端点，点“检查虚拟声卡”。使用本地模型时可点“检查修复”，气泡里有文字可点“复制全文”。
- **需要反馈**　在“支持”页开启“诊断日志”，再试一次，点“导出日志”。请附上 ZIP、出错时间和操作步骤。

更多配对、音频设置与排查步骤见[使用说明](apps/windows/rc003/README.md)。

### 四、使用须知

- 无线麦需要 Windows 管理员权限。确认下载来源和程序名称后，在系统授权提示中选择“是”。
- 打不开时请检查安全软件的拦截或隔离记录，并核对下载页提供的 SHA-256。公司电脑若限制安装驱动，请联系管理员。
- 游戏反作弊软件可能限制模拟按键，存在封号风险。请遵守游戏规则。
- 转文字软件更新后，遥控语音可能暂时不可用。出现兼容性提醒时，请核对所用版本。

## 界面介绍

<details>
<summary>查看设备页和两款遥控器的按键设置截图</summary>

| 1. 设备连接与状态 | 2. 谷歌按键映射 | 3. 小米按键映射 |
| --- | --- | --- |
| ![无线麦设备界面](docs/screenshots/device-overview.jpg) | ![谷歌遥控器按键设置界面](docs/screenshots/google-buttons.jpg) | ![小米遥控器按键设置界面](docs/screenshots/xiaomi-buttons.jpg) |

</details>

## 交流与反馈

无线麦 QQ 群：**89641716**

<img src="docs/images/qq-group-89641716.png" alt="无线麦 QQ 群 89641716 二维码" width="320">

<details>
<summary>开发与技术资料</summary>

[开发者文档](apps/windows/rc003/README.md) · 正式版源码和构建说明见 [v1.0.152](https://github.com/ZSTDJan/windows-remote-mic-app/tree/v1.0.152)。
元素导航的独立项目 OrthoFocus 见 [项目说明](apps/windows/orthofocus/README.md)。

</details>

## 支持项目

无线麦完全免费。如果它对你有帮助，欢迎点亮 GitHub 页面右上角的 Star，谢谢！

也欢迎用微信或支付宝扫描下方二维码自愿赞助，金额随意。

| 微信 | 支付宝 |
| :---: | :---: |
| <img src="docs/images/support-wechat.png" alt="微信赞助二维码" width="220"> | <img src="docs/images/support-alipay.png" alt="支付宝赞助二维码" width="220"> |

## 开源与安全

代码按 [GPL-3.0-only](LICENSE.md) 发布；第三方组件和素材按各自的许可与授权使用，见 [第三方说明](THIRD_PARTY_LICENSES/README.md) 和 [素材授权](ASSET_LICENSES.md)。普通问题与建议见 [参与说明](CONTRIBUTING.md)，安全问题请按[安全政策](SECURITY.md)联系维护者。
