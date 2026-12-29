// One-shot diagnostic companion only. No application reference or persistent hook.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;

public static class RemoteMicHangCapture {
 [DllImport("kernel32.dll",SetLastError=true)] static extern IntPtr OpenProcess(uint access,bool inherit,uint pid);
 [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool QueryFullProcessImageNameW(IntPtr p,uint flags,StringBuilder text,ref int length);
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
 [StructLayout(LayoutKind.Sequential)] struct Security {public int size;public IntPtr descriptor;public int inherit;}
 [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)] struct Startup {
  public int cb;public string reserved,desktop,title;public int x,y,width,height,xchars,ychars,fill,flags;
  public short show,reservedSize;public IntPtr reservedData,stdin,stdout,stderr;
 }
 [StructLayout(LayoutKind.Sequential)] struct StartupEx {public Startup info;public IntPtr attributes;}
 [StructLayout(LayoutKind.Sequential)] struct ProcessInfo {public IntPtr process,thread;public uint pid,tid;}
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool CreatePipe(out IntPtr read,out IntPtr write,ref Security security,uint size);
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool SetHandleInformation(IntPtr handle,uint mask,uint flags);
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool InitializeProcThreadAttributeList(IntPtr attributes,int count,uint flags,ref IntPtr size);
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool UpdateProcThreadAttribute(IntPtr attributes,uint flags,IntPtr attribute,IntPtr value,IntPtr size,IntPtr previous,IntPtr returned);
 [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr attributes);
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool CreateProcessW(string app,StringBuilder command,IntPtr pa,IntPtr ta,bool inherit,uint flags,IntPtr env,string cwd,ref StartupEx startup,out ProcessInfo process);
 [DllImport("kernel32.dll",SetLastError=true)] static extern uint ResumeThread(IntPtr thread);
 [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle,uint milliseconds);
 [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr handle,out uint code);
 [DllImport("kernel32.dll",SetLastError=true)] static extern bool GetProcessTimes(IntPtr handle,out long created,out long exited,out long kernel,out long user);
 [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr handle,uint code);
 [DllImport("iphlpapi.dll")] static extern uint GetExtendedTcpTable(IntPtr table,ref uint size,bool ordered,uint family,uint kind,uint reserved);
 [DllImport("dbghelp.dll",SetLastError=true)] static extern bool MiniDumpWriteDump(IntPtr process,uint pid,IntPtr file,uint kind,IntPtr exception,IntPtr stream,IntPtr callback);
 [DllImport("advapi32.dll",SetLastError=true)] static extern IntPtr OpenThreadWaitChainSession(uint flags,WctCallback callback);
 [DllImport("advapi32.dll",SetLastError=true)] static extern bool GetThreadWaitChain(IntPtr session,IntPtr context,uint flags,uint tid,IntPtr count,IntPtr nodes,IntPtr cycle);
 [DllImport("advapi32.dll")] static extern void CloseThreadWaitChainSession(IntPtr session);
 delegate void WctCallback(IntPtr session,IntPtr context,uint status,IntPtr count,IntPtr nodes,IntPtr cycle);
 public class Outcome { public string state; public int winerror; public long elapsedMs,bytes; }
 public class ToolOutcome : Outcome { public int exitCode; public string stdout="",stderr=""; public bool truncated; }
 public class WaitNode { public int type,status; public uint pid,tid,waitTime,contextSwitches; }
 public class WaitResult : Outcome { public uint tid; public bool cycle; public List<WaitNode> nodes=new List<WaitNode>(); }
 public class Module { public string name,path; public long baseAddress,bytes; }
 public class ModuleResult : Outcome { public List<Module> modules=new List<Module>(); }
 public class TcpConnection {public int state,localPort,remotePort;public bool remoteLoopback;}
 public class TcpResult : Outcome {public int nonLoopbackOmitted;public List<TcpConnection> connections=new List<TcpConnection>();}

