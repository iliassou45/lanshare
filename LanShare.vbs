' LanShare launcher: starts LanShare with no console window.
' To see output or errors, run LanShare.bat instead, or read LanShare\lanshare.log.
' -3 makes the py launcher use the installed Python instead of following the
' script's python3 line, which can land on the Microsoft Store alias (a console app).
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
script = fso.GetParentFolderName(WScript.ScriptFullName) & "\LanShare\lanshare.py"
args = """" & script & """"
On Error Resume Next
sh.Run "pyw -3 " & args, 0, False
If Err.Number <> 0 Then
  Err.Clear
  sh.Run "pythonw " & args, 0, False
End If
If Err.Number <> 0 Then
  MsgBox "Python is not installed. Get it from https://www.python.org/downloads/ and tick ""Add python.exe to PATH"".", 16, "LanShare"
End If
