' Launches HarnessMesh Electron desktop directly from repo (.venv + desktop/)
' without opening a console window and without needing PyInstaller/NSIS builds.
Dim fso, scriptDir, repoDir, electronExe, desktopDir, sh
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
repoDir = fso.GetParentFolderName(scriptDir)
electronExe = repoDir & "\desktop\node_modules\electron\dist\electron.exe"
desktopDir = repoDir & "\desktop"

If Not fso.FileExists(electronExe) Then
    MsgBox "Electron binary not found at:" & vbCrLf & electronExe & vbCrLf & "Run 'npm install' in desktop/ first.", vbCritical, "HarnessMesh Dev"
    WScript.Quit 1
End If

Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = desktopDir
sh.Run """" & electronExe & """ """ & desktopDir & """", 0, False
