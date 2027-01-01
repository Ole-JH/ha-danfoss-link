<p align="center">
  <img src="docs/images/icon.png" alt="" width="128" height="128">
</p>

# Danfoss Link for Home Assistant

[![Open your Home Assistant instance and open this repository in the Marketplace (or HACS on older versions).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Ole-JH&repository=ha-danfoss-link&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=danfoss_link)

Control a **Danfoss Link CC** (central controller) and everything paired to it
(Link Connect radiator thermostats, Link RS room sensors, Link FT floor thermostats,
Link HC, on/off plugs) from Home Assistant, without the Danfoss Link app.

Danfoss has discontinued the Link system and does not offer a Home Assistant
integration. This custom integration does what the phone app does: it connects through
the Danfoss cloud relay to your CC and calls the same internal REST API. It has been
confirmed working against a real Link CC.

> **Unofficial.** Not affiliated with Danfoss or Trifork. It is based on reverse
> engineering and can stop working if Danfoss turns off the relay servers. You are
> changing real heating settings: use at your own risk.

## Quick start

You need Home Assistant 2025.10 or newer and a Link CC that is online. You don't need
your phone or the Danfoss Link app.

1. **Add the repository.** Click the first blue button above. It opens the
   Marketplace on Home Assistant 2026.11 and newer, and HACS on older versions.
   Or add it by hand:
   - *Home Assistant 2026.11 or newer:* Settings → **Marketplace** → **Add from link**
     (upper right), enter `Ole-JH/ha-danfoss-link` and select **Add**. The Marketplace
     asks you to connect GitHub the first time you add a repository.
   - *Home Assistant 2026.10 or older:* in [HACS](https://hacs.xyz) go to
     ⋮ → Custom repositories and add `https://github.com/Ole-JH/ha-danfoss-link` as an
     *Integration*.
2. **Download** Danfoss Link, then **restart Home Assistant**.
3. **Add the integration.** Click the second blue button above (or Settings → Devices &
   services → Add integration → **Danfoss Link**) and choose
   **Pair with the code from the CC**.
4. **Get a code from the CC.** On the CC's touch screen, start pairing a new app, the
   same way you once paired your phone. The CC shows a pairing code. Codes expire
   quickly, so have Home Assistant open and ready.
5. **Enter the code** in Home Assistant (dashes and spaces don't matter) and submit.
   Home Assistant pairs, connects through the Danfoss cloud and reads your rooms before
   it saves anything.

That's it. If a step fails, see [Troubleshooting](docs/troubleshooting.md). If pairing
doesn't work for you at all, you can [use exported app credentials](docs/exported-credentials.md)
instead.

**Upgrading an existing entry?** If the entry was saved before controller key pinning,
open **Reconfigure** and pair using a new code from the CC. This keeps the existing
Home Assistant entry and its settings. You can also re-enter exported app credentials
with an independently verified controller key fingerprint. See [Troubleshooting](docs/troubleshooting.md).

**Already installed with HACS?** Nothing to do. When you update Home Assistant to
2026.11, the Marketplace takes over the repository and keeps offering Danfoss Link
updates, with the same update entity.

**Manual install:** copy `custom_components/danfoss_link` into your
`config/custom_components/` and restart Home Assistant.

## What you get

Each room on the CC becomes its own device (linked to the CC device), so you can put
it in an area.

| Entity | Per | What it does |
|---|---|---|
| `climate` | room | Current and target temperature. **Auto** = Schedule, **Heat** = Manual (see [Modes](docs/features.md#modes)). Shows whether the room is heating. |
| `sensor` temperature | room | Room temperature for history/statistics |
| `select` mode | room | **Schedule** / **Manual** / **At home**. Schedule and Manual are the same setting as the thermostat's Auto/Heat. At home turns on home mode for just this room, like picking rooms on the CC panel; living zone rooms change together. See [Home mode](docs/features.md#home-mode-at-home). |
| `number` at-home / away temperature | room | The two temperatures the schedule switches between |
| `select` house mode | CC | Schedule (no override) / At home (every room) / Vacation / Pause (/ Boost if your CC has it) |
| `sensor` house state | CC | What the CC is doing now: at home / away / asleep from the schedule, or the active mode |
| `number` vacation temperature | CC | Temperature used in vacation mode |
| `sensor` pause start / end | CC | When a planned or running pause starts and ends; unknown when there is none (or no end: until resumed) |
| `sensor` vacation start / end | CC | When a planned or running vacation starts and ends; unknown when none is planned |
| `switch` | on/off device | Link on/off outputs; unavailable while the CC reports "no response from unit" for them |
| `sensor` unread alarms | CC | Count plus details (low battery, lost device, ...) |
| `button` mark alarms as read | CC | Marks every unread alarm as read, as opening it in the app does |
| `binary_sensor` living zone | room | On when the room is in the living zone. Its rooms share one Schedule/Manual mode and one schedule, so changing one changes all. |
| `sensor` living zone | CC | How many rooms are in the living zone, with the rooms, the zone's mode and schedule as attributes |
| `binary_sensor` battery | room | Low battery on a device in the room, from the CC's alarms. The `devices` attribute names the thermostats with a low battery (`critical_devices` those that are critical). *Disabled by default.* |
| `binary_sensor` radio connection | room | Off when the CC has lost contact with a device in the room; the `devices` attribute names them. *Disabled by default.* |
| `sensor` outdoor temperature | CC | Outdoor temperature. Only created if the CC reports one; not every setup has an outdoor sensor. |
| `sensor` Wi-Fi signal | CC | The CC's Wi-Fi signal strength. *Disabled by default.* Only created if the CC reports it; firmware 4.2.1797 does not. |

Entities marked *disabled by default* can be turned on in the device's entity list.
Home Assistant reads the CC every 60 seconds (configurable down to 20) and sends
changes right away. Your phone app keeps working alongside it.

Actions for planned vacations, pausing and weekly schedules, the feature comparison
with the app and how the modes behave are in [docs/features.md](docs/features.md).

## Dashboard cards

The integration brings its own dashboard cards, with nothing extra to install. Edit a
dashboard, add a card and search for **Danfoss Link**.

### Schedule card

See and edit each room's weekly schedule. Drag over the grid to paint *at home* or
*away*, drag down to change several days at once, and press **Save**. Rooms in the
living zone share one tab, as they share one schedule.

![Schedule card](docs/images/schedule-card.png)

```yaml
type: custom:danfoss-link-schedule-card
```

### Pause and vacation card

Shows whether the heating is paused or on vacation, until when and what is planned.
Pause now for 1, 2, 4 or 8 hours or until you resume, plan a pause or a vacation,
change or cancel a plan, add an hour to a pause or end it early.

![Pause and vacation card](docs/images/away-card.png)

```yaml
type: custom:danfoss-link-away-card
```

All the card options are in [docs/features.md](docs/features.md#schedule-card).

## How it works

```
Home Assistant ──mTLS──► Danfoss MDG relay (77.66.11.x / 5.179.92.x : 443)
               ══ end-to-end TLS tunnel ══► Link CC ──► http://127.0.0.1:8000/api/...
```

The CC has no local API: it closes all its LAN ports and only talks to the Danfoss
cloud relay. Home Assistant pairs with the CC as its own app and goes through the same
relay as the phone app, so the integration needs the CC and Home Assistant to be online.
More in [docs/how-it-works.md](docs/how-it-works.md).

## Known limitations

- **Cloud dependent.** The relay works today, but Danfoss makes no promise it stays up.
  If it is down, the entities become unavailable and the CC keeps heating on its own
  schedule.
- **Cloud pairing only.** Local-network pairing codes (starting with `0000`) are not
  supported.
- **One reading per room.** The CC reports one temperature per room, even when the room
  has several thermostats, and no battery levels at all. Low batteries only show up as
  alarms, which feed each room's battery sensor. The Danfoss app has the same limits.
- **Tested on one setup so far.** Message formats come from reverse engineering, so
  other device mixes may behave differently. Please open an issue with debug logs if
  something doesn't work with your CC.

## Common problems

- *No CC is waiting for this code*: the code expired or was mistyped. Start pairing on
  the CC again and enter the new code quickly.
- *CC offline*: the relay can't reach your CC. Check the CC's internet connection.
- *Cannot connect*: the relay is unreachable, or another client is using the same
  identity. If you use exported app credentials, close the Danfoss Link app. Outbound
  TCP 443 to the relay must be allowed.

Everything else, including debug logging, is in
[docs/troubleshooting.md](docs/troubleshooting.md).

## Documentation

- [Entities and features](docs/features.md): every entity, planned vacations, weekly schedules, feature
  coverage compared with the app, and what to expect after setup.
- [Troubleshooting](docs/troubleshooting.md): error messages, debug logging and
  diagnostics.
- [Use exported app credentials](docs/exported-credentials.md): the alternative to
  pairing, using the identity of a paired Android app.
- [How it works](docs/how-it-works.md): the cloud relay, pairing details, known
  limitations and cloud-free alternatives.
- [Development](docs/development.md): the dev container, running the tests and linters.
- Protocol notes: [protocol.md](docs/protocol.md) and
  [connection-spec.md](docs/connection-spec.md).
