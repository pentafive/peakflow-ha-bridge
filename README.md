<p align="center">
  <img src="https://raw.githubusercontent.com/pentafive/peakflow-ha-bridge/main/images/icon.png" width="160" alt="Peak Flow Meter">
</p>

# Peak Flow Meter for Home Assistant

[![GitHub Release](https://img.shields.io/github/v/release/pentafive/peakflow-ha-bridge)](https://github.com/pentafive/peakflow-ha-bridge/releases)
[![License](https://img.shields.io/github/license/pentafive/peakflow-ha-bridge)](LICENSE)
[![Tests](https://github.com/pentafive/peakflow-ha-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/pentafive/peakflow-ha-bridge/actions/workflows/tests.yml)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/pentafive)

A Home Assistant integration that reads every blow (peak expiratory flow and FEV1) straight from a
Bluetooth peak-flow meter. No phone app, no cloud: the readings stay in your Home Assistant.

| Meter | Status |
|---|---|
| **Sonmol SMPF-2S** (advertises as `HCF-xxxxxxxxxxxx`, phone app ePEF) | Works; tested on a real meter |
| **CMI Health SpiroLink** (phone app AsthmaGo) | Works; tested on a real meter |

Each was tested with one meter. If yours behaves differently, or you'd like another meter supported, please
[open an issue](https://github.com/pentafive/peakflow-ha-bridge/issues/new/choose).

Switch the meter on and use it as normal. Home Assistant spots it and connects through the nearest
Bluetooth adapter or ESPHome Bluetooth proxy.

## People
One meter can serve one person or several, and one person can use several meters.

- **Add a person** (Settings → Devices & services → Peak Flow Meter → Add → *Add a person*). Each
  person is a device of their own with peak flow, FEV1, last reading, personal best, % of reference
  and zone, worked out from their readings on every meter. Expected PEF and the zone thresholds are
  set per person.
- **A meter used by one person:** in the meter's settings set **Readings belong to** to that person.
  Every reading is theirs automatically. Tick *Also give this person the readings already stored*
  to hand over what the meter has collected so far.
- **A shared meter:** leave **Readings belong to** on *Nobody*. Readings arrive unassigned, and
  there are three ways to give one to a person:
  - before the blow: **Next reading is for (10 min)** on the meter's page. The pick lasts ten minutes, and ten
    more after each blow. It covers the blows taken in that time, also if they only arrive later;
  - after the blow: **Last reading belongs to** on the meter's page;
  - from an automation: the `peakflow.assign_reading` action, for example from a phone notification
    that asks whose reading it was.

A reading always stays stored with the meter it came from; giving it to someone only changes whose it
is, and you can change it again. Removing a person leaves their readings in place, unassigned.
**Removing a meter deletes its readings**, also from its people's figures. To stop using a meter but keep
its readings, disable it instead.

A person's sensors change when a reading is given to them, so a reading assigned an hour later shows
up in their history at that moment. The reading itself keeps the time it was taken (see the event below).

Without any people set up, nothing changes: the meter's own sensors show the last reading and its zone.

## How the Sonmol meter stores readings
Unsynced readings sit in a queue. The meter only ever shows the oldest one; syncing it removes it and
reveals the next. Readings that have been synced (by the phone app or by Home Assistant) are gone from
the meter. That gives two ways to use it:

- **Mark readings as synced on (default):** Home Assistant works through the whole queue each time it
  connects, saving every reading. The phone app won't get those readings.
- **Off (read-only):** Home Assistant only sees the oldest unsynced reading, plus every blow live
  while it is connected (turn on "Stay connected"). Nothing changes on the meter, so the phone app
  still syncs everything.

## Settings
| Setting | Default | What it does |
|---|---|---|
| Mark readings as synced on the meter | on | On: Home Assistant owns syncing and takes each reading off the meter once it is stored; the phone app won't get those readings. Off: read-only |
| Readings belong to | Nobody | The person every reading on this meter is given to (see People) |
| Stay connected for live results | off | Sonmol only; Home Assistant always stays connected to the SpiroLink until you switch it off, because it sends readings as they are taken. On: each blow appears about 13 s later; after 45 s without a blow Home Assistant lets go so the meter can sleep (later if someone is picked under "Next reading is for"). The phone app can't connect while Home Assistant holds the link. Off: Home Assistant reads and lets go straight away. Either way, after letting go it leaves the meter alone until it has been silent for 40 seconds (asleep, switched off, or connected to the app), then connects the next time the meter is switched on. Switching it off and on more quickly than that isn't noticed; press **Sync now** |
| Expected PEF | 0 (use personal best) | Reference for the zones. Set per person; a meter's own value is used for readings nobody owns |
| Green / yellow zone from | 80 % / 50 % | Zone thresholds, per person or per meter as above |
| Personal best over the last | 365 days | 0 = all time |
| Set the meter's clock when it connects | on | Keeps the meter's timestamps right. Sonmol only; the SpiroLink's clock is always set |
| Send the expected PEF to the meter | off | Writes your expected PEF to the meter |

> Not a medical device. The numbers are only as good as the meter and your technique, and the
> zones are a convenience, not medical advice. Follow the action plan from your doctor.

## What you get
| Entity | Notes |
|---|---|
| Peak flow | L/min, latest reading |
| FEV1 | litres, latest reading |
| Last reading | when the latest reading was taken, by the meter's own clock; when it arrived, if that time isn't known |
| Personal best | highest peak flow over the last 365 days (configurable; 0 = all time) |
| Peak flow of reference | latest peak flow as a whole % of the reference, rounded down (attribute `reference_pef`) |
| Zone | green / yellow / red; unknown until there is something to compare with (see Zones) |
| Last reading belongs to, Next reading is for (10 min) | selectors on a meter, once at least one person is set up |
| Connected | diagnostic: Home Assistant is linked to the meter right now |
| Unsynced readings, Last sync | diagnostic |
| **Sync now** (button) | sync straight away; connects first if the meter is on but not connected |

The button is only available while the meter is switched on and in range (an advertisement heard in
the last 15 seconds).

The meter's sensors show the last reading taken on it, whoever blew it; its zone and % use the
owner's reference once the reading belongs to someone. Each person has the same sensors for their own
readings, plus a count.

The count (*Readings*) has an attribute `recent`: the person's last 20 readings, each with the time it
was taken, peak flow, FEV1, %, zone, meter and `reading_id`. Home Assistant's own charts show a
reading at the time it *arrived*, which can be hours later for a meter that stores readings, so use
this list when the time matters. A reading without a usable time is counted but not listed.

## Dashboard
![Peak flow dashboard for two people, with made-up readings](images/dashboard-main.png)

Two ready-made views, both needing the cards Mushroom and mini-graph-card from the Marketplace:

- [One person, one meter](examples/home_assistant_dashboard.yaml)
- [Two people, two meters](examples/home_assistant_dashboard_family.yaml) (the picture, with made-up readings)

[Dashboard examples](docs/wiki/Dashboard-Examples.md) has the setup steps, a phone picture, single
cards and a notification.

Each new reading also fires an event, `peakflow_reading`, with `measured_at` (meter clock, or empty
if unknown), `received_at`, `pef`, `fev1`, `source` (`live` or `sync`), `person` (name, or empty),
`percent` and `zone` (for that reading, against its owner's reference), `reading_id` and `model`.
Giving a reading to someone fires `peakflow_reading_assigned` with the same fields.

An automation that asks whose reading it was can answer with the action:

```yaml
action: peakflow.assign_reading
data:
  person: Alex            # a person's name; leave empty to unassign
  reading_id: "{{ trigger.event.data.reading_id }}"   # optional: defaults to the newest reading
```

Peak flow is always shown in L/min, the clinical unit, whatever unit system Home Assistant uses.

## Zones
The reference is the **expected PEF** you enter in the options, for example one from your doctor.
If you don't set one, it's your personal best:

- **Your first four readings have no zone.** A first blow would always be 100 % and green, even on a bad
  day. The zone appears with the fifth reading in the personal-best period, or as soon as you enter an
  expected PEF.
- **On a second meter** your best over all meters counts at first. Once you have five readings on that meter,
  spread over at least 14 days, your best on that meter takes over, because two meters can give different
  numbers for the same lungs.

A personal best only tells you how you compare with yourself: if you start during a bad spell, it is too low.
An expected PEF from your doctor is the better reference.

The *Personal best* sensor shows the best over all meters. Its attribute `per_meter` has the best on each
meter, and `in_use` says whether that one counts yet.

The default bands are the common action-plan ones: green from 80 %, yellow from 50 %, red below. You can
change both thresholds.

## Automations
A message when someone's reading is in the yellow or red zone:

```yaml
triggers:
  - trigger: event
    event_type: [peakflow_reading, peakflow_reading_assigned]
conditions: "{{ trigger.event.data.person and trigger.event.data.zone in ['yellow', 'red'] }}"
actions:
  - action: notify.notify
    data:
      message: >-
        {{ trigger.event.data.person }}: {{ trigger.event.data.pef }} L/min,
        {{ trigger.event.data.zone }} zone
```

Other ideas: a reminder when *Last reading* is more than a day old, or a phone message that asks whose
reading it was on a shared meter.

## Install
Requires Home Assistant 2026.11.3 or newer with working Bluetooth: a local adapter or an ESPHome
Bluetooth proxy within range of where you use the meter. The meter's transmitter is weak, so put
a proxy close to it.

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=pentafive&repository=peakflow-ha-bridge&category=integration)

- **Marketplace:** use the button above, or add this repository there as a custom repository, then install
  **Peak Flow Meter**.
- **Manual:** copy `custom_components/peakflow` into your `config/custom_components/` folder and restart.
<!-- ha-marketplace:exclude-end -->

Then switch the meter on. Home Assistant should offer it under Settings → Devices & services.
If it doesn't, add **Peak Flow Meter** there while the meter is on.

Other devices can look like a SpiroLink over Bluetooth. Only add it if the name shown matches yours.

[![Open your Home Assistant instance and start setting up Peak Flow Meter.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=peakflow)

### Remove
Under Settings → Devices & services → Peak Flow Meter, delete each meter and person from its three-dot menu.
**This deletes the stored readings.** Then remove **Peak Flow Meter** from the Marketplace, or delete
`custom_components/peakflow`, and restart.

## Good to know
- **SpiroLink:** switch it on within range before you blow. A reading taken while it isn't connected can be
  lost, and the AsthmaGo app can't connect while Home Assistant is. Switch the meter off when you're done.
- The notes below describe the Sonmol meter.
- Switch the meter on and blow straight away: Home Assistant waits 20 seconds after it appears before connecting.
  A connection attempt during a blow can leave the meter unreachable, with its Bluetooth icon on. If that happens,
  switch it off and on again; readings already taken are normally still on the meter.
- In read-only mode Home Assistant sees a reading only if it reaches the meter before the phone app syncs
  it: switch the meter on near Home Assistant first, then use the app.
- The meter takes one connection at a time. While Home Assistant is connected, the ePEF app can't
  connect; with "Stay connected" off, Home Assistant lets go after reading.
- The meter only advertises while it's on, so Home Assistant only connects then. Readings taken
  out of range are collected the next time the meter is switched on within range.
- Readings are saved to disk before the meter is told they're synced; if saving fails, nothing is
  marked synced, the meter keeps them, and Home Assistant tries again 30 seconds later.
- The newest 5,000 readings of each meter are kept, about seven years at two a day.
- Home Assistant sends the meter one command at a time, with short pauses,
  finishing with "end of sync". If it can't connect or a session fails, it waits longer each time, up to 5 minutes.
- A reading whose meter clock can't be trusted (not set, or far ahead) keeps its values but no time; it
  never becomes the latest reading. Keep "Set the meter's clock" on to avoid this.
- A live result and the meter's stored copy of the same blow are one reading, timestamped by the
  meter. Two blows with the same numbers are still two readings.
- When the clocks go back, a blow in the hour that happens twice is taken to be in the one closest to when
  the reading arrived.
- The meter has no battery level that the app or this integration can read.
- The meter has a "delete all data" command; this integration cannot send it.

## Troubleshooting
- **The meter isn't found:** switch it on close to the adapter or proxy. It must be one that can *connect*,
  not only listen, and nothing else may be connected to the meter.
- **A reading is missing:** with a Sonmol switched on, wait half a minute, then press **Sync now**. If it still
  shows its Bluetooth icon but doesn't sync, switch it off and on. For a SpiroLink, wait until
  **Connected** is on before you blow, and leave it on for half a minute after.
- **A reading has nobody's name on it:** see [People](#people).
- **No zone or %:** see [Zones](#zones).

To report a problem, turn on debug logging for `custom_components.peakflow` to see every frame exchanged with the meter.
The diagnostics download also contains the last 100 frames, without the meter's id.

They contain your readings, so check them before you share them.

## Privacy
Your readings never leave your Home Assistant. See [SECURITY.md](SECURITY.md) for where they are kept and who can see them.

## Contributing
Bug reports, and people who can test another meter, are very welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

This project is not affiliated with or endorsed by Sonmol or CMI Health. Their names are used only to say
which meters work.

## License
[MIT](LICENSE)
