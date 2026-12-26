#!/usr/bin/env bash
# 把仓库打成 dist/RemoteMic.app：给 macOS 一个稳定的 TCC 身份（蓝牙/辅助功能/麦克风）。
# 主程序是编译出来的原生 Swift 启动器（见 scripts/launcher.swift），不是 bash 脚本：
# 实测 LaunchServices 启动“脚本型 .app”时，里面 Python 创建的 NSStatusItem 不会落位到菜单栏。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/dist/RemoteMic.app"
LOG_DIR="$HOME/Library/Logs/remotemic-mac"
CONFIG="${REMOTEMIC_CONFIG:-$HOME/.config/remotemic-mac/config.json}"

if [[ -z "${PYTHON:-}" ]]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="$PYTHON"
fi

if [[ ! -x "$PY" ]]; then
  echo "找不到 Python：$PY" >&2
  echo "先建虚拟环境并安装依赖：python3.12 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PY" - <<'CHECK'
import sys
mods = ["remotemic_mac", "bleak", "hid", "sounddevice", "numpy", "objc", "AppKit"]
missing = []
for name in mods:
    try:
        __import__(name)
    except Exception as exc:
        missing.append(f"{name} ({exc})")
if missing:
    sys.exit("依赖不完整：" + ", ".join(missing))
CHECK

# ── 运行期副本：放到 ~/Library/Application Support 下，避开 TCC 桌面保护 ──────────
# 实测（macOS 27.2.1）：LaunchServices 启动的 ad-hoc 应用读 ~/Desktop 上的文件会被 TCC 拦截
# 且不弹框——Python 会卡死在 _PyConfig_InitPathConfig → open(pyvenv.cfg)。所以启动器不能
# 直接指向 Desktop 上的 venv/源码：这里把源码包和 venv 克隆一份到非保护目录，launch.env 指向它。
RUNTIME="${REMOTEMIC_RUNTIME:-$HOME/Library/Application Support/RemoteMic/runtime}"
VENV_SRC="$(cd "$(dirname "$PY")/.." && pwd)"
rm -rf "$RUNTIME/app"
mkdir -p "$RUNTIME/app" "$RUNTIME/venv"
rsync -a --exclude '__pycache__' --exclude '*.egg-info' "$ROOT/remotemic_mac" "$RUNTIME/app/"
# venv 用 APFS clonefile 克隆（cp -Rc，几乎瞬时、不额外占盘）；失败退回普通拷贝
rm -rf "$RUNTIME/venv"
mkdir -p "$RUNTIME/venv"
( cd "$VENV_SRC" && cp -Rc . "$RUNTIME/venv/" ) 2>/dev/null || cp -R "$VENV_SRC/." "$RUNTIME/venv/"
RUNTIME_PY="$RUNTIME/venv/bin/python"
RUNTIME_APP="$RUNTIME/app"
if ! PYTHONPATH="$RUNTIME_APP" "$RUNTIME_PY" -c "import remotemic_mac, bleak, hid, sounddevice, numpy, objc, AppKit" 2>/dev/null; then
  echo "运行期副本自检失败：$RUNTIME_PY 无法导入依赖" >&2
  exit 1
fi
rm -rf "$RUNTIME/app/remotemic_mac/__pycache__" 2>/dev/null || true

mkdir -p "$LOG_DIR" "$ROOT/dist"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>RemoteMic</string>
  <key>CFBundleDisplayName</key><string>RemoteMic</string>
  <key>CFBundleIdentifier</key><string>local.remotemic.mac</string>
  <key>CFBundleExecutable</key><string>RemoteMic</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.2.0</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSBluetoothAlwaysUsageDescription</key>
  <string>RemoteMic 需要蓝牙来连接遥控器并接收语音。</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>RemoteMic 不直接录音，但需要该声明以便转发语音到虚拟声卡。</string>
  <key>NSAppleEventsUsageDescription</key>
  <string>RemoteMic 用 AppleScript 打开配置文件与日志目录。</string>
</dict>
</plist>
PLIST

cat > "$APP/Contents/Resources/launch.env" <<ENVFILE
PYTHON=$RUNTIME_PY
APPDIR=$RUNTIME_APP
CONFIG=$CONFIG
LOG=$LOG_DIR/app.log
ENVFILE

SWIFTC="${SWIFTC:-$(xcrun --find swiftc 2>/dev/null || command -v swiftc || true)}"
SDK="$(xcrun --show-sdk-path 2>/dev/null || true)"
ARCH="$(uname -m)"
BUILT=0
if [[ -n "$SWIFTC" && -f "$ROOT/scripts/launcher.swift" ]]; then
  # 显式给 -sdk：不给时 swiftc 偶尔报 unable to load standard library for target
  for _try in 1 2 3; do
    if "$SWIFTC" -O ${SDK:+-sdk "$SDK"} -target "${ARCH}-apple-macosx14.0" "$ROOT/scripts/launcher.swift" -o "$APP/Contents/MacOS/RemoteMic" 2>"$ROOT/dist/launcher-build.log"; then
      BUILT=1
      break
    fi
  done
fi
if [[ "$BUILT" == "1" ]]; then
  rm -f "$ROOT/dist/launcher-build.log"
else
  echo "警告：swiftc 不可用或编译失败，退回脚本启动器（菜单栏图标可能不显示）" >&2
  cat > "$APP/Contents/MacOS/RemoteMic" <<LAUNCH
#!/bin/bash
export PYTHONUNBUFFERED=1
export PYTHONPATH="$RUNTIME_APP\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$RUNTIME_PY" -m remotemic_mac --config "$CONFIG" run >>"$LOG_DIR/app.log" 2>&1
LAUNCH
  chmod +x "$APP/Contents/MacOS/RemoteMic"
fi

# 本地 ad-hoc 签名：让 LaunchServices/TCC 把 .app 当成一个稳定应用
codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true
# 移除隔离属性，避免首次打开被 Gatekeeper 拦（本地生成）
xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true

echo "已生成: ${APP}"
echo "运行期: ${RUNTIME}（源码副本 + venv 克隆，避开 Desktop 的 TCC 拦截）"
echo "启动:   open \"$APP\"   （或双击 RemoteMic.app）"
echo "日志:   ${LOG_DIR}/app.log（启动器日志 launcher.log）"
echo
echo "首次启动后到 系统设置 → 隐私与安全性 → 辅助功能 里勾选 RemoteMic，按键才会生效。"