 public static TcpResult Tcp(uint pid,string exe,long startedTicks) {
  TcpResult r=new TcpResult();
  if(!Matches(pid,exe,startedTicks)){r.state="target_changed_or_exited";return r;}
  uint size=0;uint code=GetExtendedTcpTable(IntPtr.Zero,ref size,false,2,5,0);
  if(code!=122 || size<4 || size>16777216){r.state="query_failed";r.winerror=(int)code;return r;}
  for(int attempt=0;attempt<2;attempt++) {
   uint allocated=size;IntPtr buffer=Marshal.AllocHGlobal((int)size);
   try {
    code=GetExtendedTcpTable(buffer,ref size,false,2,5,0);
    if(code==122)continue;
    if(code!=0){r.state="query_failed";r.winerror=(int)code;return r;}
    int count=Marshal.ReadInt32(buffer);
    if(count<0 || 4L+count*24L>allocated){r.state="invalid_table";return r;}
    for(int i=0;i<count;i++) {
     IntPtr row=IntPtr.Add(buffer,4+i*24);
     if((uint)Marshal.ReadInt32(row,20)!=pid)continue;
     uint local=(uint)Marshal.ReadInt32(row,4),remote=(uint)Marshal.ReadInt32(row,12);
     if((local&255)!=127 || (remote!=0 && (remote&255)!=127)){r.nonLoopbackOmitted++;continue;}
     int localPort=Marshal.ReadInt32(row,8),remotePort=Marshal.ReadInt32(row,16);
     r.connections.Add(new TcpConnection {state=Marshal.ReadInt32(row),localPort=((localPort&255)<<8)|((localPort>>8)&255),remotePort=((remotePort&255)<<8)|((remotePort>>8)&255),remoteLoopback=(remote&255)==127});
    }
    r.state="success";return r;
   } finally {Marshal.FreeHGlobal(buffer);}
  }
  r.state="table_changed";r.winerror=(int)code;return r;
 }

