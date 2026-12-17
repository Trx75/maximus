; Maximus - the installer for the portable release.
;
; Built by scripts\make-installer.ps1, which passes six defines:
;   /DSTAGE=<the staged directory, dist\portable\Maximus>
;   /DVERSION=<the version from app\src-tauri\tauri.conf.json>
;   /DOUTFILE=<where the setup exe goes, dist\installer\...>
;   /DESTIMATED_KB=<the staged size in KB, for Add/Remove Programs>
;   /DICON=<absolute path to app\src-tauri\icons\icon.ico>
;   /DLICENSE=<absolute path to the tree's LICENSE file>
;
; The payload is the staged directory, verbatim. That is the whole design decision, and it is
; the reason this script exists instead of `npm run tauri -- build --config
; src-tauri\tauri.bundle.json`: Tauri's own NSIS target packages `dist\sidecar-dir\maximus-backend`
; and recompiles the shell, so its payload is not the bytes `scripts\portable-probe.mjs` measured
; against, and it carries no `tools\`, no `readme.txt` and no `start.ps1`. Here the payload
; is the directory the probe measured, so "the installer works" and "the bundle works" are the
; same claim about the same bytes.
;
; Scope: per-user, no elevation. `RequestExecutionLevel user` and the default under
; `$LOCALAPPDATA\Programs` mean the installer never asks for admin and never writes to
; Program Files or HKLM. That matches what the application already is: it writes its data under
; `%LOCALAPPDATA%\Maximus` and needs no machine-wide anything.
;
; What this installer deliberately does NOT do:
;   - It does not check the machine. `start.ps1` does that, one line per check, and it is the
;     shipped checker the probe already measures. An installer that duplicated those checks would
;     be a second checker to keep in sync and to get wrong.
;   - It does not show a third-party licence page. The tree's own terms (MIT, ADR-103) are shown
;     as the licence page below, read from the tree's `LICENSE`; the third-party texts travel in
;     `THIRD-PARTY-NOTICES.md` inside the payload, where the bundle already carries them. A page
;     of 295 embedded texts is not something to scroll through on the way to installing.
;   - It does not touch the data directory. Uninstall removes `$INSTDIR` and nothing else;
;     `%LOCALAPPDATA%\Maximus` - the conversations, the store, `config.toml`, the log - is left
;     exactly where it is, and the uninstaller says so out loud rather than leaving a stranger to
;     wonder.

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"

!define PRODUCT_NAME    "Maximus"
!define PRODUCT_ID      "dev.maximus.desktop"      ; the identifier in tauri.conf.json
!define ARP_KEY         "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT_ID}"

; Set by the guard below when the program is running; both sections read it. See the comment on
; MAXIMUS_REFUSE_IF_RUNNING for why this is a variable and not an Abort.
Var REFUSED

Name "${PRODUCT_NAME} ${VERSION}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\${PRODUCT_NAME}"
InstallDirRegKey HKCU "${ARP_KEY}" "InstallLocation"
RequestExecutionLevel user
AllowRootDirInstall false
SetCompressor /SOLID lzma

; The window's own icon file, passed in rather than copied here, so there is one icon in the tree.
!define MUI_ICON   "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Install ${PRODUCT_NAME} ${VERSION}"
!define MUI_WELCOMEPAGE_TEXT "This installs the portable build of ${PRODUCT_NAME} - the same directory `scripts\package.ps1` staged and `scripts\portable-probe.mjs` measured, file for file.$\r$\n$\r$\nIt installs under your own user account: no administrator rights, nothing in Program Files, nothing machine-wide.$\r$\n$\r$\nYour data is not stored with the program. It lives in %LOCALAPPDATA%\Maximus, and uninstalling leaves it alone."
!define MUI_DIRECTORYPAGE_TEXT_TOP "Where to put the program. Your data does not go here - it lives in %LOCALAPPDATA%\Maximus."
!define MUI_FINISHPAGE_RUN "$INSTDIR\maximus.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Start ${PRODUCT_NAME}"
!define MUI_FINISHPAGE_TEXT "Start it from the Start Menu, or run start.ps1 in this folder to have it check the machine first - it prints one line per check and says what is missing."

!insertmacro MUI_PAGE_WELCOME
; The tree's own terms, since ADR-103. Before it there was nothing to show and this slot was
; deliberately empty (the old comment here said so); now the file exists, the path is passed in
; by make-installer.ps1 and guarded there, and a silent run skips the page the way MUI handles
; every page under /S.
!insertmacro MUI_PAGE_LICENSE "${LICENSE}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

; File metadata. LegalCopyright used to be absent on purpose - the tree declared no licence, and
; an installer should not invent one; makensis warned about the missing key every build, and the
; warning was the honest state of the repository rather than something to silence. ADR-103 made
; the tree state MIT, so the key now carries it and the warning is gone - which is the point:
; the warning's absence is now a fact about the tree, not a silenced complaint.
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=1033 "ProductName"     "${PRODUCT_NAME}"
VIAddVersionKey /LANG=1033 "ProductVersion"  "${VERSION}"
VIAddVersionKey /LANG=1033 "FileVersion"     "${VERSION}"
VIAddVersionKey /LANG=1033 "FileDescription" "${PRODUCT_NAME} installer"
VIAddVersionKey /LANG=1033 "LegalCopyright"  "Copyright (c) 2026 trx75 - MIT licensed, see LICENSE"

; Is the program in this folder currently running? The test is an attempt to open its executable
; for writing: Windows maps a loaded image without FILE_SHARE_WRITE, so the open fails with a
; sharing violation (error 32) while the process is up and succeeds once it is down. No plugin, no
; process listing, no race with a `tasklist` snapshot.
;
; A rename is NOT that test, and the first version of this file used one. The reasoning was that
; Windows refuses to touch a loaded image; it does not - image files are opened with share-delete,
; so a rename of a running exe succeeds. Measured on 2026-10-23: the uninstaller ran against a
; live copy, the guard reported nothing, and `RMDir /r` deleted 1041 of the 1082 files under a
; running program. The lockprobe in scripts\lockprobe.nsi prints both tests side by side.
;
; Stock NSIS does not hand back the error code, so the discriminator is a pair of opens rather than
; a number: a read-only open is the control. If even that fails, the trouble is permissions or the
; path, and "it is running" would be a lie to put in a dialog box - so the guard says nothing and
; lets the operation that follows answer for itself. Read opens, write does not: the image is
; mapped, and that is the case this guard is for.
;
; The guard sets $REFUSED and the sections skip their work, rather than calling Abort, so that the
; error level can stand. What that buys, measured on 2026-10-23 with a two-section probe
; (SetErrorLevel in the install section, SetErrorLevel in the uninstall section):
;
;   setup /S          -> exit 3      the setup does report the level
;   uninstaller /S    -> exit 0      the uninstaller never does, whatever the script sets
;
; So a refused *install* is visible to a script as exit 3, and a refused *uninstall* is not visible
; in the exit code at all - that is NSIS's own behaviour, not something this script can fix. For a
; silent uninstall the only signal is the one that matters anyway: the directory is still there.
; `SetErrorLevel` immediately before `Abort` returned 0 even in the setup, which is why the work is
; skipped instead of aborted.
; The exe to probe is a macro parameter, ${TARGET}, and each section inserts this twice: once for
; the shell and once for the sidecar. The 2026-10-23 measured disaster was `RMDir /r` deleting 1041
; of 1082 files *under a running program*, and this release's running program is two processes -
; the shell and the PyInstaller backend - with the backend's image mapped the same share-less way
; the shell's is. Probing only maximus.exe would let an uninstall take the payload apart under a
; still-live backend, which is exactly the failure the guard was written for. And $REFUSED is
; zeroed in the *sections*, not inside the macro: a macro that zeroed it would undo the first
; target's refusal the moment the second target was inserted after it, leaving a half-refused
; section that runs anyway.
!macro MAXIMUS_REFUSE_IF_RUNNING WHO TARGET
  ${If} ${FileExists} "${TARGET}"
    ClearErrors
    FileOpen $9 "${TARGET}" r
    ${If} ${Errors}
      DetailPrint "${WHO}: cannot read ${TARGET} - not treated as a running process."
    ${Else}
      FileClose $9
      ClearErrors
      FileOpen $9 "${TARGET}" a
      ${If} ${Errors}
        ; The append-open fails for two reasons, and they need different sentences. A loaded image
        ; is mapped without FILE_SHARE_WRITE, so a running program fails here - measured, and the
        ; reason this guard exists. A file the person marked read-only fails it exactly the same
        ; way: scripts\lockprobe.nsi, 2026-10-26, on a read-only copy with nothing running printed
        ; "readonly fileopen(a): FAILED". Blaming the process either way told someone holding a
        ; read-only file that a program was up when none was.
        ;
        ; The attribute comes from the same WinAPI the shell uses; `FileGetAttrib` is not an NSIS
        ; instruction (makensis 3.10 answered "Invalid command"), and the capture is `i.r8` after
        ; the parenthesis, not inside it. The run is still refused when the bit is set, and that is
        ; a deliberate choice rather than an oversight: a file can be read-only *and* running, NSIS
        ; deletes a read-only file happily (same probe: "readonly delete: SUCCEEDED"), so nothing
        ; downstream would stop an uninstall from taking the payload apart under a live program -
        ; the failure this guard was written to prevent. A false refusal costs one attribute click;
        ; that does not.
        System::Call 'kernel32::GetFileAttributesW(w "${TARGET}") i.r8'
        IntOp $7 $8 & 1
        ; A silent run gets a log line, not a dialog: a MessageBox in a `/S` uninstall would sit
        ; there waiting for a hand that the caller says does not exist.
        ${If} $7 == 1
          ${If} ${Silent}
            DetailPrint "${WHO} refused: ${TARGET} is marked read-only and cannot be written. Clear that attribute, or close ${PRODUCT_NAME} if it is running, and try again."
          ${Else}
            MessageBox MB_OK|MB_ICONSTOP "${WHO} cannot continue:$\n${TARGET} is marked read-only.$\n$\nClear the read-only attribute - or close ${PRODUCT_NAME} if it is running - and try again."
          ${EndIf}
        ${Else}
          ${If} ${Silent}
            DetailPrint "${WHO} refused: ${PRODUCT_NAME} is running from $INSTDIR."
          ${Else}
            MessageBox MB_OK|MB_ICONSTOP "${WHO} cannot continue: ${PRODUCT_NAME} is running from$\n$INSTDIR.$\n$\nClose its window and try again."
          ${EndIf}
        ${EndIf}
        StrCpy $REFUSED 1
        SetErrorLevel 3
      ${Else}
        FileClose $9
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

Section "The program"
  ; Zeroed here rather than in the macro - the second insert below must not undo a refusal the
  ; first one raised.
  StrCpy $REFUSED 0
  !insertmacro MAXIMUS_REFUSE_IF_RUNNING "The installer" "$INSTDIR\maximus.exe"
  !insertmacro MAXIMUS_REFUSE_IF_RUNNING "The installer" "$INSTDIR\maximus-backend\maximus-backend.exe"
  ${If} $REFUSED == 0
    SetOutPath "$INSTDIR"
    ; The staged directory, recursively, with its own structure. Nothing is filtered: the payload
    ; is what the probe measured, and a filter here would be a second opinion about what belongs
    ; in a release, which is `package.ps1`'s job and already made.
    File /r "${STAGE}\*.*"

    CreateDirectory "$SMPROGRAMS\${PRODUCT_NAME}"
    CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME}.lnk" "$INSTDIR\maximus.exe" "" "$INSTDIR\maximus.exe" 0
    ; The shipped checker, reachable without a terminal. -CheckOnly examines and changes nothing.
    CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\Check the install.lnk" "$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" `-NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\start.ps1" -CheckOnly` "$INSTDIR\maximus.exe" 0
    CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\Uninstall ${PRODUCT_NAME}.lnk" "$INSTDIR\Uninstall ${PRODUCT_NAME}.exe"

    WriteUninstaller "$INSTDIR\Uninstall ${PRODUCT_NAME}.exe"
    WriteRegStr   HKCU "${ARP_KEY}" "DisplayName"     "${PRODUCT_NAME}"
    WriteRegStr   HKCU "${ARP_KEY}" "DisplayVersion"  "${VERSION}"
    WriteRegStr   HKCU "${ARP_KEY}" "DisplayIcon"     "$INSTDIR\maximus.exe"
    WriteRegStr   HKCU "${ARP_KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr   HKCU "${ARP_KEY}" "UninstallString" `"$INSTDIR\Uninstall ${PRODUCT_NAME}.exe"`
    WriteRegStr   HKCU "${ARP_KEY}" "QuietUninstallString" `"$INSTDIR\Uninstall ${PRODUCT_NAME}.exe" /S`
    WriteRegDWORD HKCU "${ARP_KEY}" "NoModify" 1
    WriteRegDWORD HKCU "${ARP_KEY}" "NoRepair" 1
    WriteRegDWORD HKCU "${ARP_KEY}" "EstimatedSize" ${ESTIMATED_KB}
  ${EndIf}
