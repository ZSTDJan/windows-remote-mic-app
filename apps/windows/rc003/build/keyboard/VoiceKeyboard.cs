using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using HIDMaestro;
using static KeyboardEntry;

// Keep entry and error reporting independent of the keyboard assembly. The
// CLR may reject the entire VoiceKeyboard type before it can enter a try.
internal static class KeyboardEntry
{
    internal static string step = "load";

    static int Main(string[] args)
    {
        try { return Start(args); }
        catch (Exception ex) { ReportFault(ex); throw; }
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    static int Start(string[] args) => VoiceKeyboard.Run(args);

    internal static int ErrorCode(Exception ex) => ex.Message switch {
        "field_changed" => 3, "keyboard_not_enumerated" => 4,
        "field_or_keys_busy" => 5, "release_unconfirmed" => 6, _ => 1
    };

    internal static void ReportFault(Exception error)
    {
        try {
            var cause = error.GetBaseException();
            string reason = cause switch {
                UnauthorizedAccessException => "access_denied",
                System.IO.FileNotFoundException or System.IO.DirectoryNotFoundException => "file_missing",
                DllNotFoundException or BadImageFormatException or System.IO.FileLoadException
                    or EntryPointNotFoundException or TypeLoadException => "module_load",
                System.ComponentModel.Win32Exception => "win32",
                TimeoutException => "timeout",
                OperationCanceledException => "cancelled",
                System.IO.IOException => "io_error",
                _ => ErrorCode(error) switch {
                    3 => "field_changed", 4 => "not_enumerated", 5 => "keys_busy",
                    6 => "release_unconfirmed", _ => "exception"
                }
            };
            long native = cause is System.ComponentModel.Win32Exception win
                ? unchecked((uint)win.NativeErrorCode) : -1L;
            // No messages, arguments, window handles or key combinations.
            Console.WriteLine(FormattableString.Invariant(
                $"fault {step} {reason} {unchecked((uint)cause.HResult)} {native}"));
        } catch (Exception) { } // Never affect the original result or cleanup.
    }
}

// The receiver owns the device through its inherited pipes. Only one
// field-bound gesture can hold keys. EOF releases it on receiver exit.
internal static class VoiceKeyboard
{
    [StructLayout(LayoutKind.Sequential)]
    struct GuiThreadInfo {
        public int size, flags;
        public IntPtr active, focus, capture, menu, move, caret;
        public int left, top, right, bottom;
    }
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] static extern bool GetGUIThreadInfo(uint tid, ref GuiThreadInfo info);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] static extern short GetKeyState(int key);
    [StructLayout(LayoutKind.Sequential)]
    struct RawDevice { public IntPtr handle; public uint type; }
    [DllImport("user32.dll", SetLastError=true)]
    static extern uint GetRawInputDeviceList([Out] RawDevice[] devices, ref uint count, uint size);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)]
    static extern uint GetRawInputDeviceInfoW(IntPtr device, uint command, StringBuilder name, ref uint count);
    static readonly HMKey[] Empty = Array.Empty<HMKey>();
    static IntPtr window, field;
    static uint process, fieldProcess;
    static readonly int[] ModifierKeys = { 0xa2, 0xa0, 0xa4, 0x5b, 0xa3, 0xa1, 0xa5, 0x5c };
    static HMKeyModifiers modifiers, chordModifiers;
    static HMKey[] trigger;
    static int virtualTrigger;
    static bool ownsModifiers, ownsTrigger;

    static bool OriginalField()
    {
        // A gesture starting with no focused field stays bound to that exact
        // state. A gesture starting in an edit can wait briefly for its return.
        long until = Environment.TickCount64 + 150;
        do {
            var foreground = GetForegroundWindow();
            var thread = GetWindowThreadProcessId(window, out var pid);
            if (thread == 0 || pid != process
                || (foreground != IntPtr.Zero && foreground != window)) return false;
            if (field != IntPtr.Zero &&
                (GetWindowThreadProcessId(field, out var childPid) == 0 || childPid != fieldProcess))
                return false;
            var info = new GuiThreadInfo { size = Marshal.SizeOf<GuiThreadInfo>() };
            if (foreground == window && GetGUIThreadInfo(thread, ref info)
                && (info.focus != IntPtr.Zero || field == IntPtr.Zero))
                return info.focus == field && GetForegroundWindow() == window;
            Thread.Sleep(10);
        } while (Environment.TickCount64 < until);
        return false;
    }
    static bool Down(int key) => (GetAsyncKeyState(key) & 0x8000) != 0;
    static void ReportOwnership(string state)
    {
        try { Console.WriteLine(state); } catch (System.IO.IOException) { }
    }
    static RawDevice[] Devices()
    {
        uint count = 0, size = (uint)Marshal.SizeOf<RawDevice>();
        if (GetRawInputDeviceList(null, ref count, size) != 0 || count == 0) return Array.Empty<RawDevice>();
        var devices = new RawDevice[count];
        uint read = GetRawInputDeviceList(devices, ref count, size);
        if (read == uint.MaxValue) return Array.Empty<RawDevice>();
        Array.Resize(ref devices, (int)read);
        return devices;
    }
    static void WaitForKeyboard(RawDevice[] before, bool bound)
    {
        long deadline = Environment.TickCount64 + 3000;
        do {
            if (bound && !OriginalField()) throw new InvalidOperationException("field_changed");
            foreach (var device in Devices()) {
                if (device.type != 1 || Array.Exists(before, old => old.handle == device.handle)) continue;
                uint count = 512;
                var name = new StringBuilder((int)count);
                if (GetRawInputDeviceInfoW(device.handle, 0x20000007, name, ref count) != uint.MaxValue
                    && name.ToString().Contains("VID_F055&PID_0F15", StringComparison.OrdinalIgnoreCase)) return;
            }
            Thread.Sleep(25);
        } while (Environment.TickCount64 < deadline);
        throw new InvalidOperationException("keyboard_not_enumerated");
    }
    static void Press(HMController keyboard)
    {
        step = "check_field";
        if (!OriginalField()) throw new InvalidOperationException("field_changed");
        step = "check_keys";
        if (Down(16) || Down(17) || Down(18) || Down(91) || Down(92)
            || Down(virtualTrigger)
            || ((virtualTrigger >= 0x60 && virtualTrigger <= 0x69 || virtualTrigger == 0x6e)
                && (GetKeyState(0x90) & 1) == 0))
            throw new InvalidOperationException("field_or_keys_busy");
        if (modifiers != HMKeyModifiers.None) {
            step = "press_modifiers";
            ownsModifiers = true;
            ReportOwnership("modifier");
            keyboard.SubmitKeyboard(modifiers, Empty);
            Thread.Sleep(55);
            if (!OriginalField()) throw new InvalidOperationException("field_changed");
        }
        step = "press_trigger";
        ownsTrigger = true;
        ReportOwnership("chord");
        keyboard.SubmitKeyboard(chordModifiers, trigger);
    }
    static bool AnyOwnedKeyDown()
    {
        if (ownsTrigger && Down(virtualTrigger)) return true;
        for (int i = 0; i < ModifierKeys.Length; i++) {
            if (((int)modifiers & (1 << i)) != 0 && Down(ModifierKeys[i])) return true;
        }
        return false;
    }
    static void Release(HMController keyboard)
    {
        if (!ownsModifiers && !ownsTrigger) return;
        string prior = step;
        step = "release";
        try {
            if (ownsTrigger && ownsModifiers) {
                keyboard.SubmitKeyboard(modifiers, Empty);
                Thread.Sleep(45);
            }
        } finally {
            keyboard.SubmitKeyboard(HMKeyModifiers.None, Empty);
            // Keep the USB device alive while Windows consumes the key-up report.
            int neutralSamples = 0;
            for (int attempt = 0; attempt < 12; ++attempt) {
                Thread.Sleep(30);
                if (!AnyOwnedKeyDown()) {
                    if (++neutralSamples >= 4) {
                        ownsModifiers = ownsTrigger = false;
                        ReportOwnership("neutral");
                        break;
                    }
                } else {
                    neutralSamples = 0;
                    keyboard.SubmitKeyboard(HMKeyModifiers.None, Empty);
                }
            }
        }
        if (ownsModifiers || ownsTrigger) throw new InvalidOperationException("release_unconfirmed");
        step = prior;
    }
    static Task<string> pendingRead;
    static string ReadLine()
    {
        if (pendingRead == null) return Console.ReadLine();
        var line = pendingRead.GetAwaiter().GetResult();
        pendingRead = null;
        return line;
    }
    static string Command(int seconds, bool watchFocus=false, string session=null)
    {
        pendingRead ??= Task.Run(() => Console.ReadLine());
        var until = Environment.TickCount64 + seconds * 1000L;
        do {
            if (pendingRead.Wait(40)) {
                string line = ReadLine();
                if (session == null || line == null || line == "finish " + session || line == "cancel " + session)
                    return line;
                pendingRead = Task.Run(() => Console.ReadLine());
            }
            if (watchFocus && !OriginalField()) throw new InvalidOperationException("field_changed");
        } while (Environment.TickCount64 < until);
        return null;
    }
    static bool Configure(string[] args)
    {
        if (args.Length != 6 || !long.TryParse(args[2], out var top) || !long.TryParse(args[3], out var focus)
            || !uint.TryParse(args[4], out process) || !uint.TryParse(args[5], out fieldProcess)) return false;
        window = new IntPtr(top);
        field = new IntPtr(focus);
        if (window == IntPtr.Zero || process == 0 || (field == IntPtr.Zero) != (fieldProcess == 0))
            return false;
        if (args[0] != "hold" && args[0] != "toggle") return false;
        var report = args[1].Split(':');
        if (report.Length != 3 || !byte.TryParse(report[0], out byte mask)
            || !byte.TryParse(report[1], out byte usage)
            || !byte.TryParse(report[2], out byte vk) || vk == 0 || vk == 255) return false;
        int index = Array.IndexOf(ModifierKeys, (int)vk);
        if (index >= 0 ? usage != 0 || (mask & (1 << index)) != 0
                       : usage < 0x04 || usage > 0x73) return false;
        virtualTrigger = vk;
        modifiers = (HMKeyModifiers)mask;
        chordModifiers = index < 0 ? modifiers : (HMKeyModifiers)(mask | (1 << index));
        trigger = usage == 0 ? Empty : new[] { (HMKey)usage };
        return true;
    }
    static void Gesture(HMController keyboard, bool hold, string session=null)
    {
        bool held = true;
        try {
            Press(keyboard);
            if (!hold) { Thread.Sleep(110); Release(keyboard); held=false; }
            step = "wait_finish";
            Console.WriteLine("started");
            var end = Command(610, watchFocus:hold, session:session);
            if (!hold && end == (session == null ? "finish" : "finish " + session)) {
                held=true; Press(keyboard); Thread.Sleep(110);
            }
        } finally { if (held) Release(keyboard); }
    }
    static int Listen(HMController keyboard)
    {
        step = "listen";
        Console.WriteLine("ready");
        int last = 0;
        string line;
        while ((line = ReadLine()) != null) {
            var parts = line.Split(' ');
            if (parts.Length == 2 && (parts[0] == "cancel" || parts[0] == "finish")) continue;
            if (parts.Length != 8 || parts[0] != "begin" || !int.TryParse(parts[1], out var id)
                    || id <= last || !Configure(parts[2..])) return 2;
            last = id;
            int code = 0;
            try {
                step = "check_field";
                if (!OriginalField()) throw new InvalidOperationException("field_changed");
                Gesture(keyboard, parts[2] == "hold", parts[1]);
            } catch (Exception ex) { code = ErrorCode(ex); ReportFault(ex); }
            step = "listen";
            Console.WriteLine($"idle {id} {code}");
            if (ownsModifiers || ownsTrigger || (code != 0 && code != 3 && code != 5)) return code;
        }
        return 0;
    }
    internal static int Run(string[] args)
    {
        bool standby = args.Length == 1 && args[0] == "--standby";
        bool prepare = args.Length > 1 && args[0] == "--prepare";
        if (!standby && !Configure(prepare ? args[1..] : args)) return 2;
        try {
            if (!standby && !OriginalField()) return 3;
            step = "open_backend";
            using var context = new HMContext(HMBackend.Usbip);
            // Prepare the selected voice backend before a short first gesture.
            // CreateController performs the same idempotent USB/IP setup as a
            // gesture; standby never configures a field or sends any keys.
            step = "build_profile";
            var profile = new HMProfileBuilder().Id("remotemic-virtual-keyboard").Name("Remote Mic Virtual Keyboard")
                .Vid(0xf055).Pid(0x0f15).Vendor("Remote Mic").ProductString("Remote Mic Virtual Keyboard")
                .Type("keyboard").Connection("usb").Descriptor(new HidDescriptorBuilder().Keyboard().Build())
                .InputReportSize(8).Build();
            step = "list_devices";
            var before = Devices();
            step = "create_controller";
            using var keyboard = context.CreateController(profile);
            step = "wait_keyboard";
            WaitForKeyboard(before, !standby);
            if (standby || prepare) return Listen(keyboard);
            step = "wait_start";
            Console.WriteLine("ready");
            if (Command(10) != "start") return 0;
            Gesture(keyboard, args[0] == "hold");
            return 0;
        } catch (Exception ex) {
            ReportFault(ex);
            return ErrorCode(ex);
        }
    }
}