 static bool HandleMatches(IntPtr handle,string exe,long startedTicks) {
  if(handle==IntPtr.Zero)return false;
  try {
   long created,exited,kernel,user;uint code;
   if(!GetProcessTimes(handle,out created,out exited,out kernel,out user) || DateTime.FromFileTimeUtc(created).Ticks!=startedTicks || !GetExitCodeProcess(handle,out code) || code!=259)return false;
   StringBuilder text=new StringBuilder(32768);int size=text.Capacity;
   return QueryFullProcessImageNameW(handle,0,text,ref size) && String.Equals(Path.GetFullPath(exe),Path.GetFullPath(text.ToString()),StringComparison.OrdinalIgnoreCase);
  } catch {return false;}
 }
 public static bool Matches(uint pid,string exe,long startedTicks) {
  IntPtr handle=OpenProcess(0x1000,false,pid);
  try{return HandleMatches(handle,exe,startedTicks);}finally{if(handle!=IntPtr.Zero)CloseHandle(handle);}
 }
 public static ModuleResult Modules(uint pid,string exe,long startedTicks) {
  ModuleResult r=new ModuleResult();
  if(!Matches(pid,exe,startedTicks)){r.state="target_changed_or_exited";return r;}
  try {
   using(Process p=Process.GetProcessById((int)pid)) foreach(ProcessModule m in p.Modules)
    r.modules.Add(new Module {name=m.ModuleName,path=m.FileName,baseAddress=m.BaseAddress.ToInt64(),bytes=m.ModuleMemorySize});
   r.state="success";
  } catch(System.ComponentModel.Win32Exception e){r.state="failed";r.winerror=e.NativeErrorCode;}
    catch(InvalidOperationException){r.state="target_exited";}
  return r;
 }
 public static Outcome Dump(uint pid,string exe,long startedTicks,string path,bool heap) {
  Outcome r=new Outcome();Stopwatch clock=Stopwatch.StartNew();IntPtr handle=IntPtr.Zero;
  try {
   handle=OpenProcess(0x450,false,pid); // query information, read memory, duplicate handles
   if(handle==IntPtr.Zero){r.state="open_failed";r.winerror=Marshal.GetLastWin32Error();return r;}
   if(!HandleMatches(handle,exe,startedTicks)){r.state="target_changed_or_exited";return r;}
   // Thread stacks always; heap snapshot only for the disposable process we own.
   uint flags=0x1824; // unloaded modules, handles, full memory map, thread info
   if(heap)flags|=0x3; // full memory and data segments; preserves Python heap
   using(FileStream file=new FileStream(path,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
    if(!MiniDumpWriteDump(handle,pid,file.SafeFileHandle.DangerousGetHandle(),flags,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero)) {
     r.state="failed";r.winerror=Marshal.GetLastWin32Error();
    } else {r.state="success";r.bytes=file.Length;}
   }
   if(r.state!="success" && File.Exists(path))File.Delete(path);
  } catch(System.ComponentModel.Win32Exception e){r.state="failed";r.winerror=e.NativeErrorCode;}
    catch(Exception e){r.state=e.GetType().Name;}
  finally {if(handle!=IntPtr.Zero)CloseHandle(handle);r.elapsedMs=clock.ElapsedMilliseconds;}
  return r;
 }
 public static ToolOutcome Stack(string tool,uint pid,string exe,long startedTicks,IntPtr job,bool native,int timeoutMs) {
  ToolOutcome r=new ToolOutcome();Stopwatch clock=Stopwatch.StartNew();
  if(job==IntPtr.Zero){r.state="cleanup_guard_missing";return r;}
  // Keep the verified process object alive throughout the external PID-based read.
  IntPtr target=OpenProcess(0x1000,false,pid);
  if(!HandleMatches(target,exe,startedTicks)){if(target!=IntPtr.Zero)CloseHandle(target);r.state="target_changed_or_exited";return r;}
  IntPtr outRead=IntPtr.Zero,outWrite=IntPtr.Zero,errRead=IntPtr.Zero,errWrite=IntPtr.Zero;
  IntPtr attributes=IntPtr.Zero,handleList=IntPtr.Zero,environment=IntPtr.Zero;bool initialized=false;
  ProcessInfo child=new ProcessInfo();StreamReader stdout=null,stderr=null;Task<string> outTask=null,errTask=null;
  try {
   Security security=new Security {size=Marshal.SizeOf(typeof(Security)),inherit=1};
   if(!CreatePipe(out outRead,out outWrite,ref security,0) || !CreatePipe(out errRead,out errWrite,ref security,0) ||
      !SetHandleInformation(outRead,1,0) || !SetHandleInformation(errRead,1,0))throw new System.ComponentModel.Win32Exception();
   IntPtr size=IntPtr.Zero;InitializeProcThreadAttributeList(IntPtr.Zero,1,0,ref size);
   attributes=Marshal.AllocHGlobal(size);
   if(!InitializeProcThreadAttributeList(attributes,1,0,ref size))throw new System.ComponentModel.Win32Exception();
   initialized=true;handleList=Marshal.AllocHGlobal(IntPtr.Size*2);
   Marshal.WriteIntPtr(handleList,0,outWrite);Marshal.WriteIntPtr(handleList,IntPtr.Size,errWrite);
   if(!UpdateProcThreadAttribute(attributes,0,(IntPtr)0x20002,handleList,(IntPtr)(IntPtr.Size*2),IntPtr.Zero,IntPtr.Zero))throw new System.ComponentModel.Win32Exception();
   SortedDictionary<string,string> values=new SortedDictionary<string,string>(StringComparer.OrdinalIgnoreCase);
   foreach(System.Collections.DictionaryEntry value in Environment.GetEnvironmentVariables())values[(string)value.Key]=(string)value.Value;
   values["_NT_SYMBOL_PATH"]=Path.GetDirectoryName(tool);values.Remove("_NT_ALT_SYMBOL_PATH");
   StringBuilder block=new StringBuilder();foreach(KeyValuePair<string,string> value in values)block.Append(value.Key).Append('=').Append(value.Value).Append('\0');block.Append('\0');
   environment=Marshal.StringToHGlobalUni(block.ToString());
   StartupEx startup=new StartupEx();startup.info.cb=Marshal.SizeOf(typeof(StartupEx));startup.info.flags=0x100;
   startup.info.stdout=outWrite;startup.info.stderr=errWrite;startup.attributes=attributes;
   StringBuilder command=new StringBuilder("\""+tool+"\" dump --pid "+pid+" --json"+(native?" --native":" --nonblocking"));
   // Assign while suspended, then resume: no orphan-profiler startup race.
   if(!CreateProcessW(tool,command,IntPtr.Zero,IntPtr.Zero,true,0x08080404,environment,Path.GetDirectoryName(tool),ref startup,out child))throw new System.ComponentModel.Win32Exception();
   if(!AssignProcessToJobObject(job,child.process)){r.state="cleanup_guard_failed";r.winerror=Marshal.GetLastWin32Error();return r;}
   stdout=new StreamReader(new FileStream(new SafeFileHandle(outRead,true),FileAccess.Read),Encoding.UTF8);outRead=IntPtr.Zero;
   stderr=new StreamReader(new FileStream(new SafeFileHandle(errRead,true),FileAccess.Read),Encoding.UTF8);errRead=IntPtr.Zero;
   CloseHandle(outWrite);outWrite=IntPtr.Zero;CloseHandle(errWrite);errWrite=IntPtr.Zero;
   outTask=Task.Run(()=>ReadBounded(stdout,1048576,r));errTask=Task.Run(()=>ReadBounded(stderr,65536,r));
   if(ResumeThread(child.thread)==0xffffffff)throw new System.ComponentModel.Win32Exception();
   if(WaitForSingleObject(child.process,(uint)timeoutMs)==258){r.state="timeout";TerminateProcess(child.process,91);WaitForSingleObject(child.process,1000);}
   else {uint code;GetExitCodeProcess(child.process,out code);r.exitCode=(int)code;r.state=code==0?"success":"failed";}
   if(Task.WaitAll(new Task[]{outTask,errTask},1000)){r.stdout=outTask.Result;r.stderr=errTask.Result;}
   else {r.state="pipe_timeout";}
  } catch(System.ComponentModel.Win32Exception e){r.state="start_failed";r.winerror=e.NativeErrorCode;}
    catch(Exception e){r.state=e.GetType().Name;}
  finally {
   if(child.process!=IntPtr.Zero){if(WaitForSingleObject(child.process,0)==258){TerminateProcess(child.process,91);WaitForSingleObject(child.process,1000);}CloseHandle(child.process);}
   if(child.thread!=IntPtr.Zero)CloseHandle(child.thread);
   foreach(IntPtr handle in new IntPtr[]{outRead,outWrite,errRead,errWrite})if(handle!=IntPtr.Zero)CloseHandle(handle);
   if(stdout!=null)stdout.Dispose();if(stderr!=null)stderr.Dispose();
   if(initialized)DeleteProcThreadAttributeList(attributes);
   if(attributes!=IntPtr.Zero)Marshal.FreeHGlobal(attributes);if(handleList!=IntPtr.Zero)Marshal.FreeHGlobal(handleList);if(environment!=IntPtr.Zero)Marshal.FreeHGlobal(environment);
   CloseHandle(target);
   r.elapsedMs=clock.ElapsedMilliseconds;
  }
  return r;
 }
 static string ReadBounded(StreamReader reader,int limit,ToolOutcome result) {
  StringBuilder text=new StringBuilder();char[] buffer=new char[2048];int count;
  while((count=reader.Read(buffer,0,buffer.Length))>0){int take=Math.Min(count,limit-text.Length);if(take>0)text.Append(buffer,0,take);if(take<count)result.truncated=true;}
  return text.ToString();
 }
 public static WaitResult Wait(uint tid,int timeoutMs) {
  WaitResult r=new WaitResult();r.tid=tid;Stopwatch clock=Stopwatch.StartNew();
  bool timedOut=false;
  using(ManualResetEvent ready=new ManualResetEvent(false)) {
   WctCallback callback=delegate(IntPtr session,IntPtr context,uint status,IntPtr count,IntPtr nodes,IntPtr cycle) {
    r.winerror=(int)status;r.cycle=cycle!=IntPtr.Zero && Marshal.ReadInt32(cycle)!=0;r.state=status==0?"success":"failed";
    if((status==0 || status==234 || status==565) && nodes!=IntPtr.Zero && count!=IntPtr.Zero)for(int i=0;i<Math.Min(Marshal.ReadInt32(count),16);i++) {
     IntPtr node=IntPtr.Add(nodes,i*280);int type=Marshal.ReadInt32(node,0);
     WaitNode row=new WaitNode {type=type,status=Marshal.ReadInt32(node,4)};
     if(type==8){row.pid=(uint)Marshal.ReadInt32(node,8);row.tid=(uint)Marshal.ReadInt32(node,12);row.waitTime=(uint)Marshal.ReadInt32(node,16);row.contextSwitches=(uint)Marshal.ReadInt32(node,20);}
     r.nodes.Add(row); // Do not export synchronization-object names.
    }
    ready.Set();
   };
   IntPtr handle=OpenThreadWaitChainSession(1,callback);
   if(handle==IntPtr.Zero){r.state="open_failed";r.winerror=Marshal.GetLastWin32Error();return r;}
   IntPtr countBuffer=Marshal.AllocHGlobal(4),cycleBuffer=Marshal.AllocHGlobal(4),nodeBuffer=Marshal.AllocHGlobal(16*280);
   Marshal.WriteInt32(countBuffer,16);Marshal.WriteInt32(cycleBuffer,0);
   try {
    bool ok=GetThreadWaitChain(handle,IntPtr.Zero,7,tid,countBuffer,nodeBuffer,cycleBuffer);
    int code=Marshal.GetLastWin32Error();
    if(!ok && code!=997){r.state="failed";r.winerror=code;}
    else if(!ready.WaitOne(timeoutMs)){timedOut=true;}
   } finally {CloseThreadWaitChainSession(handle);GC.KeepAlive(callback);Marshal.FreeHGlobal(countBuffer);Marshal.FreeHGlobal(cycleBuffer);Marshal.FreeHGlobal(nodeBuffer);if(timedOut)r.state="timeout";r.elapsedMs=clock.ElapsedMilliseconds;}
  }
  return r;
 }
}
