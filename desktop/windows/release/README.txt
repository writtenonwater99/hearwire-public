Hearwire Tray for Windows

This launcher uses an existing editable Windows Hearwire installation
that includes the updated tray app. The package installs a Start Menu shortcut
for the current user. It needs no administrator account and starts no service.

1. Extract the ZIP.
2. Open PowerShell in the extracted folder and run

   powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\Install.ps1 -HearwireRoot "C:\path\to\hearwire"

3. Open Hearwire Tray from Start. Choose local Hearwire or pair it with your hub.
   On the hub, run this in a private terminal and substitute your Windows relay ID.

   hearwire hub pair --name "Windows tray" --form laptop --device YOUR_RELAY_ID --show-token

4. Paste the printed link into the tray and review the destination before connecting.
   Public hosts and unfamiliar Tailnet DNS names require a second confirmation.

The installer stops if the checkout, the launcher folder, the tray profile or the
Start Menu shortcut is reached through a link, or if another account can change the
checkout. Pass the checkout's own folder, not a link to it. The launcher folder and
%LOCALAPPDATA%\Hearwire receive the same private permissions that install.ps1 sets.

A pairing saved by a tray from before 22 November 2026 does not record its hub
address. The tray connects nowhere until you review that address once and choose
Keep earlier pairing. The token is then bound to that address, so you do not need to
pair again. If the address is wrong, pair again instead.

To remove the launcher, quit the tray and run

   powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "$env:LOCALAPPDATA\Programs\Hearwire Tray\Uninstall.ps1"

Add -ForgetConnection to delete the saved URL, token and tray preferences.
To revoke that credential on the hub, run hearwire hub revoke "Windows tray"
in the hub terminal. Revocation leaves the relay speaker registered.

SHA256SUMS.txt contains the ZIP's SHA-256 hash. This is an unsigned test package
for use with an existing Hearwire installation. If Windows marks the ZIP as a
download, verify its SHA-256 against the list before unblocking that ZIP and
extracting. Your Windows and organization policies still apply.
