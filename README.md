# rackscreen

Turn an old Nextion or TJC serial touchscreen, such as one from a retired MMDVM hotspot, into a live status panel for a home server rack.

**No flashing.** The screen keeps whatever layout is already on it. A small Python service draws everything over the serial link, so you don't need the Nextion editor (or the Chinese one for TJC panels).

![Code rain screensaver](docs/rain.gif)

![Dashboard pages](docs/pages.png)

*Both images come from a simulator, with made-up values.*

## What it shows

1. **Overview:** both hosts, the Pi and the internet, plus UPS, last backup and CPU
2. **UPS:** charge, runtime, load, and an estimated shutdown countdown on battery
3. **Servers:** CPU, RAM, disk, temperature and uptime
4. **Pi-hole:** blocking status, queries, CPU, RAM and temperature
5. **Backups:** last good run, and anything that failed

Press to change page. The background turns red for a power cut, a failed or old backup, or a host going offline.

After a minute it switches to falling green code. It only does that while every reading is healthy, so **rain means all is well**, and trouble brings the dashboard back by itself. Hold for two seconds and let go to start the rain straight away.

## What you need

- A 400x240 Nextion or TJC screen. Tested on a TJC4024T032_011R, the Chinese-market version of the NX4024T032. Other sizes need the layout changing.
- A USB to TTL serial adapter with a 5V pin. Tested with an FT232.
- Two Proxmox VE hosts, Proxmox Backup Server, and a UPS on [NUT](https://networkupstools.org/)
- Optional: Pi-hole v6
- Python 3.11 or newer on the machine it's plugged into (Proxmox VE 8 and 9 have this). Nothing else to install.

It uses font 0 from the layout already on the screen, so that layout must contain at least one font. The spacing suits a font 16 pixels wide.

## Wiring

| Screen | Adapter |
|--------|---------|
| +5V    | 5V      |
| GND    | GND     |
| RX     | TX      |
| TX     | RX      |

Check the voltages before connecting. Never connect the screen to a true RS232 port: its higher voltages can damage it. If the screen lights up but the dashboard never appears, swap TX and RX.

## Install

**1. Create read-only tokens**

On each Proxmox VE host:

```bash
pveum user add monitor@pve
pveum acl modify / --users monitor@pve --roles PVEAuditor
pveum user token add monitor@pve rackscreen --privsep 0
```

On Proxmox Backup Server:

```bash
proxmox-backup-manager user create monitor@pbs
proxmox-backup-manager acl update / Audit --auth-id monitor@pbs
proxmox-backup-manager user generate-token monitor@pbs rackscreen
proxmox-backup-manager acl update / Audit --auth-id 'monitor@pbs!rackscreen'
```

**2. Install and configure**, as root on the machine with the screen:

```bash
git clone https://github.com/demiswc/rackscreen.git
cd rackscreen
bash install.sh
nano /etc/rackscreen.toml
bash install.sh
```

Get each certificate fingerprint for the config with:

```bash
python3 rackscreen.py --fingerprint HOST 8006   # 8007 for Backup Server
```

**3. Optional: temperature from the other host.** Proxmox's API doesn't report it, so there's a tiny helper that answers one IP address only. On that other host:

```bash
bash helper/install.sh IP-OF-THE-MACHINE-WITH-THE-SCREEN
```

If that host runs a firewall, allow the port (9177 by default).

## If something's wrong

```bash
python3 /usr/local/lib/rackscreen.py --check     # test every source
journalctl -u rackscreen -n 20 --no-pager        # see what the service says
```

- **Old layout showing:** the screen has power but nothing is talking to it. It shows briefly at power-up, which is normal.
- **Clock not ticking:** don't trust the numbers. The service has stopped.
- **"certificate changed":** the host has a new certificate. Check that's expected, then update its fingerprint.
- **UPS has no data:** NUT must accept connections from this machine.

## Security

- It only ever reads. The Proxmox tokens are auditor-only, and certificates are checked against the fingerprints you saved before a token is sent.
- Pi-hole renews its own certificate every few weeks, so that one isn't checked. Its app password isn't strictly read-only either: it could pause blocking.
- `/etc/rackscreen.toml` holds your tokens. Keep it at `chmod 600`, and never commit it.
- The shutdown countdown is only an estimate. NUT does the real shutdown.

## Credits

Built in an afternoon by Demis Cunningham (2M0DDX) with Claude.

## Licence

[MIT](LICENSE)
