; Windows installer for the PyInstaller build in dist\pdfchat.
;   iscc /DAppVersion=0.1.0 packaging\windows\pdfchat.iss
; Installs per user by default (no admin prompt) and offers "Open with" for PDF files.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6F2C1E7B-3D4A-4B8E-9C5D-2A1F0E7B8C93}
AppName=PDF Chat
AppVersion={#AppVersion}
AppPublisher=Srinjoy Ghosh
AppPublisherURL=https://github.com/GhoshSrinjoy/Llama3_pdf_chat
AppSupportURL=https://github.com/GhoshSrinjoy/Llama3_pdf_chat/issues
DefaultDirName={autopf}\PDF Chat
DefaultGroupName=PDF Chat
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\..\LICENSE
SetupIconFile=..\icons\pdfchat.ico
UninstallDisplayIcon={app}\pdfchat.exe
OutputDir=..\..\release
OutputBaseFilename=PDF-Chat-windows-x64-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ChangesAssociations=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "..\..\dist\pdfchat\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\PDF Chat"; Filename: "{app}\pdfchat.exe"
Name: "{autodesktop}\PDF Chat"; Filename: "{app}\pdfchat.exe"; Tasks: desktopicon

[Registry]
; Appear in "Open with" for PDFs without taking over the user's default viewer.
Root: HKA; Subkey: "Software\Classes\PDFChat.Document"; ValueType: string; ValueName: ""; ValueData: "PDF Document"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\PDFChat.Document\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\pdfchat.exe,0"
Root: HKA; Subkey: "Software\Classes\PDFChat.Document\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\pdfchat.exe"" ""%1"""
Root: HKA; Subkey: "Software\Classes\.pdf\OpenWithProgids"; ValueType: string; ValueName: "PDFChat.Document"; ValueData: ""; Flags: uninsdeletevalue

[Run]
Filename: "{app}\pdfchat.exe"; Description: "{cm:LaunchProgram,PDF Chat}"; Flags: nowait postinstall skipifsilent
