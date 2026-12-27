# PageForce

LoRa e-paper pagers for a children's program. A teacher picks a pager number
and a page type on their phone, the parent's pager buzzes and shows it, and
the parent presses a button to acknowledge. PageForce is the product; the
**FORCE Protocol** is the custom LoRa paging technology underneath it.

```
 teachers' phones --Wi-Fi--> hub (PC) --USB--> hub modem (V4) ~~FORCE~~> [repeaters (V4)] ~~> pagers (E290)
```

## Layout

| Path | What it is |
|---|---|
| `include/force_protocol.h` | FORCE frame format and message kinds, shared by all firmware |
| `include/force_radio.h` | FORCE radio profile (LoRa settings, default frequency) and SX1262 setup |
| `include/heltec_v4_fem.h` | Heltec V4 amplifier (PA/LNA) control, shared by modem and repeater |
| `include/pf_bitmaps.h` | 1-bit brand symbol and message icons for the E290 (generated) |
| `include/pf_oled.h`, `include/pf_screen_common.h` | Heltec V4 OLED driver and shared screen pieces |
| `include/pf_modem_screen.h`, `include/pf_repeater_screen.h` | What the hub modem's and the repeaters' screens show |
| `include/pf_oled_art.h` | Logo, icons and brand fonts for that screen (generated) |
| `include/pf_startup_e290.h` | E290 power-on splash, from the brand asset kit |
| `src/pager/` | Pager firmware for the Vision Master E290 |
| `src/repeater/` | Repeater firmware for the Heltec V4 |
| `src/modem/` | Hub modem firmware: USB serial <-> LoRa passthrough |
| `hub/hub.py` | The hub: console, delivery tracking, starts the web app and station |
| `hub/web.py`, `hub/web/` | Teacher phone app, hub station page, classroom sign |
| `hub/station.py` | Setup station: firmware store, USB flasher, device registry |
| `hub/paths.py` | Where settings, devices, assignments and logs live (source folder, or ProgramData for the installed app) |
| `hub/events.py` | Event store for reports (`pageforce.db`) and the sealed, hash-chained audit log (`audit/audit.jsonl`) |
| `hub/reports.py`, `hub/report_assets/` | Pre-configured reports and branded PDF export (fonts and logo for the PDFs) |
| `hub/audit_export.py`, `hub/verify_audit.py` | Audit log export package, and the stand-alone checker that ships inside it |
| `hub/desk.py`, `hub/web/desk.html` | Pager desk: which pager is with which family; webcam/scanner/typed pager scans |
| `hub/web/assets/` | Brand assets: vector logos, app icons, fonts, icons, design tokens (`pageforce.css`) |
| `hub/config.example.json` | Frequency, staff PIN, rooms, page actions; copy to `config.json` |
| `scripts/export_firmware.py` | Copies each PlatformIO build into the hub's firmware store |
| `scripts/make_pager_bitmaps.py` | Regenerates `pf_bitmaps.h` from the brand assets |
| `scripts/make_oled_bitmaps.py` | Regenerates `pf_oled_art.h` (needs `pip install cairosvg pillow fonttools brotli`) |
| `boards/`, `variants/` | Board definitions for the Heltec boards |

## Setting up

### 1. Install the tools
- VS Code with the **PlatformIO IDE** extension
- Python 3, then from the `hub` folder: `pip install -r requirements.txt`
  (pyserial, segno for QR codes, esptool for flashing)