SectionEnd

Section "Uninstall"
  StrCpy $REFUSED 0
  !insertmacro MAXIMUS_REFUSE_IF_RUNNING "Uninstall" "$INSTDIR\maximus.exe"
  ; The 1041-of-1082 measured deletion was of a *running* program, and a live shell with its
  ; backend already exited is one insert away from a live backend with its shell exited - the
  ; sidecar has to answer for itself too, or `RMDir /r` again deletes under a mapped image.
  !insertmacro MAXIMUS_REFUSE_IF_RUNNING "Uninstall" "$INSTDIR\maximus-backend\maximus-backend.exe"
  ${If} $REFUSED == 0
    Delete "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME}.lnk"
    Delete "$SMPROGRAMS\${PRODUCT_NAME}\Check the install.lnk"
    Delete "$SMPROGRAMS\${PRODUCT_NAME}\Uninstall ${PRODUCT_NAME}.lnk"
    RMDir "$SMPROGRAMS\${PRODUCT_NAME}"

    ; The program's own directory, and only that. The data directory is elsewhere by design
    ; (%LOCALAPPDATA%\Maximus, or wherever MAXIMUS_DATA_DIR pointed), so removing $INSTDIR cannot
    ; reach a conversation, a memory note or a key. Measured: 9 files / 404,655 bytes in
    ; %LOCALAPPDATA%\Maximus before the uninstall and the same 9 files and the same byte count
    ; after it, with the application stopped so nothing else could be blamed for a change.
    RMDir /r "$INSTDIR"
    DeleteRegKey HKCU "${ARP_KEY}"

    ; The same rule as the guard above: a silent run has nobody to click OK, so an unconditional
    ; dialog here is a hang. Measured - the first build's `/S` uninstall removed the tree, deleted
    ; the registry entry, then sat on this dialog until it was killed; the caller's `-Wait` never
    ; returned.
    ${If} ${Silent}
      DetailPrint "${PRODUCT_NAME} was removed from $INSTDIR. Your data was left alone: %LOCALAPPDATA%\Maximus still holds the conversations, the store, config.toml and the log."
    ${Else}
      MessageBox MB_OK|MB_ICONINFORMATION "${PRODUCT_NAME} was removed from $INSTDIR.$\n$\nYour data was left alone: %LOCALAPPDATA%\Maximus still holds the conversations, the store, config.toml and the log. Delete that folder yourself if you meant to erase them too."
    ${EndIf}
  ${EndIf}
SectionEnd
