' Agent Mini UI - silent launcher (no console window) + opens the browser
' If the server is already listening on 8765, just open the browser.
' Otherwise start pythonw hidden, wait for the port, then open the browser.
Option Explicit

Dim sh, fso, base, logDir, pyw, cmd, i, ok, noBrowser

Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)

logDir = base & "\logs"
If Not fso.FolderExists(logDir) Then fso.CreateFolder(logDir)

noBrowser = False
For i = 0 To WScript.Arguments.Count - 1
  If LCase(WScript.Arguments(i)) = "--no-browser" Then noBrowser = True
Next

Function PortOpen()
  Dim rc
  rc = sh.Run("cmd /c netstat -an | findstr /C:"":8765 "" | findstr /C:""LISTENING"" >nul 2>&1", 0, True)
  PortOpen = (rc = 0)
End Function

If PortOpen() Then
  If Not noBrowser Then sh.Run "http://127.0.0.1:8765/", 1, False
  WScript.Quit 0
End If

pyw = "C:\Py310\pythonw.exe"
If Not fso.FileExists(pyw) Then pyw = "C:\Program Files\Python313\pythonw.exe"
If Not fso.FileExists(pyw) Then pyw = "pythonw"

cmd = "cmd /c cd /d """ & base & """ && """ & pyw & """ server.py --lan >> """ & logDir & "\server.log"" 2>&1"
sh.Run cmd, 0, False

ok = False
For i = 1 To 40
  WScript.Sleep 400
  If PortOpen() Then
    ok = True
    Exit For
  End If
Next

If ok Then
  If Not noBrowser Then sh.Run "http://127.0.0.1:8765/", 1, False
Else
  MsgBox "Agent Mini failed to start." & vbCrLf & vbCrLf & _
         "Log: " & logDir & "\server.log" & vbCrLf & _
         "Port 8765 may be in use, or Python raised an error.", 48, "Agent Mini"
End If