### 2. Build the firmware
Open `D:\PageForce` in VS Code and click PlatformIO's **Build** (the check
mark in the bottom bar). It builds every role (pager, repeater, modem) and
copies each one into `hub\firmware\`, the hub's firmware store. The first
build downloads the ESP32 toolchain and takes several minutes.

### 3. Run the hub

```
cd hub
py hub.py
```

No COM port is needed: the hub finds its radio (a Heltec V4 with the hub
modem firmware) on USB by itself, and reconnects if it's unplugged. The hub
station opens in this PC's browser. If the radio isn't connected, a red banner
says so, and teachers' phones show that pages can't be sent.

A brand-new Heltec has no hub modem firmware yet, so the hub won't find it.
Go to **Set up devices**, pick role **Hub modem** on its card and click
**Flash & set up**. The hub connects to it as soon as it's done. Reflashing
the hub radio later works the same way: the hub pauses paging for about a
minute and reconnects afterwards.

### 4. Settings
On the hub station's **Settings** tab:
- **Staff PIN**: what teachers type on their phones. Teachers can't sign in
  until one is set (parents are on the same Wi-Fi). Changing it signs every
  phone out.
- **Rooms**, and which rooms get pagers at the pager desk.
- **Page wording**: each button's name and the message the pager shows, and
  the General Message choices.
- **Barcode scanner** (optional) for the pager desk.
- **Admin PIN**: opens the sealed audit log (see Reports). 6-12 digits,
  different from the staff PIN; changing it needs the current one.

Everything is saved to `config.json` (in `hub\` when run from source, or
`C:\ProgramData\PageForce\` for the installed app). Two settings are still
file-only: `frequency_mhz` (leave at 917.5 unless you have interference, see
below) and `public_url`, the address for the QR code if the hub PC's automatic
address isn't the right one.

### 5. Logs
The hub writes a log file per day to `hub\logs\` (or
`C:\ProgramData\PageForce\logs\`), so nothing depends on the console window.

### 5b. Reports
Every page, answer, security call, search, pager hand-out and return, radio
drop-out, low battery, sign-in and settings change is recorded. The
**Reports** tab turns that into branded PDFs (church name at the top of every
page, set in the field at the top of the tab):

| Report | For |
|---|---|
| Service summary | One service at a glance: pages, answer times, security, pagers out |
| Incident report | One child, family or pager, minute by minute, with staff notes and signature lines |
| Emergencies and security | Emergency pages, security calls and pager searches with responders and times |
| Unanswered pages | Pages not answered or not delivered, and how each ended |
| Pager hand-out log | Which family had which pager, out and back |
| System health | Hub start-ups, radio connections, low batteries, devices set up |
| Access and changes | Sign-ins, wrong-PIN lockouts, settings changes, exports |
| Event log | Every event matching the chosen event types |

Filter by dates, child or family, pager and room. Teachers are identified by
room and phone address (there's no per-teacher sign-in). Each PDF carries a
fingerprint of its contents and the audit log's current seal in the footer.

**Names are kept 90 days** in the reports database (`name_retention_days` in
`config.json`); after that children's and families' names and page wording
are removed and the counts and times stay.

**Sealed audit log.** The small *Sealed audit log* link at the bottom of the
Reports tab opens it with the admin PIN. It's an append-only file
(`audit\audit.jsonl`) where each entry carries the SHA-256 of the entry
before it, so changing, removing or reordering any entry breaks the chain,
and the hub shows where. Names are kept in it (removing them would break the
chain). It's tamper-evident, not tamper-proof: someone with access to the
laptop could delete the whole file, so write down or email the seal shown
there now and then. *Export for investigators* makes a zip with a PDF of the
chosen dates, the complete log, `verify_audit.py` (anyone with Python can run
`python verify_audit.py audit.jsonl`), and file fingerprints.

`pageforce.db` and `audit\` hold children's names: they're in `.gitignore`;
back them up like any other private church records.

### 6. Set up pagers and repeaters
Plug each pager or repeater into the hub PC by USB (antenna on, any serial
monitor closed). On **Set up devices** each board shows what it's running:

- **No PageForce firmware** (new, or running MeshCore/Meshtastic): choose the
  role, check the number (the station suggests the next free one) and click
  **Flash & set up**.
- **Update available** or **Wrong frequency**: click **Flash & set up** or
  **Set up only**. A pager keeps its number through an update.

The station handles the E290's USB quirk (it reboots into download mode on a
different COM port), refuses firmware built for the wrong board (it checks the
chip's PSRAM: V4 = 2 MB, V4-R8 and E290 = 8 MB), sets the number and
frequency, and records the board in `hub\devices.json` by its MAC address.

The station page and flashing only work from the hub PC itself; requests from
other machines on the network are refused.

### 7. Pager desk
See [Pager desk](#pager-desk) below.

### 8. Teachers
Print a sign for each classroom: **Print classroom sign** on the hub station.
Teachers scan it, sign in with the staff PIN and add the page to their home
screen. Then: pick the room once, tap the child (children given a pager at the
desk are listed for that room) or type the pager number, tap the page type,
confirm. The list below shows each page go *Sending*
-> *Delivered* -> *On their way*, or *No response* / *Not delivered* when
someone needs to go and find the parent.

The hub PC needs a fixed address (a DHCP reservation, or `public_url`) so the
QR codes keep working. Windows asks whether to allow Python through the
firewall the first time; allow it on **private** networks.

## Builds and releases
The GitHub repository is [Only1Mattrix/PageForce](https://github.com/Only1Mattrix/PageForce).
Every push builds all firmware roles in GitHub Actions
(`.github/workflows/build.yml`). To publish a release, bump `PF_FW_VERSION`
in `platformio.ini` if firmware changed, then tag it:

```
git tag v1.0.0
git push origin v1.0.0
```

The release gets `pageforce-firmware-<tag>.zip` (the hub's firmware store)
and `pageforce-hub-<tag>.zip` (the hub software).

## Page types
The teacher app's four actions follow the PageForce design package. The pager
shows the type's icon and label; emergencies are drawn inverted (white on
black) and get a stronger buzz pattern.

| Action | Color | Pager shows | FORCE kind |
|---|---|---|---|
| Page Parent | Force Orange | chat icon, PAGE | 0 |
| Emergency Page | Alert Red | warning icon, EMERGENCY, inverted | 1 (urgent) |
| Needs Clothes | Info Purple | shirt icon, NEEDS CLOTHES | 2 |
| General Message | Slate | info icon, MESSAGE | 3 |
| Call Security | Sky | shield icon, SECURITY | 4 |
| Security Emergency | Alert Red | shield icon, SECURITY ALERT, inverted | 5 (urgent) |

**Emergency pages need a 2-second hold.** In the teacher app, the Send button
for an emergency fills while it's held; letting go early sends nothing. The
hub also refuses an emergency from the app unless it came from that hold, so a
stray tap can't panic a parent. Other page types send on one tap. (The hub
console's `urgent` command is for the hub PC and isn't affected.)

## Branding
Visuals follow the PageForce Media Package and the **Production Asset Kit
v1.0** (December 2026):
- **Logos** (`hub/web/assets/logo/`) are the kit's vector masters, used as-is:
  `pageforce-primary-dark-no-tm.svg` in the app and station headers (the kit
  omits TM at small sizes), `pageforce-primary-dark.svg` on the sign-in
  screen, `pageforce-on-light.svg` on the printed sign.
- **App icons** (`assets/icons-app/`, `favicon.ico`) are the kit's dark app
  icons; `pageforce.webmanifest` lets Android add the teacher app to the home
  screen with them, and iPhones use the 180 px touch icon.
- **Design tokens** (`--pf-midnight`, `--pf-orange`, ..., `--pf-slate`) match
  the kit's `pageforce-tokens.css`, in `hub/web/assets/pageforce.css` with the
  contrast rules: Midnight Navy text on orange, sky, green and red; white on
  red and purple only as large bold text; white on slate.
- **Fonts**: Space Grotesk (headings), Inter (interface), JetBrains Mono (pager
  IDs, ports, logs), bundled in `hub/web/assets/fonts/` (SIL OFL) so phones
  don't need internet access.
- **Icons**: `hub/web/assets/icons.svg`, simple outline icons on a 24 px grid,
  shared by the web pages and the pager.
- **E290 pager** (black and white): power-on splash is the kit's
  `e290-landscape-296x128.h` (`include/pf_startup_e290.h`); the idle screen
  shows the kit's monochrome symbol with the pager number; pages show the
  type's icon. `include/pf_bitmaps.h` is generated by
  `python scripts/make_pager_bitmaps.py` (needs `pip install cairosvg pillow`)
  from `icons.svg` and `logo/pageforce-symbol-black.svg`.

## Security staff
Any free pager can go to a security staff member: on the pager desk, switch to
**Security staff**, type their name, and scan or type the pager. Its idle
screen shows `SECURITY - Steve`.

Teachers get two more buttons: **Call Security** and **Security Emergency**
(hold 2 seconds, like the parent emergency). Both page every security pager at
once; no pager number is needed. The teacher's card shows who answers:
"Steve is on the way", or "Steve and Matt are on the way".

- **Call Security:** the first guard to press their button takes it. The other
  guard's pager stops alerting and shows HANDLED - "Steve is responding".
- **Security Emergency:** every security pager keeps alerting until each guard
  presses. When one answers, the others' message updates to "... - Steve
  responding", but they still have to respond.

If nobody is on security duty, the teacher app says so instead of sending.
Console: `guard 20 Steve`, `security`, `secalert`.

## Find my pager
For a parent who isn't answering, or a pager someone left behind.

- **Teacher:** a card showing *No response* or *Not delivered* gets **Find parent
  (asks security)**. Teachers stay in the room: it pages security with "Find
  pager 12 - Smith - Emma - Toddlers - near R1" (the hub's last known zone).
- **Pager desk:** each pager that's out has **Find**, for a lost pager.
- **The pager being looked for** shows LOCATING - "We're looking for you -
  please see a staff member", inverted, and buzzes twice every 5 seconds. Every
  second it sends a tiny beacon at low power (`PF_LOCATE_POWER`, 0 dBm), with
  hops 0 so repeaters never pass it on.
- **The guard who answers** gets a finder screen: a 10-bar signal meter from
  those beacons and WARMER / COLDER / STEADY over the last few seconds. The
  other guard sees HANDLED - "Steve is finding pager 12".
- **It ends** when the parent presses their button (which also answers the
  page), when the guard presses theirs, from **Stop search**, or after 10 minutes.

It's a hotter/colder search, not a map: walls and people make the signal jump,
and it's most useful in the last 20-30 m. Tip for guards: hold the pager flat
against your chest and turn slowly; the signal is strongest when you face the
lost pager, because your body blocks it from behind. A pager with a flat
battery can't be found this way. Console: `find 12`, `unfind 12`.

## Pager desk
Open **Pager desk** from the hub station. It opens in a narrow window meant to
sit beside Planning Center Check-Ins on the check-in laptop.

A pager that isn't assigned shows a QR code (`PF:0012`) and its number. That
means it's free to hand out. To give one to a family:

1. Check the family in on Check-Ins as usual.
2. On the desk, type the family's last name and each child with their room.
3. Identify a free pager in one of three ways. If the family is already
   entered, the pager is assigned straight away.
   - **Camera**: hold the pager's screen up to the laptop webcam.
   - **Barcode scanner**: a 2D imager scanner set to USB/Bluetooth **serial
     (COM port)** mode, with `scanner_port` set in `config.json`. The scan goes
     straight to the hub, so it can't type into the Check-Ins window.
   - **Type the number** shown beside the QR code.
4. The pager swaps its QR code for the family's name. The desk shows
   *Showing on the pager* when the pager confirms it.

When a pager comes back, scan it (or click **Check in**). It returns to its
QR code. **Return all pagers** clears every pager at the end of the service.

Assignments are saved in `hub\assignments.json`, so restarting the hub keeps
them. This file holds families' and children's names, so it's in
`.gitignore`. Every pager reports whether it's showing a family in its
once-a-minute STATUS. If a pager missed an ASSIGN or CLEAR (it was off or out
of range), the hub resends it.

## Hub console
`page`, `urgent`, `clothes`, `message` (`<id> <text>`), `assign 1 Smith
family`, `clear 1`, `assigned` (which pager is with which family), `cancel 1`, `pagers` (last check-in from each pager and
repeater), `freq`, `raw` (print every frame).

## Repeaters
Put a repeater between the hub and an area with a weak signal; it relays
FORCE frames both ways. Set it up on the station as role **Repeater**. Its LED
blinks three times at power-up and flashes on every relay. The station's Live
tab shows whether each pager is reached `direct` or `via R1`, and how much
each repeater relays. Up to three repeaters can be chained.

**Repeater screen (fw 7).** For placing repeaters: it shows the repeater
number and battery (or USB), the **hub's signal** as bars and dBm, RX and TX
counters that light up as frames are heard and relayed, and how many pagers it
heard in the last 15 minutes. The hub sends a tiny beacon every 30 seconds, so
the signal reading stays current even when nobody is paging; if it's older
than 45 s the screen shows how old (bars drop to empty after 90 s). Aim for
three bars or more (about -100 dBm or better) where the repeater will live.
The screen stays on 10 minutes after power-up, then turns off to save the
battery; press **PRG** to show it for 2 minutes.

## Frequency
FORCE defaults to **917.5 MHz** (the channel spans 917.25-917.75), clear of
the US defaults for other systems in the 902-928 MHz band:

| System | US default(s) |
|---|---|
| LoRaWAN US915 | uplinks 902.3-914.9, downlinks 923.3-927.5 |
| Meshtastic | LongFast 906.875, MediumFast 913.125, MediumSlow 914.875, ShortFast 918.875, ShortSlow 920.625 |
| MeshCore | 910.525 (USA/Canada recommended) |
| Z-Wave | 908.42, 916.0; Long Range 912.0, 920.0 |

To move, change `frequency_mhz` in `config.json`. The hub sets its modem at
startup; the station flags every pager and repeater on the wrong frequency,
and **Set up only** fixes it. Valid range 902.25-927.75 MHz.

## The FORCE protocol (v1)

FORCE runs on raw LoRa. Every frame is a 13-byte header plus a payload,
little-endian.

### Radio profile

| Setting | Value | Why |
|---|---|---|
| Frequency | 917.5 MHz default, adjustable | See [Frequency](#frequency) |
| Bandwidth | 500 kHz | FCC 15.247 single-channel rule; short airtime |
| Spreading factor | 9 | Plenty for one building; ~50 ms per frame |
| Coding rate | 4/5 | |
| Sync word | 0x12 (private) | |
| Preamble | 16 symbols | |

### Header (13 bytes)

| Offset | Size | Field | Notes |
|---|---|---|---|
| 0 | 1 | version | 1 |
| 1 | 2 | net_id | 0x4643 ("FC"); frames from other networks are ignored |
| 3 | 1 | type | see below |
| 4 | 2 | src | original sender: 0x0000 hub, 0x0001-0x0EFF pagers, 0x0F01-0x0FFF repeaters R1-R255 |
| 6 | 2 | dst | 0xFFFF = broadcast |
| 8 | 2 | seq | per-sender counter; new value for every frame, including retries |
| 10 | 1 | hops | relays remaining; starts at 3 |
| 11 | 2 | via | last repeater to relay it, or 0xFFFF if direct |

### Frame types

| Type | Name | Direction | Payload |
|---|---|---|---|
| 0x01 | PAGE | hub -> pager | msg_id(2), kind(1: see [Page types](#page-types)), text (ASCII, up to 80) |
| 0x02 | ACK_RX | pager -> hub | msg_id(2), rssi(i16), snr(i8): sent automatically on receipt |
| 0x03 | ACK_USER | pager -> hub | msg_id(2): parent pressed the button |
| 0x04 | STATUS | node -> hub | batt_mv(2), uptime_s(4), last_rssi(i16), fw(1); pagers add flags(1) (0x01 = showing a family), repeaters add relayed(4). About once a minute, and 0.5-0.9 s after an ASSIGN or CLEAR |
| 0x05 | ASSIGN | hub -> pager | text, e.g. "Smith - Emma, Noah" (kept in the pager's flash) |
| 0x06 | CLEAR | hub -> pager | none; back to the QR code |
| 0x07 | CANCEL | hub -> pager | msg_id(2), optional text: with text the pager shows HANDLED and the text (another guard answered) |
| 0x08 | LOCATE | hub -> pager | secs(2), optional text: beacon and show LOCATING for secs (0 stops); resent every 30 s |
| 0x09 | BEACON | pager -> all, hub -> all | none; hops 0, never relayed. A pager sends it at low power while being found; the hub sends one every 30 s (`air_beacon_s`) so repeater screens can show the hub's signal. Pagers ignore the hub's |
| 0x0A | FIND | hub -> pager | target(2), secs(2), optional text: show the hotter/colder finder (0 stops) |
| 0x0B | FOUND | pager -> hub | target(2): the search is over (target's or finder's button) |

### Delivery rules
- The hub resends a PAGE every 2 s until it hears ACK_RX, up to 5 tries.
  After that it reports **NOT DELIVERED** and keeps trying every 30 s.
- Once delivered, the hub re-pages every 30 s until ACK_USER, and reports
  **NO RESPONSE** after 120 s so someone can go find the parent.
- A pager that gets a repeat of a page it already acknowledged answers with
  ACK_USER again, so a lost acknowledgement fixes itself on the next re-page.
- Pagers reply after a random 120-300 ms delay; repeaters relay after a random
  10-60 ms delay with listen-before-talk. Relays finish before pagers answer,
  and the randomness keeps simultaneous senders apart. Broadcast pages aren't
  acknowledged.

### Relaying (managed flooding)
LoRa itself has no mesh, so FORCE does it. A repeater rebroadcasts a frame
when it's on our network, wasn't sent by that repeater, hasn't been seen
before (same `src` + `seq` within 30 s) and has `hops` > 0. It decrements
`hops`, sets `via` to itself and leaves everything else unchanged. Pagers and
the hub drop duplicate copies the same way. Pagers never relay.

### Device console (USB serial, 115200)
Pagers and repeaters accept `id <n>`, `freq <MHz>` and `info`; the modem
accepts `PING`, `INFO`, `FREQ <MHz>`, `TX <hex>`, and from fw 7 `HUB <pagers> <open pages>`
(the hub's 5-second heartbeat) and `BYE` (hub closing). Every role answers
`info` with a machine-readable line the station uses:
`INFO role=pager board=VM-E290 fw=7 id=7 freq=917.500 batt=4012 mac=aa:bb:...`

### Hub modem screen (fw 7)
The Heltec's OLED shows the PageForce logo at power-on, then **Waiting for the
hub** (with moving dots, the frequency and firmware version) until the hub
software talks to it. While the hub's heartbeat keeps arriving it shows **Hub
connected**, TX and RX counters that light up as each frame goes out or comes
in, the frequency, and how many pagers checked in during the last 15 minutes.
If the hub software closes, crashes or the cable is pulled, it goes back to
Waiting within 15 seconds (straight away on a normal close). A radio that
fails to start shows **Radio error** with its code. Against burn-in the picture
shifts a pixel each minute and dims after 5 minutes with no pages sent.

### Firmware versions
`PF_FW_VERSION` in `platformio.ini` is the firmware version for every role.
Bump it when firmware changes so the station shows **Update available**.

### Not in v1 yet
- **Security**: frames are plaintext. v2 adds an AES-CMAC tag and replay
  counter before this leaves the bench.
- Acknowledgement for CANCEL (the hub sends it twice). ASSIGN and CLEAR are
  confirmed through the pager's STATUS flags.
- Teacher sign-in is a shared PIN over plain HTTP on the church network.
- Update rollout from GitHub Releases, vibration motor (`PF_VIBE` in
  `platformio.ini`), power tuning, Planning Center roster (the pager desk's family list is typed in
  for now).

## Credits
Board definitions, pin maps and the V4 front-end (PA/LNA) control sequence
come from [MeshCore](https://github.com/meshcore-dev/MeshCore) (MIT). Fonts
are SIL Open Font License. See `NOTICE.md`.
