// RemoteMic 原生启动器。
//
// 为什么需要它：实测 macOS 27 上，LaunchServices 直接启动“bash 脚本型” .app（脚本再 exec python）
// 时，Python 里创建的 NSStatusItem 不会被放进菜单栏（按钮窗口高度为 0，界面“看不见”）；
// 而真正的 Mach-O 应用可以正常显示状态栏图标。所以 .app 的主程序用这个 Swift 小启动器：
//   1. 读 Contents/Resources/launch.env（构建时写入的解释器/源码/配置/日志路径）；
//   2. 单实例锁（flock），重复双击不会出现两个图标；
//   3. posix_spawn 拉起 `python -m remotemic_mac --config <cfg> run`，stdout/stderr 追加到 app.log；
//   4. 等待子进程结束并以同样状态退出。
// Python 子进程不是 bundle，启动后自己 setActivationPolicy(.accessory) 再建 NSStatusItem，
// 这条路径已在本机验证图标能正常出现。

import Foundation

let logDir = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Logs/remotemic-mac")
let launcherLog = (logDir as NSString).appendingPathComponent("launcher.log")

func report(_ message: String) {
    let line = "[\(ISO8601DateFormatter().string(from: Date()))] \(message)\n"
    if let handle = FileHandle(forWritingAtPath: launcherLog) {
        handle.seekToEndOfFile()
        handle.write(line.data(using: .utf8)!)
        handle.closeFile()
    } else {
        FileManager.default.createFile(atPath: launcherLog, contents: line.data(using: .utf8))
    }
}

func readLaunchEnv() -> [String: String] {
    let resDir = Bundle.main.resourceURL?.path ?? "\(Bundle.main.bundlePath)/Contents/Resources"
    let envFile = (resDir as NSString).appendingPathComponent("launch.env")
    guard let raw = try? String(contentsOfFile: envFile, encoding: .utf8) else {
        report("缺少 \(envFile)")
        exit(2)
    }
    var result: [String: String] = [:]
    for line in raw.split(separator: "\n", omittingEmptySubsequences: true) {
        guard let eq = line.firstIndex(of: "=") else { continue }
        let key = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
        let value = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
        result[key] = value
    }
    return result
}

func rotateLog(_ path: String, maxBytes: UInt64 = 2_000_000) {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: path),
          let size = attrs[.size] as? UInt64, size > maxBytes else { return }
    let backup = path + ".1"
    try? FileManager.default.removeItem(atPath: backup)
    try? FileManager.default.moveItem(atPath: path, toPath: backup)
}

func cStrings(_ values: [String]) -> [UnsafeMutablePointer<CChar>?] {
    return values.map { strdup($0) } + [nil]
}

let env = readLaunchEnv()
guard let python = env["PYTHON"], let appDir = env["APPDIR"], let config = env["CONFIG"], let logPath = env["LOG"] else {
    report("launch.env 不完整：\(env)")
    exit(2)
}
guard FileManager.default.isExecutableFile(atPath: python) else {
    report("Python 解释器不可用：\(python)")
    exit(2)
}

// 单实例锁：锁随进程生命周期存在；父进程一直等子进程，所以锁一直被持有。
let stateDir = (NSHomeDirectory() as NSString).appendingPathComponent(".local/state/remotemic-mac")
try? FileManager.default.createDirectory(atPath: stateDir, withIntermediateDirectories: true)
let lockPath = (stateDir as NSString).appendingPathComponent("app.lock")
let lockFD = open(lockPath, O_CREAT | O_RDWR, 0o644)
if lockFD >= 0 && flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
    report("已有实例在运行，忽略本次启动")
    exit(0)
}

try? FileManager.default.createDirectory(atPath: (logPath as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
rotateLog(logPath)

var childEnv = ProcessInfo.processInfo.environment
childEnv["PYTHONUNBUFFERED"] = "1"
childEnv["PYTHONPATH"] = appDir + (childEnv["PYTHONPATH"].map { ":" + $0 } ?? "")
childEnv["REMOTEMIC_LAUNCHED_FROM_APP"] = "1"
let envStrings = childEnv.map { "\($0.key)=\($0.value)" }

let arguments = [python, "-m", "remotemic_mac", "--config", config, "run"]
var argv = cStrings(arguments)
var envp = cStrings(envStrings)

var actions: posix_spawn_file_actions_t?
posix_spawn_file_actions_init(&actions)
posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0)
posix_spawn_file_actions_addopen(&actions, 1, logPath, O_WRONLY | O_CREAT | O_APPEND, 0o644)
posix_spawn_file_actions_adddup2(&actions, 1, 2)
if chdir(appDir) != 0 {
    report("chdir 失败：\(appDir)")
}

var pid: pid_t = 0
let rc = posix_spawn(&pid, python, &actions, nil, &argv, &envp)
posix_spawn_file_actions_destroy(&actions)
if rc != 0 {
    report("posix_spawn 失败：\(rc) \(String(cString: strerror(rc)))")
    exit(2)
}
report("已启动 RemoteMic 守护进程 pid=\(pid)")

var status: Int32 = 0
while true {
    let waited = waitpid(pid, &status, 0)
    if waited == pid { break }
    if waited < 0 && errno == EINTR { continue }
    report("waitpid 失败：\(errno)")
    exit(2)
}
// waitpid 状态字：低 7 位为 0 表示正常退出，退出码在高 8 位；否则为信号终止。
if (status & 0x7f) == 0 {
    let code = (status >> 8) & 0xff
    report("守护进程退出 code=\(code)")
    exit(code)
}
report("守护进程被信号终止 signal=\(status & 0x7f)")
exit(1)
