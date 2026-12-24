<img src="docs/images/icon.svg" alt="" width="96" align="right">

# MySmartBlinds Local for Home Assistant

A local Home Assistant integration for MySmartBlinds motors. It talks to each blind directly over Bluetooth, without a cloud service or a hub.

- **Move blinds** from dashboards and automations, at any tilt from closed downwards to closed upwards
- **See their position** without draining the batteries, also after a move by cord, by the app or by a schedule
- **Watch** battery, temperature and charging, with a repair notice when a blind needs attention
- **Set up** new blinds from pairing to calibration, or import the blinds that you use with the app
- **Change** the schedule and the energy savings that a blind runs by itself, even while Home Assistant is off

**Early version.** Gradual events and events that follow the sun have not been tested on a real blind.

## Supported devices

| Device | |
|---|---|
| MySmartBlinds motors for horizontal blinds, as a kit or built into the blind | Supported. Tested with hardware 12 and 13, motor firmware 2.01 and 2.03, and Bluetooth firmware 2.00 |
| MySmartBlinds tilting roller shades | Not supported. They use another, encrypted protocol |
| MySmartBlinds hub and wall switches | Not supported, and not needed |

## Requirements

- Home Assistant 2026.12 or newer
- A Bluetooth adapter or an [ESPHome Bluetooth proxy](https://esphome.io/projects/?type=bluetooth) near the blinds. Leave its scanning mode on Auto, because passive scanning never reveals a blind's position.
- For blinds that you already use: a backup from the MySmartBlinds app, which contains their keys. New blinds and blinds that you reset do not need one

## Installation

<!-- ha-marketplace:exclude-start -->
1. Open this repository in the Marketplace of Home Assistant, and download it. If the button does not work, open **Settings > Marketplace**, choose **Add from link**, and enter `docBliny/ha-mysmartblinds-local`.

   [![Open this repository in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=docBliny&repository=ha-mysmartblinds-local&category=integration)

   Without the Marketplace, copy the folder `custom_components/mysmartblinds` from the latest release into the `custom_components` folder of your Home Assistant configuration.
   <!-- ha-marketplace:exclude-end -->
1. Restart Home Assistant.
1. Close the MySmartBlinds app, and stop any other software that controls the blinds. A blind accepts only one connection at a time.
1. Go to **Settings > Devices & services > Add integration** and choose **MySmartBlinds Local**.
1. Choose how to add your blinds, as described below.

## Adding blinds

Each blind protects itself with a key. It gives this key away only once, to whoever pairs it first.

### Blinds that you already use

1. In the MySmartBlinds app, open its help and choose **Move or Back Up Your Data**. Save the backup where you can reach it from Home Assistant. This needs the version of the app that works offline.
2. In Home Assistant, choose **Import a backup of the MySmartBlinds app**, and upload the file.
3. Choose the blinds. Home Assistant then checks their keys. The blinds do not move, and the app can go on using them.

Home Assistant reads only the names, addresses and keys, and deletes the uploaded file right away. **Keep your own copy private and safe.** Whoever has it can control your blinds, and a blind never reveals its key again.

If you know the address and the key of a blind from elsewhere, choose **Enter an address and key** instead.

### New blinds, and blinds that you reset

1. Charge the blind, and lower it completely.
2. Choose **Pair a new or reset blind**, and pull the cord once, briefly. If nothing happens within 10 seconds, pull it once more.
3. Check that Home Assistant has found the right blind, and give it a name. Leave its batteries connected until it has been added.
4. The calibration opens by itself. Follow its steps.

**Only Home Assistant has the key of such a blind.** Make a backup of Home Assistant after you add it, and keep it somewhere else. Without the key, you have to reset and calibrate the blind again. The MySmartBlinds app cannot use the blind any more.

### Calibration

A blind has to learn where its slats are closed and where they are open. Before that, it does not move. To start the calibration yourself, open **Settings > Devices & services > MySmartBlinds Local**, choose **Configure** for the blind and then **Calibrate the blind**.

- **Correct the saved positions** changes only what you save. The blind remains usable.
- **Set all positions** replaces everything as soon as you save the first position. Finish all steps then, because the blind cannot move before that.

Stay at the window. The buttons turn the slats without stopping at the ends. If you press nothing for two minutes, Home Assistant disconnects to save battery, and you can go on from the same step. The battery needs at least 20%.

### A lost key

Look for the key first, for example in an old backup of the app or of Home Assistant. Home Assistant also remembers the keys of all blinds that it has paired and of those that you removed from it. It shows such a blind as discovered, and you can leave the field for the key empty.

If it is gone, you have to reset the blind. **This deletes its calibration, schedule and energy savings.** To keep its schedule, run the `mysmartblinds.get_schedule` action first and save the result.

For a blind that is not in Home Assistant, first choose **Add integration > I have lost the key of a blind** and submit, so that Home Assistant is listening when the reset ends. Then reset the blind:

1. Switch the blind off, or disconnect its batteries.
2. Pull the cord and hold it.
3. Switch the blind on while you hold the cord.
4. After about 5 seconds, its light starts to blink slowly. Let go of the cord right then. If you hold it for 5 more seconds, nothing is reset.
5. The light blinks quickly to confirm the reset.

Home Assistant then finds the blind by itself. If nothing happens within 15 seconds, pull the cord once, briefly. Go on as described above for new blinds.

If the blind is in Home Assistant already, open its menu, choose **Reconfigure** and then **Reset the blind and pair it again**. Submit only after the reset. The blind keeps its name, history and automations.

## Usage

Each blind is a cover with a tilt from 0% to 100%. It is open at 50% and closed at both ends: at 0% the edge of each slat that faces the room points down, and at 100% it points up. The options of each blind set which position **Open** uses and which way **Close** turns.

**Actions.** The blinds only tilt, so use the actions for the tilt:

| Action | What it does |
|---|---|
| `cover.open_cover_tilt` | Opens the slats |
| `cover.close_cover_tilt` | Closes the slats |
| `cover.toggle_cover_tilt` | Closes open slats, and opens closed ones |
| `cover.set_cover_tilt_position` | Tilts the slats to any position |

The actions for raising and lowering, `cover.open_cover`, `cover.close_cover` and `cover.toggle`, do not work with these blinds. If an action names a blind together with other covers, the whole action fails, so give the blinds an action of their own. An action for a whole area leaves the blinds out.

**Voice assistants and Apple Home.** Alexa can open, close and tilt the blinds. Assist and Google Assistant only know the actions for raising and lowering, so they cannot move them. Apple Home always shows the blinds as closed and only offers the tilt.

**On a dashboard.** A tile card can show a slider and buttons for the tilt:

```yaml
type: tile
entity: cover.kitchen
features:
  - type: cover-tilt-position
  - type: cover-tilt
```

**When positions update.** A move from Home Assistant shows its result at once. Moves by cord, by app or by a schedule stored in the blind appear within about 20 minutes, without a connection. To check a blind right away, press **Refresh** on its device page or call the `homeassistant.update_entity` action.

**Sensors.** Battery, temperature and the status sensors come from the last connection, so they can be hours old. **Last contact** shows how old. Voltages, light, battery temperature and signal strength are switched off at first; you can enable them on the device page.

**Battery.** Every connection uses battery, so Home Assistant connects only to move a blind, when you ask for an update, and otherwise every 6 hours. Restarts never cause a connection. At 15% or less, it checks once a day.

**The clock of a blind.** Blinds run their own schedule and energy savings by an internal clock, which Home Assistant sets once a week during a regular check. If that would start an old schedule or old energy savings, Home Assistant asks you first, under **Settings > Repairs**. After a change to or from daylight saving time, a schedule may run an hour off, or skip an event, for about 10 minutes, or longer if the blind cannot be reached then.

**An empty battery.** A blind that loses all power forgets its clock and stops its energy savings. The next check brings back the clock, the schedule and the energy savings. Events that were due meanwhile are not made up for.

**A new key.** If a blind was reset or paired again, Home Assistant asks for its new key, or pairs it again. If you paired it with the app, make a new backup there and upload it. You can also start this yourself: open the menu of the blind under **Settings > Devices & services > MySmartBlinds Local** and choose **Reconfigure**.

## Schedules

A blind can store up to 15 events and run them by itself, even while Home Assistant is off. **For most purposes, a normal automation is simpler.** Use only one of the two for each blind, or they will work against each other. To use automations, [clear the schedule](#clear-a-schedule) first.

Three actions handle the stored schedule. Choose the blind's cover, its device or an area as the target.

| Action | What it does |
|---|---|
| `mysmartblinds.get_schedule` | Returns the events in the form that `set_schedule` takes. It connects only if the schedule is not known yet, or with `refresh: true` |
| `mysmartblinds.set_schedule` | Replaces the whole schedule |
| `mysmartblinds.clear_schedule` | Removes all events |

To run one by hand, go to **Settings > Tools > Actions**, which only administrators see. Search for **MySmartBlinds Local**, choose the action and the blind, and select **Perform action**. You can fill in the form, or switch to YAML mode and paste an example from below. Replace the names of the blinds with your own.

[![Open the actions in Home Assistant](https://my.home-assistant.io/badges/tools_actions.svg)](https://my.home-assistant.io/redirect/tools_actions/)

If an action ends without an error, the blind has confirmed the change. The blind does not move until the next event is due.

### See a schedule

```yaml
action: mysmartblinds.get_schedule
target:
  entity_id: cover.kitchen
data:
  refresh: true
```

The response lists the events of each blind. An empty list means that nothing is scheduled:

```yaml
cover.kitchen:
  running: true
  events:
    - time: "07:30"
      days: [monday, tuesday, wednesday, thursday, friday]
      tilt_position: 50
      enabled: true
      gradual: false
      follow_sun: false
```

`running` tells whether the clock of the blind is set, so that events can run. The sensor **Schedule running** is on only if there are events as well.

### Set a schedule

This opens the blind at 7:30 on working days and at 9:00 on weekends, and closes it every day around sunset. Replace `16:45` with the time at which the sun sets **today** where you live:

```yaml
action: mysmartblinds.set_schedule
target:
  entity_id: cover.kitchen
data:
  events:
    - time: "07:30"
      days: [monday, tuesday, wednesday, thursday, friday]
      tilt_position: 50
    - time: "09:00"
      days: [saturday, sunday]
      tilt_position: 50
    - time: "16:45" # Replace with the time of today's sunset
      tilt_position: 0
      follow_sun: true
```

| Field | Meaning |
|---|---|
| `time` | Hours and minutes in quotes. Without the quotes, YAML may read a number |
| `tilt_position` | 0 to 100, as for the cover |
| `days` | Every day if left out |
| `follow_sun` | `time` is what applies today. From then on, the event moves with the sun. One at sunset stays at sunset, while one at midday hardly changes |
| `gradual` | Tilts very slowly, about 10 minutes from one end to the other |
| `enabled` | `false` keeps an event without running it |

A blind moves at most 62 times a week by itself. An event on five days counts as five. An event in the very minute in which you save a schedule runs only the next time it is due.

### Change a schedule

`set_schedule` always replaces all events. To change, add or remove some of them, get the schedule with **Refresh** switched on, copy `events` from the response, change it, and set it again right away. Do not keep a response with `follow_sun` for months, because its times are those of the day you got it.

To pause an event without losing it, set it again with `enabled: false`.

A script can do this too. The one below copies the schedule of one blind to two others, and replaces theirs. It fails if there are no events to copy. It has several steps, so it does not work on the page for actions. Create a script under **Settings > Automations & scenes > Scripts**, choose **Edit in YAML**, and paste it there:

```yaml
sequence:
  - action: mysmartblinds.get_schedule
    target:
      entity_id: cover.kitchen
    data:
      refresh: true
    response_variable: schedules
  - action: mysmartblinds.set_schedule
    target:
      entity_id:
        - cover.bedroom
        - cover.office
    data:
      events: "{{ schedules['cover.kitchen']['events'] }}"
```

### Clear a schedule

This removes all events from two blinds. They stay where they are, and energy savings goes on working:

```yaml
action: mysmartblinds.clear_schedule
target:
  entity_id:
    - cover.kitchen
    - cover.bedroom
```

If you still use the MySmartBlinds app with these blinds, delete the events there as well, because [the app can write back its own copy](#together-with-the-mysmartblinds-app). The app keeps one schedule for each room, so this can also affect the other blinds in that room.

## Energy savings

The blind can close by itself when the window gets warm, and return when it has cooled down by 3 °C. These settings are on its device page:

| Setting | Meaning |
|---|---|
| Energy savings | Switches the feature on or off |
| Energy savings temperature | Above this, the blind moves. 24 to 40 °C |
| Energy savings position | Where it moves to |
| Energy savings return to position | Whether it goes back afterwards |

- Changing these settings does not move the blind. If energy savings has closed it already, switching the feature off does not open it.
- If you move the blind while the window is warm, it stays where you put it until the window has cooled down and heats up again.
- Each change needs a connection. Changes made at the same time, such as those in a scene, share one.
- **Energy savings active** shows whether the feature is what holds the blind in its position, as of the last connection.

## Examples

Close the blinds that get the evening sun, 30 minutes before sunset:

```yaml
triggers:
  - trigger: sun
    event: sunset
    offset: "-00:30:00"
actions:
  - action: cover.close_cover_tilt
    target:
      area_id: living_room
```

Tilt the blinds of the office for some light without glare, on working days:

```yaml
triggers:
  - trigger: time
    at: "09:00:00"
conditions:
  - condition: time
    weekday: [mon, tue, wed, thu, fri]
actions:
  - action: cover.set_cover_tilt_position
    target:
      entity_id: cover.office
    data:
      tilt_position: 25
```

One command for several blinds is enough. Home Assistant moves a few at a time, and tries again by itself if a blind does not answer. Automations that repeat a command to be safe cost battery.

## Together with the MySmartBlinds app

You can go on using the app. Home Assistant picks up changes made in it at the next check. There is one exception: the app writes back its own copy when you open a room, even if that copy is older. If Home Assistant had replaced those settings, it restores its own at the next check, up to 6 hours later. To keep the app's version, change something in the app and save it.

## Known limitations

- Moves that Home Assistant did not make appear only after up to about 20 minutes.
- Home Assistant and the app cannot be connected to the same blind at the same time.
- Shelly and SMLIGHT Bluetooth proxies can hear blinds, but cannot control them, because they do not make connections.
- There are no firmware updates, and no rooms. Use the areas and groups of Home Assistant.
- A blind reports light only as a raw number without a unit.

## Troubleshooting

| Problem | What to do |
|---|---|
| "Weak signal" under Repairs, or moves often fail | Put an ESPHome Bluetooth proxy closer to the blind. The signal strength sensor shows the effect. Below about -90 dBm, blinds are unreliable |
| "The position is not updated" under Repairs | Set the scanning mode of the adapter or proxy named there to Auto |
| "Could not reach" | Close the MySmartBlinds app, and stop any other software that controls the blinds. A blind accepts one connection at a time |
| A stored schedule does not run | Look at **Schedule running** and under **Settings > Repairs**. Home Assistant also needs to know your location and time zone |
| "Is not calibrated" under Repairs, or "cannot move until it has been calibrated" | Open the repair and follow the steps |
| Nothing happens when you pull the cord | Only a blind that is new or was reset reports this. Charge it, and check that the adapter or proxy near it does not only scan passively |
| "Is being calibrated" | Someone has the calibration open. It ends two minutes after the last button press |

To report a problem, open the blind under **Settings > Devices & services > MySmartBlinds Local** and choose **Download diagnostics**. It contains no keys, addresses, names or coordinates. Home Assistant adds details of your system, including your time zone and a list of your custom integrations.

## Removal

1. Under **Settings > Devices & services > MySmartBlinds Local**, open the menu of each blind and choose **Delete**.
2. Remove MySmartBlinds Local where you installed it, or delete the folder `custom_components/mysmartblinds`. Then restart Home Assistant.

A removed blind stays paired, and goes on running its own schedule. Home Assistant keeps its key in its private storage, because a paired blind never reveals it again. Adding the blind back does not require the key.

## Development

Requires Python 3.14.2 or newer.

```bash
python3.14 -m venv .venv
.venv/bin/pip install --group dev
.venv/bin/ruff format --check . && .venv/bin/ruff check . && .venv/bin/mypy
.venv/bin/pytest -n auto --cov
```

[docs/DESIGN.md](docs/DESIGN.md) explains how the integration is built, and [docs/PROTOCOL.md](docs/PROTOCOL.md) how the blinds talk.

This project is not affiliated with, or supported by, the makers of MySmartBlinds. The name belongs to its owner, and is used here only to say what this works with.
