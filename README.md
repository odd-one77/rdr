# RDR: Radio Distribution Room

Sign-out / sign-in and warehousing for comms devices at live events: Bolero
beltpacks, radios, RSMs, headsets, earpieces and anything else with an SI
barcode. Runs on a Windows 11 box or in a Debian container, stores everything
locally in SQLite, and is used from browsers on the LAN (kiosk PC,
customer-facing mirror screen, phones).

## Install (Windows, one click)

1. Download **RDR-Setup-&lt;version&gt;.exe** from the latest
   [GitHub release](https://github.com/odd-one77/rdr/releases/latest).
2. Run it. No admin rights needed: it installs to `%LOCALAPPDATA%\RDR` with its
   own embedded Python, adds Start Menu and Desktop shortcuts, and starts RDR
   as a tray application: no window, just an icon in the hidden icons area.
   Left-click the icon for Settings; right-click for kiosk, mirror, restart
   and quit. "RDR (console window)" in the Start Menu runs it with a visible
   log instead.
3. The browser opens on `http://localhost:8080`. Go to **Admin**, set the
   admin password, then **Event** to name the event, upload the logo and add
   sites and technician usernames.

Windows Firewall asks once whether to allow Python on the network; say yes so
phones and the mirror screen can reach it. Other machines on the LAN use
`http://<pc-ip>:8080`; the address is shown in Admin under Settings, on the Server tab.

Upgrading: in Admin open Settings, Updates tab, and press **Update and restart**. It downloads the newest
release and swaps the app code in place. No GitHub account or token is needed.
Re-running a newer setup exe over the top also works and keeps `data/`.

## Install (Debian container)

For a Debian 12 or 13 container (a Proxmox LXC), a VM or a PC. The container
needs a LAN address the kiosk, mirror and phones can reach.

1. In the container, as root, pull the latest release from GitHub and install it:

   ```
   apt-get update && apt-get install -y curl
   curl -fsSL https://raw.githubusercontent.com/odd-one77/rdr/main/installer/get_debian.sh | bash
   ```

2. Open the address it prints (`http://<container-ip>:8080`), go to **Admin**
   and set the admin password.

Running the same command again upgrades to the latest release. For one named
release end the command with `| bash -s 0.9.12`.

The service is capped at 2 GB of memory (systemd restarts it within seconds if
it ever reaches that). For a different cap put `RDR_MEMORY_MAX=3G` (or `1536M`,
or `infinity` for none) before `bash` in the command.

Without GitHub access from the container, download
**rdr-debian-&lt;version&gt;.tar.gz** from the latest
[GitHub release](https://github.com/odd-one77/rdr/releases/latest), copy it in
(from a Proxmox host: `pct push <id> rdr-debian-0.9.12.tar.gz /root/rdr-debian-0.9.12.tar.gz`)
and run:

```
tar -xzf rdr-debian-0.9.12.tar.gz
bash rdr-debian-0.9.12/installer/install_debian.sh
```

The installer adds `python3`, `python3-venv` and `ffmpeg` from Debian, puts
the app in `/opt/rdr` and keeps the data (database, backups, settings) in
`/var/lib/rdr`. RDR runs as its own user under a systemd service named `rdr`
that starts on boot and comes back if it stops.

| Command | What |
|---------|------|
| `systemctl status rdr` | Is it running |
| `systemctl restart rdr` | Restart the server |
| `journalctl -u rdr -f` | Follow the log |

Times are recorded with the server's clock, and a new container is often on
UTC. Check with `date` and set the zone once:
`timedatectl set-timezone Europe/London`, then `systemctl restart rdr`.

Upgrading: **Update and restart** in Admin works as on Windows. Or run the
install command again. Either way `/var/lib/rdr` is left
alone.

Capture card feeds (`dshow:`) are Windows only. On Debian the programme feed
takes RTSP, YouTube or a direct link.

To remove RDR: `systemctl disable --now rdr`, delete
`/etc/systemd/system/rdr.service` and `/opt/rdr`, then `userdel rdr`. Deleting
`/var/lib/rdr` deletes the data.

### Docker

The same download builds a Debian based image:

```
tar -xzf rdr-debian-0.9.12.tar.gz && cd rdr-debian-0.9.12
docker build -t rdr .
docker run -d --name rdr --restart unless-stopped --network host \
  --memory 2g --pids-limit 512 -e TZ=Europe/London -v rdr-data:/data rdr
```

Host networking gives RDR the machine's own LAN address, which phones need
for the HTTPS certificate. Data lives in the `rdr-data` volume. To upgrade,
build the image from a newer download, then remove and run the container
again. *Update and restart* in Admin only changes the running container, so
it is lost when the container is recreated.

### Developer start (git checkout)

Install Python 3.11+ and Git, `git clone` the repo and double-click
`RDR.bat` (Windows) or run `./rdr.sh` (Linux, macOS): it creates `.venv`,
installs requirements and starts the server.
In this mode *Update and restart* uses `git pull`.

| URL | What |
|-----|------|
| `/` | Kiosk (tech picks name + site on first open) |
| `/m` | Phone view with camera scanning (needs the https address) |
| `/mirror?site=1` | Customer-facing mirror for a second screen, with PGM feed |
| `/trust` | Phone setup: install the local certificate once |
| `/admin` | Admin: event, people, devices, imports, reports, settings, backup |

## Hub and site nodes

The hub is RDR on an Ubuntu 24.04 (or Debian 12+) container, run as an
offsite overview. It holds many events, each with its own sites, devices,
people and history, and keeps the copy of every site node as the offsite
backup. A site node is an ordinary RDR at the venue: it takes an event from
the hub and then works on its own, so the show carries on when the internet
drops.

**Installing the hub** (as root in the container):

```
apt-get update && apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/odd-one77/rdr/main/installer/get_debian.sh | RDR_ROLE=hub RDR_DOMAIN=hub.example.com bash
```

- With a domain, Caddy is installed in front of RDR and fetches a Let's
  Encrypt certificate, so iPhones can scan against the hub with nothing to
  install. The domain must point at the container, with ports 80 and 443
  forwarded to it. Ubuntu needs its universe sources for Caddy.
- Without `RDR_DOMAIN` the hub runs plain HTTP on port 8080, for your own
  reverse proxy to put HTTPS in front. No certificate is made.
- With `RDR_HTTPS=1` and no domain (site nodes reach the hub over the site to
  site VPN on the routers), RDR makes its own certificate on port 8443. Site
  nodes trust it by the fingerprint shown under Settings, Server; phones
  install it once from `/trust`.

Set the admin password from the local network first. For phones and Admin from
outside, set an access code and turn remote access on under Settings, Remote
access. Site nodes do not need that: they use their own keys.

**On the hub:** New event (blank, or starting from another event's sites,
device types, techs and devices), Site nodes (one key per machine), the
overview (every event, its sites, the node running it, online or offline, out,
in, damaged and lost, last scan), and All events (totals for every event, with
CSV). Manage opens an event in the normal admin pages, so people, devices,
imports and the End of show report all work per event. Techs and phones pick an
event first.

**Grid** (on the hub) shows one tile per site: its PGM, and out, in, damaged
and lost as that site's desk counts them. A camera or capture card feed comes
from the site node as a small copy (360p, about 0.5 Mbit/s per site), sent
only while someone has the grid open. YouTube, HLS and file feeds play
directly.

**On a site node:** Admin, Hub link. Enter the hub's address and the node's
key, then Run this event here. The hub's copy replaces the node's data (a
snapshot is kept). From then on:

- the node sends its copy within 30 seconds of a change. The hub keeps the
  previous copy each time, plus an hourly copy of changes made on the hub;
- people, devices and sites changed on the hub are merged into the node;
- the hub's copy cannot be scanned while a node runs the event;
- if the hub could not be reached and the event changed on the hub meanwhile,
  nothing is sent until the admin chooses **Merge** (both sides' changes; a
  value changed on both sides keeps the node's, and is listed), **Overwrite the
  hub** (the node's copy wins) or **Pull from the hub** (the hub's copy wins;
  the node's data is kept as a snapshot). If only the node changed, its copy is
  sent without asking;
- Hand back to hub sends the final copy and makes the hub's copy scannable
  again. If a node is lost, Release on the hub's event page does the same, and
  the node is asked what to do if it comes back.

## Everyday use

- **Sign out**: type the person's name (or phone / ID), pick them, scan devices,
  press *Sign out*. Devices already out to someone else are flagged; you decide
  to reassign or leave them.
- **Sign in**: scan devices, press *Sign in*. No person needed. Scanning a device
  that is already in stock is ignored but the scan is still timestamped.
- **Swap**: on the person's held device press *Swap*, scan the replacement, pick
  a reason. The returned device is marked damaged / lost / OK.
- **Lost / damaged**: the `!` button on a held device.
- **Bolero IDs** are planned on the person (people sheet or person page); some
  people have one, radio-only people don't. Nothing is matched until the first
  Bolero pack is scanned out to them: the pack is then linked to their ID (or,
  if the person has no ID and the pack came in with one from the device sheet,
  the person takes the pack's ID). The ID stays on the pack when it comes back;
  the kiosk warns when a pack configured as one ID goes to someone with
  another. On a swap the IDs trade places: the spare becomes the person's ID
  and the damaged pack takes the spare's old ID. Beside each name the kiosk
  and mirror show a Bolero chip, a Radio chip, both, or nothing, depending on
  what the person has.
- **Collecting for others**: select the collector and press "Picking up for
  other people?" under their assigned devices. A red strip shows who is
  collecting; search and add each person they collect for. Each person's
  reserved devices join the list, and anything scanned goes to whichever name
  is selected on the strip (devices show "for Priya"). One Sign out issues every
  person's devices, with the collector noted in the history. The strip counts what
  went to whom; Exit (or Escape) ends it.
- **Edit details** on the kiosk person card fixes a name, role, phone or
  Bolero ID without leaving the counter. In Admin, People, Devices and
  Device types have a **Direct edit** toggle that turns the table into
  editable cells which save as you leave them. On Devices that covers the
  label, SI, type, site and Bolero ID.
- **Stock transfer** (Admin, also in the kiosk menu) moves devices into
  another site's stock. Pick the site, then scan each device or paste a
  list of SI numbers. Every scan saves at once, shows where the device came
  from, and can be undone from the list. Each move is in Transactions as
  "Stock transfer". A device that is signed out can still be moved and is
  flagged with who has it.
- The kiosk menu (three bars, top right) holds Mirror, Admin, Stock transfer,
  phone setup and Switch tech.
- **Live settings**: kiosks, phones and mirrors pick up admin changes within a
  few seconds without a refresh: event name and logo, tech and site names,
  device types, mirror wording, PGM feed and feed size. A feed added to a
  site appears on its mirror in place; removing it returns the mirror to full
  width. A tech or site that is deactivated sends its kiosk back to the start
  screen.
- Several counters: each kiosk tab is pinned to the site it was opened with,
  so two tabs in one browser feed their own mirrors; a mirror falls back to
  the splash if its kiosk has been silent for 15 minutes.
- **Reserved devices**: a particular serial number held for a particular
  person, for the rare case. Set them in Admin under Reserved devices.
- **Unknown barcode**: the kiosk offers to create the device on the spot.

A USB barcode scanner works as a keyboard: the scan box always has focus and
Enter adds the device. Typing part of an SI (the last four digits, say) lists
matching devices with full SI, type, label and status; arrow keys and Enter
pick one. F2 jumps to the name search, F3 recalls the previous person, F4
returns to the scan box.

## Phones

Phones always get the phone view and desktops always get the kiosk; the
server decides from the browser. In Admin open Settings, Phones tab, and turn on **HTTPS for phones**. RDR then also listens on
`https://<pc-ip>:8443`. On each phone open `http://<pc-ip>:8080/trust`, install
the certificate as described there, then use the https address and `/m`. The
camera reads Code 128/39, EAN, QR and Data Matrix labels. Without HTTPS the
phone view still works for typing SI numbers.

## Mirror and programme feed

`/mirror?site=<id>` is the customer-facing screen. Idle, it shows the welcome
line, or one of your own sayings, or, with the "Movie quotes" box ticked in
Settings, one of fifty well-known film lines with its credit underneath. The
line changes each time the screen returns from a transaction. Below it the
screen asks for name and role, naming the tech on that site's kiosk. During a transaction it greets the person and lists what they
are getting by type ("2 × Pro-D2 Headset", "Bolero Beltpack · Bolero 61"),
never serial numbers; those stay on the technician's side. Give a site a feed address under Event and sites and the mirror
shows it next to the transaction: an RTSP address is relayed to HLS by the
bundled ffmpeg, a capture card such as a Blackmagic DeckLink is taken as
`dshow:<device name>` ("List capture devices" on the Settings Mirror screen tab shows the names;
`dshow:Blackmagic WDM Capture?video_size=1920x1080&framerate=25` sets a
format), a YouTube link is embedded (handy for testing the layout), and direct
`.m3u8` or `.mp4` links play as they are. Tick "Re-encode" in Settings
if an RTSP source is not H.264.

## Data safety

Every change is committed to SQLite with full disk sync before the kiosk gets
its answer. The database is snapshotted to `data/backups/` at start-up, at
shutdown, before updates, resets and restores, and every 10 minutes while data
changes; the last 72 plus one per day for 30 days are kept and can be
downloaded or restored from Backup and restore in Admin. An integrity check runs
at every start.

Admin logins expire after 20 idle minutes and are dropped whenever a tech picks
their name on the start screen, so a kiosk never carries an admin session.

## Away from desk

The kiosk menu has **Away from desk**: Be right back, 5/10/15/30 minutes, an
hour, or a clock time, with an optional note. It locks that site's kiosk and
phone view behind the admin password (the lock survives a reload and shows on
every tab of the site) and the mirror keeps the programme feed but replaces the
welcome with "Back in 7 min", "Back at 14:35" or "Be right back", counting down
and then "Back any moment". Reopen with the admin password on the lock screen,
or from the admin dashboard.

## Bolero antenna link (optional)

The Bolero link page (admin sidebar, under System) takes the address of the core
(DECT master) antenna of a Bolero system, standalone (AES67) or Artist-connected. RDR then reads pack status through the antennas' own web
interface (the same undocumented REST interface the Riedel page uses, read-only
account): whether the pack carrying a person's Bolero ID is on, its battery and
antenna, and, when the system has the Charger Monitoring licence, which charger
bay a docked pack sits in. The kiosk shows this under the person's details, so
the tech can find the pack. With the admin password saved, selecting the person flashes their pack for ten
seconds through its charger bay (a **Flash it** button repeats it), when the
pack is docked in a networked charger with the Charger Monitoring licence. A
pack that is not in a charger is never flashed: RDR reads the antennas again
right before each flash and refuses if the pack is on air, its bay reads empty,
it shows in two bays or an antenna does not answer, and it never sends the
antenna's own pack locate. The
exact charger resource differs by firmware; the explorer on the same page shows
the raw answers so it can be found and set on site. Unofficial interface: a firmware
update may change it.

**Pack names** (Bolero link page): Off, Ask or Always. Pack names hold 8 characters, the
first 6 letters of the first name and the last initial ("Jonath S"), and that
form counts as the same person. With Ask, the kiosk finds
people by the name on their pack too, marks a result whose pack carries a
different name, and asks the tech which name is right. With Always, people take
the name on their pack without a prompt. Their imported name is kept, so they are
still found by it, re-imports still match them, and it can be restored.

## Remote access through a reverse proxy

RDR is built for the room network and answers only there until you open it up. Anything that comes through a proxy or tunnel, or from a public address, gets a "Remote access is off" page.

To reach it from outside:

1. Put a reverse proxy or tunnel in front that adds HTTPS (Caddy, nginx, Cloudflare Tunnel, Tailscale Funnel). Never port-forward RDR's own port to the internet.
2. In Admin, Settings, Remote access, set an access code. Every browser then enters it once.
3. Fill in the proxy address (where the proxy connects to RDR from, often `127.0.0.1`) and the public address people type, for example `rdr.example.com`.
4. Turn remote access on. Admin stays local only unless you also allow Admin through the proxy.

With "Only browsers outside the local network", kiosks, phones and mirrors in the room skip the code. That needs the proxy address, so RDR can tell proxied requests apart.

Caddy example:

```
rdr.example.com {
    reverse_proxy 192.168.1.20:8080
    request_body {
        max_size 512MB
    }
}
```

nginx example:

```
location / {
    proxy_pass http://192.168.1.20:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 512m;
}
```

The proxy has to pass the Host header (or `X-Forwarded-Host`) and `X-Forwarded-For`. Large uploads are only for backup restores and imports.

What RDR does by itself:

- Refuses host names it does not know, so a web page elsewhere cannot reach a LAN server through DNS tricks. IP addresses and names such as `rdr.local` always work; list any other room network names under Local names.
- Refuses changes that do not come from its own pages.
- Locks out an address after five wrong access codes or admin passwords, for 30 seconds and up to 15 minutes.
- Lets the first admin password be set only from the local network.
- Keeps camera addresses and passwords for the programme feed on the server.
- Sends a strict content security policy and the usual protective headers.

A forgotten access code is removed on the server with `python run.py --clear-access-code` (on Debian: `sudo -u rdr RDR_DATA_DIR=/var/lib/rdr /opt/rdr/.venv/bin/python /opt/rdr/run.py --clear-access-code`). That also turns remote access off.

A forgotten admin password is removed the same way with `--clear-admin-password`
(on Debian: `sudo -u rdr RDR_DATA_DIR=/var/lib/rdr /opt/rdr/.venv/bin/python /opt/rdr/run.py --clear-admin-password`).
The next visit to Admin from the local network asks for a new one. Data is not touched.

## Backup and moving machines

Backup and restore in Admin exports one zip with the database, logo and server
settings. On the other machine install RDR, go to Backup and restore, upload the
zip, check the summary, type RESTORE. The server restarts on the restored data.
The remote access setup and access code stay with each machine and are never in a
backup. The GitHub token and Bolero admin password are only included when asked for.

## Imports

Import in Admin has two sources. **easyjob import** takes the delivery note
PDF or the easyjob export (`.xlsx` / `.csv`) for devices; **Allocation**
takes the comms allocation sheet for people. From the delivery note PDF, every barcode (`@si…`) becomes a device and the
description picks the type (BL-BPK → Bolero Beltpack, PRO-D1 / PRO-D2 /
AIR-D1 / MAX-E1 / Covert → that headset, TS2 Surveillance Kit → TS2 Headset,
Hytera TS2 Headset or Moto R7 TS2 Headset, HC Headset Cord → Radio Headset
Adapter, RSM → RSM). Radios are typed by make and model (Hytera PD682
Handheld Radio → Hytera PD682 Radio, Motorola R7 → Moto R7 Radio); a radio
with no readable model is a plain Radio. Only the product itself is read:
"for PD605" or "for Beltpacks, Panels" says what it fits, not what it is.
The same rules apply to an export sheet whose
"Article" column carries the description. Panels, antennas, chargers,
batteries, covers, power, cables and cases are listed as ignored on the
review screen, never created as device types. Scanners that send the
leading `@` still match. Columns are mapped on screen, so the
layout of the sheet does not matter; a title row above the headings is
handled (pick the header row on the mapping screen if the guess is wrong).
Re-importing updates existing records; look-alike people are flagged with
options (update / create / skip).

The comms **allocation sheet** imports as people: Bolero # → Bolero ID,
Position → department, Role Name → role, Person → name, Pack and Headset →
an allocation line, and the coloured blank column → **faceplate colour**,
read from the cell fill. Placeholder names (TBA, blank) are kept as
"Position (TBA)", or "Role name (TBA)" when there is no position, so the ID is
not lost, and the kiosk search finds them by role or position until the real
name is typed in with Edit; a name repeated with another ID
becomes a second entry named by position. The faceplate colour shows as a
band on the Bolero chip beside the person's name on the kiosk and mirror.

## Releasing a new version

1. Bump `__version__` in `app/__init__.py` and commit.
2. Tag and push: `git tag v0.2.0 && git push origin v0.2.0`.
3. GitHub Actions (`.github/workflows/release.yml`) runs the tests, builds
   `rdr-debian-0.2.0.tar.gz` and installs it in clean Debian 12 and 13
   containers, as a systemd service and as a Docker image, checks that
   `installer/get_debian.sh` can pull and install the latest release, then builds
   `RDR-Setup-0.2.0.exe` and `rdr-app-0.2.0.zip` on a Windows runner and
   publishes the release. Installed copies pick it up via *Update and restart*.

To build locally on Windows: `powershell -File installer\build_windows.ps1`
(needs Inno Setup 6 for the exe; without it you still get `dist\RDR`).
The Debian download builds anywhere with bash: `bash installer/build_debian.sh`.

## Reset

In Admin open Settings, Data tab. **Reset database** wipes everything for a brand new setup
(optionally keeping the admin password).

## Development

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
python run.py --reload --no-browser
python -m pytest            # tests in tests/
```

Layout: `app/main.py` (FastAPI app), `app/launcher.py` (process supervisor
used by `run.py` and `tray.py`), `app/db.py` (schema), `app/services/`
(inventory rules, importer, updater), `app/routers/` (kiosk, api, admin),
`app/templates/` + `app/static/` (server-rendered UI, no build step).

Branding: `app/static/img/riedel.png` is the Riedel logo in white for the dark UI;
`riedel-dark.png` is the black-on-transparent version for print.

## Roadmap

Ideas not built yet: signature capture on pickup, label printing for new
devices, per-event archives, multi-event history.

## Screenshots (demo data)

| Start screen | Kiosk |
|---|---|
| ![Start](docs/screenshots/01-start.png) | ![Kiosk](docs/screenshots/03-kiosk-signout.png) |

| Picking up for someone else | Conflict decision | Swap | Unknown barcode |
|---|---|---|---|
| ![On behalf](docs/screenshots/03e-kiosk-on-behalf.png) | ![Conflict](docs/screenshots/03c-kiosk-conflict.png) | ![Swap](docs/screenshots/03d-kiosk-swap.png) | ![Quick create](docs/screenshots/03b-kiosk-quick-create.png) |

| Mirror idle | Mirror processing | Mirror done |
|---|---|---|
| ![Mirror idle](docs/screenshots/05-mirror-idle.png) | ![Mirror](docs/screenshots/04-mirror.png) | ![Mirror result](docs/screenshots/04b-mirror-result.png) |

| Phone view | Phone setup |
|---|---|
| ![Phone](docs/screenshots/16-phone.png) | ![Trust](docs/screenshots/17-trust.png) |

| Admin dashboard | End of show report | Device types |
|---|---|---|
| ![Dashboard](docs/screenshots/06-admin-dashboard.png) | ![Reports](docs/screenshots/13-admin-reports.png) | ![Types](docs/screenshots/18-admin-types.png) |

| Event and sites | Devices | Person |
|---|---|---|
| ![Event](docs/screenshots/15-admin-event.png) | ![Devices](docs/screenshots/07-admin-devices.png) | ![Person](docs/screenshots/08-admin-person.png) |

| Backup and restore | Import: map columns | Import: review | Settings |
|---|---|---|---|
| ![Backup](docs/screenshots/14-admin-backup.png) | ![Map](docs/screenshots/09-admin-import-map.png) | ![Review](docs/screenshots/10-admin-import-review.png) | ![Settings](docs/screenshots/11-admin-settings.png) |
