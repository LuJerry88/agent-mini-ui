' Agent Mini UI - 停止服务（静默，无提示窗口）
Option Explicit
Dim sh, ex, out, line, parts, pid
Set sh = CreateObject("WScript.Shell")
Set ex = sh.Exec("cmd /c netstat -ano -p tcp")
out = ex.StdOut.ReadAll()
For Each line In Split(out, vbCrLf)
  If InStr(line, ":8765") > 0 And InStr(UCase(line), "LISTENING") > 0 Then
    parts = Split(Trim(line), " ")
    pid = parts(UBound(parts))
    sh.Run "cmd /c taskkill /PID " & pid & " /T /F", 0, True
    Exit For
  End If
Next