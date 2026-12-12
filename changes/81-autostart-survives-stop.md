# Autostart survives STOP.bat

Package version `0.23.1`.

## Fixed

- After a Windows reboot, Imperium did not start on its own. `STOP.bat` (and
  `SETUP.bat`, which calls it) disabled the `Imperium_Router` task for good,
  and nothing turned it back on. `STOP.bat` now writes a `paused` marker
  instead. The supervisor stops for this session, and the next sign-in, boot,
  or `START.bat` starts Imperium again.
- `START.bat` turns autostart back on when it is installed for its folder,
  also when the router is already running.

## Added

- `scripts/imperium_autostart.ps1`, the Task Scheduler launcher, is now in the
  repository and in the Windows bundle. It was only on one machine before.

## Changed

- `-Action off` is the only way to keep autostart off across reboots.
  Uninstall turns off the task of the folder it removes.
