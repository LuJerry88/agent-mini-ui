' Agent Mini UI watchdog - starts the server HIDDEN if port 8765 is not listening.
' Runs from Task Scheduler every minute. No console window is shown.
Option Explicit
Dim sh, fso, base, ex, out, line, running, logDir, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)

running = False
Set ex = sh.Exec("cmd /c netstat -ano -p tcp")
out = ex.StdOut.ReadAll()
For Each line In Split(out, vbCrLf)
  If InStr(line, ":8765") > 0 And InStr(UCase(line), "LISTENING") > 0 Then
    running = True
    Exit For
  End If
Next

If Not running Then
  logDir = base & "\logs"
  If Not fso.FolderExists(logDir) Then fso.CreateFolder(logDir)
  cmd = "cmd /c cd /d """ & base & """ && start.bat >> """ & logDir & "\server.log"" 2>&1"
  sh.Run cmd, 0, False
End If