# CCS background price alerts on Android (Termux + Debian)

The monitor is read-only. It polls only stocks with enabled batch plans and confirmed positive equity quantities, about once per minute during continuous NSE trading. It uses the fixed first-batch average and the existing confirmed-fill ladder; it does not place orders. Missing prices do not create alerts. It shares FYERS request-start pacing with the dashboard. FYERS tokens are held only in worker memory and expire at the existing daily boundary.

## One-time Android setup

Install the Termux:API Android companion from the **same installation source/signing family** as your existing Termux. Do not uninstall Termux just to switch sources: that can destroy your Debian data. Grant notification permission to the relevant apps. In **native Termux**, not Debian:

```sh
pkg install -y termux-api python
timeout 15 termux-notification --title "CCS Terminal" --content "Android notification test"
```

Only proceed once the notification actually appears on the phone. On older proot-distro installations, the default Debian root filesystem is:

```sh
ROOTFS="$PREFIX/var/lib/proot-distro/installed-rootfs/debian"
test -f "$ROOTFS/root/CCS/scripts/ccs_termux_notifications.py"
```

If that check fails, locate the actual Debian root filesystem and CCS checkout; do not create a second installation. The default ledger path is /root/CCSTerminal/positions.sqlite3 inside Debian. If CCS_DATA_DIR is customized, use its corresponding native path.

```sh
termux-wake-lock
nohup python -u "$ROOTFS/root/CCS/scripts/ccs_termux_notifications.py" \
  --db "$ROOTFS/root/CCSTerminal/positions.sqlite3" \
  >> "$HOME/ccs-notifications.log" 2>&1 < /dev/null &
```

The bridge runs in the **native** Termux environment because Android IPC commands may not work from Debian. It accesses only the local position ledger and queued alerts, not broker or Gmail credentials. A file lock prevents duplicate bridges. The queue records successful API command delivery, not proof that Android displayed the notification. Expired alerts are retained in CCS but not delivered late.

## Start daily monitoring

1. Open CCS, authorize FYERS as usual, and configure Current Positions → Batch alerts for each desired stock.
2. Enable Send Android notifications via native Termux bridge.
3. Select Start background monitoring. Refresh monitor status to confirm the worker is running.
4. You may close the browser tab; keep the Debian/Termux processes running. Allow background activity in Android battery settings where appropriate. The wake lock increases battery use. Android may still terminate processes; force-stop, reboot, loss of network or an expired FYERS session can interrupt notifications.
5. Reauthorize FYERS and restart the monitor after token expiry. Gmail merge approval remains a separate interactive process.

For a separate Debian terminal session, the following optional command unlocks the existing encrypted FYERS vault interactively (never put the passphrase in a command):

```sh
cd /root/CCS
.venv/bin/python -m dhan_visual.position_alert_service run
```

The separate terminal can remain running with the browser or UI closed. Do not launch both monitoring modes; a shared lock prevents duplicate workers. Status and graceful stop from Debian:

```sh
cd /root/CCS
.venv/bin/python -m dhan_visual.position_alert_service status
.venv/bin/python -m dhan_visual.position_alert_service stop
```

Stop the Android bridge from native Termux:

```sh
ROOTFS="$PREFIX/var/lib/proot-distro/installed-rootfs/debian"
python "$ROOTFS/root/CCS/scripts/ccs_termux_notifications.py" \
  --db "$ROOTFS/root/CCSTerminal/positions.sqlite3" --stop
termux-wake-unlock
```

## Scope and validation

No trade placement, no automatic FYERS credential renewal, no automatic Gmail merge. Alerts are advisory only, and reduction alerts warn about short-call coverage. Android native notification delivery, process survival under the installed proot/Android version, battery settings, and live FYERS checks must be verified on the actual device. The browser fallback price checker will yield to the background worker. The separate native bridge is needed for notification bar delivery even if the browser is closed.
