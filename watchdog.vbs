' Unified gateway watchdog loop. ASCII only (WSH reads ANSI).
' Every 60s: check http://127.0.0.1:3900/health.
' If it fails twice in a row (20s apart), relaunch start_gateway.vbs.
Option Explicit
Dim sh, fso, dirPath, healthy, lastFail, http
dirPath = "C:\Users\Administrator.DESKTOP-78D2CT4\Documents\deepseek-harness\default-workspace\unified_gateway"
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

Sub LogLine(msg)
  On Error Resume Next
  Dim f
  Set f = fso.OpenTextFile(dirPath & "\watchdog.log", 8, True)
  f.WriteLine "[" & Now & "] " & msg
  f.Close
  On Error GoTo 0
End Sub

Function CheckHealth
  CheckHealth = False
  On Error Resume Next
  Set http = CreateObject("MSXML2.XMLHTTP")
  http.Open "GET", "http://127.0.0.1:3900/health?t=" & Timer, False
  http.Send
  If Err.Number = 0 Then
    If http.status = 200 Then CheckHealth = True
  End If
  Err.Clear
  On Error GoTo 0
End Function

LogLine "watchdog started"
Do
  healthy = CheckHealth
  If healthy Then
    lastFail = 0
  Else
    If lastFail = 0 Then
      lastFail = 1
      LogLine "health check #1 failed, recheck in 20s"
      WScript.Sleep 20000
      If CheckHealth Then
        LogLine "health recovered on recheck (bat loop was mid-restart)"
        lastFail = 0
      Else
        LogLine "health check #2 failed, relaunching gateway"
        sh.Run """" & dirPath & "\start_gateway.vbs""", 0, False
      End If
    Else
      lastFail = 0
    End If
  End If
  WScript.Sleep 60000
Loop
