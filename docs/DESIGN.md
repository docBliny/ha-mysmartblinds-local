# How the integration is designed

This explains the decisions behind the code, for people who want to change it. [PROTOCOL.md](PROTOCOL.md) describes what is sent over Bluetooth.

## The main goal: spare the batteries

A connection costs far more than listening. Blinds broadcast their angle, so the position needs no connection. Home Assistant connects only for these reasons:

| Reason | How often |
|---|---|
| Someone moves the blind or changes a setting, or presses Refresh or Identify | On demand |
| Regular check of battery, temperature, status and settings | 6 hours after the last contact, or a day if the battery is low |
| The clock | During one of the above: once a week, and after a change of location or time zone. When daylight saving time begins or ends, the regular check is moved to 2 to 10 minutes after that |
| Setup and calibration | When the user starts them |

A restart or reload never causes a connection. An overdue check waits for a random 5 to 30 minutes. Tests guard these promises.

## Position

- **After a move by Home Assistant**, the position comes from the "stopped" report of the blind, on the same connection. The broadcast is not proof, because a blind broadcasts the requested angle as soon as it receives it.
- **After any other move**, it comes from broadcasts. A blind refreshes them every 15 minutes, and Home Assistant scans actively for 30 seconds every 5 minutes, so this takes up to 20 minutes.
- **Only fresh packets count.** Home Assistant merges old scan responses into new packets, so an old angle can look new. The coordinator therefore looks into the raw data of each packet. A local adapter provides none, so there the angle must have changed, or the adapter must have been scanning actively for a while.
- **Only the blind's own broadcasts count.** A scanner sometimes attributes the scan response of a blind to another device. The response contains the address of the blind, so it is ignored if that is not the sender. A device that was discovered only because of such a response is not offered as a blind.

## Layers

| Part | Task |
|---|---|
| `blind/` | The protocol, without any Home Assistant imports: codecs, sessions, retries, calibration and the rules for stored settings |
| `coordinator.py` | One per blind: broadcasts, the time of the next check, stored state and repairs |
| `config_flow.py`, `importer.py`, `pairing.py`, `keys.py` | Adding blinds, calibration, and keeping keys safe |
| The platforms, `services.py` | Entities and actions |
| `tests/blind/simulator.py` | A simulated blind that behaves like a real one, including its faults |

## Connections

- A blind accepts one connection at a time. A small limit is shared by all blinds, because proxies have few slots.
- **The newest move wins.** Dragging a slider sends only the last position.
- **A move can be repeated safely**, because it is an absolute position. It is repeated once, and only if the blind stopped somewhere else.
- A weak signal gets more attempts, while a low battery gets fewer.
- Only the status bit for a wrong key leads to a request for a new key, and only after two connections agree. A lost connection never does.

## Nothing may require a restart

Any exception, Bluetooth failure or bad data may affect one operation on one blind, and the next one starts clean. So:

- Every Bluetooth call and every operation has a time limit.
- There are no long-running workers, and no connection or device object is kept between operations.
- `blind/client.py` translates all library errors into its own. Each entry point also catches what nobody foresaw, and logs it.
- Setup does no Bluetooth work, and unloading always succeeds.
- Decoders check length and range. A bad value counts as missing.

The tests make the simulated blind fail at every step with every kind of error, and then expect the next command to work.

## Settings stored on the blind

A blind runs its schedule and energy savings by its own clock, and forgets the clock when it loses power.

- **Old settings never start without permission.** If the clock is not running, and setting it would start a schedule or energy savings that Home Assistant does not know, it asks first.
- The clock is written last, because it is what starts everything else.
- Home Assistant remembers what it wrote. It can tell a change made in the app from an old copy that the app wrote back, and from settings lost with the power.

## Keys

A blind reveals its key only until it is paired. If the key is lost, only a reset helps, and that deletes the calibration.

- When pairing, the key is on the disk before the blind learns that it was received.
- Keys of removed blinds are kept, and tried again if the blind comes back.
- Keys and addresses never appear in logs, errors or diagnostics. Bluetooth libraries write addresses into their errors, so those are masked.

## Decisions

| Decision | Reason |
|---|---|
| One config entry for each blind | As in the Bluetooth integrations of Home Assistant. Each has its own key, options and repairs |
| 0% is closed downwards, 50% open and 100% closed upwards | The scale of the blind, which closes at both ends |
| Only the actions for the tilt | The blind cannot be raised or lowered, so the controls show only what it can do |
| Schedules are actions, not entities | A blind replaces the whole table with each write |
| No firmware updates | A failed one could ruin a blind, and nobody could repair it |

## Not supported

- Tilting roller shades, which use another, encrypted protocol
- The hub and the wall switches
- Rooms. Use areas and groups of Home Assistant instead
