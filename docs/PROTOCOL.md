# Bluetooth protocol of MySmartBlinds motors

This describes how the integration talks to a blind. It applies to motors for horizontal blinds with hardware 13, protocol 3, Bluetooth firmware 2.00 and motor firmware 2.03. Hardware 12 with motor firmware 2.01 works in the same way as far as tested, but details may differ. Read the version of a blind before relying on it for others.

- All integers are little-endian.
- "2001 time" is a uint32 with the seconds since the start of 2001 in UTC, which is `unix - 978307200`.
- Angles go from 0 to 200, see [Angle](#5-angle-1403).
- Statements marked *(unconfirmed)* are likely, but should not be relied on.

A blind has two processors. The **Bluetooth chip** handles the connection, checks the key and keeps the settings in flash. The **motor controller** turns the slats, measures, and runs the clock, the schedule and energy savings.

## 1. Advertising

| Packet | Content |
|---|---|
| ADV_IND | Flags, complete local name `SmartBlind_DFU` |
| SCAN_RSP | 128-bit service UUID `00001400-1212-efde-1600-785feabcd123`, service data for UUID `0x0ADD` |

- The blind advertises every 40 ms, is connectable, and never stops.
- The state is **only in the scan response**, so it is received only while a scanner is active. A packet with a name but without service data means that the scan response was missed.
- Home Assistant merges the last scan response into later passive packets. Service data in an advertisement was therefore not necessarily received just now.

The service data has 8 bytes:

| Byte | Meaning |
|---|---|
| 0-5 | Bluetooth address, reversed |
| 6 | Bit 7 (`0x80`): paired. Bit 0 (`0x01`): the cord was just pulled, on unpaired blinds only |
| 7 | Last known angle, 0-200 |

**The angle is not proof that a move happened.** After the motor stops, it is the measured angle. But writing an angle stores the *requested* one there at once, where it stays until the motor reports. If the motor does not move, the blind broadcasts a position that it never reached.

**When the broadcast is updated**

- After every disconnect
- About every 15 minutes, counted from the last disconnect
- Not when the motor reports a move

The motor reports its position to the Bluetooth chip after every move, connected or not. Moves by cord or by the schedule therefore appear in the broadcast after up to about 15 minutes. A connection reveals the measured angle at once, and corrects the broadcast when it ends.

**Pulling the cord.** On an unpaired blind, exactly one pull sets bit 0 of byte 6 for 5 seconds. Two or three quick pulls do not count. A paired blind does not report pulls.

## 2. Characteristics

All UUIDs are `0000XXXX-1212-efde-1600-785feabcd123`, in the service `1400`. All characteristics can be read. Resolve them by UUID, because handles differ between blinds.

| UUID | Name | Write | Push | Length |
|---|---|---|---|---|
| 1401 | Name | yes | notify | 36 |
| 1402 | Status | yes | indicate | 8 |
| 1403 | Angle | yes | indicate | 1 |
| 1404 | Version | do not | indicate | 24 |
| 1405 | Clock | yes | notify | 6 |
| 1407 | Calibration commands | yes | both | 20 |
| 1409 | Key | yes | indicate | 7 |
| 140A | Calibration | no | indicate | 2 |
| 1501 | Schedule | yes | indicate | 72 |
| 1502 | Daylight saving time and location | yes | indicate | 12 |
| 1503 | Acknowledgements | no | indicate | 20 |
| 1603 | Energy savings | yes | indicate | 12 |
| 1651 | Measurements | no | indicate | 14 |

- Always write with response.
- The blind prefers a connection interval of 25-250 ms, a slave latency of 0 and a supervision timeout of 5 s. With latency 0, its radio wakes for every connection event, so holding a connection is expensive.
- A blind accepts one connection at a time.
- There is no Bluetooth bonding.

**Acknowledgements** arrive on `1503`. They begin with the short UUID of the characteristic, followed by a status, where 0 is success:

| Written | Acknowledgement |
|---|---|
| Angle | `03 14 00` |
| Clock | `05 14 00` |
| Schedule | `01 15 00` |
| Daylight saving time and location | `02 15 00` |
| Energy savings | `03 16 00` |

## 3. Unlocking

1. Enable indications on `1409`, `1402`, `1403`, `1651` and `1503`. Whatever is left off stays queued on the blind and arrives later, at a confusing moment.
2. Write `<6 key bytes> 01` to `1409`.
3. Bit 31 of the status means success, and bit 30 failure. **A successful write proves nothing.**

- The `01` at the end makes the blind send a snapshot of its state. It comes from the memory of the Bluetooth chip. The angle in it is current, because the chip asks the motor controller for it at the start of every connection. The first measurements are old, and fresh ones follow about 0.6 s after unlocking.
- Before unlocking, protected values read as `FF`, and writing one makes the blind disconnect (reason `0x13`).
- If the key is wrong and indications of `1409` are off, the blind stops sending anything. Always enable them first.

## 4. Pairing

- **The blind generates the key.** It cannot be derived from the address.
- An **unpaired** blind returns its key when `1409` is read. The key is the first 6 bytes. This does not require a pull of the cord, which only tells which blind the user means.
- **While unpaired, the blind generates a new key on every disconnect and restart.** Read the key and write it back with `01` **on the same connection**.
- The blind drops a connection that stays locked after about 150 s *(unconfirmed)*. Never wait for the user between reading and writing.
- The first successful unlock pairs the blind. After that, `1409` reads `FF` until the blind is unlocked, so **nobody can get the key from it without having the key already**. To find out whether a blind is paired, read `1409` before unlocking.
- If the connection drops before bit 31 of the status arrives, look at byte 6 of the broadcast. `0x80` means that the key was accepted.
- **The key is saved to flash only after the disconnect.** If the power fails before that, the blind is unpaired again and has another key. A second connection proves that it was saved.
- Several clients can use the same key.
- **A rejected key while bit 29 of the status is clear** means that the blind was reset, so no old key can work.

### Reset

If the key is lost, only a reset by hand helps. It deletes the key, the calibration, the schedule and energy savings.

1. Switch the blind off, hold the cord, and switch it on.
2. Keep holding for 4 to 5 seconds, until the light blinks slowly.
3. Let go within 5 seconds of that. Fast blinking confirms the reset. Holding on for longer cancels it.

A reset can also count as a pull of the cord. The blind then broadcasts "pulled" about one second after "not paired". Listen before the reset starts, because this lasts only 5 seconds.

### Backup of the MySmartBlinds app

A JSON file with `format` = `mysmartblinds-offline-backup`, `schemaVersion` = 1 and `user`. The blinds are in `user.rooms[].blinds[]` and `user.unassignedBlinds[]`:

| Field | Content |
|---|---|
| `name` | Name of the blind |
| `encodedMacAddress` | Base64 of the **reversed** address |
| `encodedPasskey` | Base64 of the key. If it has 7 bytes, drop the first one |

Schedules and energy savings belong to the rooms. The backup contains the keys that the app knows, so a blind that was paired elsewhere since then appears with a key that no longer works.

## 5. Angle, `1403`

One byte. **0 is closed with the slats down, 100 is open, and 200 is closed with the slats up.** "Down" and "up" refer to the edge that faces the room.

- **Check that the value is 0-200 before every write.** `F0` and `F1` step the motor, and `F2`, `F3` and `F4` **overwrite the calibration**.
- Do not invert it for reversed blinds. The motor controller does that.
- Reading it right after writing returns the *requested* angle.
- **The indication after a move means "stopped"**, and carries the measured angle. This is normally 1 step short of the request, and can be up to 4.
- The snapshot after unlocking contains an angle, too. Wait for it before writing. If it arrives after the write, it carries the *requested* angle and looks like the end of the move. It may never come, so use a short timeout. In that case, the end of the move has to be checked with another connection.
- The acknowledgement is `03 14 00 02 30 <angle>`. It means accepted, not moved. A blind that is not calibrated acknowledges a move and does nothing.
- Several moves on one connection work. A connection that drops after the acknowledgement does not mean that the move failed.
- A full move from 0 to 200 takes about 9 s. Moves by the schedule are slower.

## 6. Status, `1402`

A uint32:

| Bit | Meaning | Bit | Meaning |
|---|---|---|---|
| 0 | Reversed | 20 | The clock is set |
| 1 | Bonding | 21 | Switched off because of low voltage |
| 16 | Calibrated | 22 | The window is too warm (energy savings) |
| 17 | Has a solar panel (unreliable) | 23 | Energy savings moved the blind |
| 18 | Charging from the sun | 29 | Paired |
| 19 | Charging from USB | 30 / 31 | Key rejected / key accepted |

- Bit 17 can be clear while bit 18 is set.
- Bits 22 and 23 are not an alarm for overheated hardware.

**Commands** have 4 bytes and keep bit 0 of the last status:

| Command | Value | Use |
|---|---|---|
| Identify | `last & 1 \| 0x08` | Safe |
| Factory reset | `last & 1 \| 0x4000` | Needs an unlocked connection. Destructive |
| Calibrate | `0x04` | **Never send.** Deletes the calibration, but goes on reporting "calibrated" |
| Reset the key | `0x2000` | **Never send.** Offers a new key, which replaces the old one only if it is confirmed on the same connection |

**The motor controller can restart by itself** *(unconfirmed)*. The blind then reports no clock, and for up to about 15 seconds no calibration either, although that is intact. Read again before believing that the calibration is missing. The clock has to be set again.

## 7. Measurements, `1651`

| Offset | Type | Field | Unit |
|---|---|---|---|
| 0 | uint8 | Battery | % |
| 2 | uint16 | Battery voltage | mV *(unconfirmed)* |
| 4 | uint16 | Battery charge | Unknown |
| 6 | uint16 | Voltage of the solar panel | mV *(unconfirmed)* |
| 8 | **int16** | Temperature on the side of the window | 0.1 °C |
| 10 | **int16** | Temperature of the battery | 0.1 °C *(unconfirmed)* |
| 12 | uint16 | Light | Raw, not lux |

- All `FF` means that there is no value.
- **Without a clock, the blind does not measure temperatures**, and reports 0. This probably applies to the voltages and the light as well *(unconfirmed)*. The battery percentage is right all the same. Treat zeros as "not measured" if bit 20 of the status was clear when connecting.
- The battery percentage varies by a few points at the same voltage. Small changes do not mean that the battery is draining.

## 8. Version, `1404`

| Byte | Field |
|---|---|
| 6 | Hardware |
| 7 | Protocol |
| 10-11 | Motor firmware, major and minor |
| 14-15 | Bluetooth firmware, major and minor |

It is valid only if the hardware and both firmware versions are not zero. Otherwise, read it again after a moment.

Energy savings needs protocol 2, and calibration needs protocol 3 and a battery of at least 20%.

## 9. Clock, `1405`

| Byte | Field |
|---|---|
| 0-1 | Minute of the week, where Sunday 00:00 is 0 |
| 2, 3, 4 | Year - 2000, month, day |
| 5 | Seconds. Bit 7: daylight saving time is active now |

- All fields are in **local standard time**. Subtract daylight saving time first, even if that changes the date.
- Schedules do not run unless the clock is set. The same probably applies to energy savings *(unconfirmed)*.
- **The clock cannot be read back.** `1405` returns `FF` unless it was written on the same connection. Bit 20 of the status tells whether it is set.
- **Write `1502` first and the clock last.** The clock sets bit 20 and makes the motor controller plan the schedule again, with the new dates.
- **An event runs only if it is later than the current minute.** Writing the clock, the location or the schedule during the minute of an event skips it until its next day. If the clock was fast, correcting it can run an event twice.
- Writing the clock also advances a gradual move that is in progress.

Examples:

| Local time | Bytes |
|---|---|
| Wednesday, 2026-12-23 14:05:30, no daylight saving time | `2D 14 1A 0C 17 1E` |
| Sunday, 2026-07-05 01:30:15, daylight saving time | `1E 00 1A 07 05 8F` |

## 10. Daylight saving time and location, `1502`

`start month, 0, start day, start hour, end month, 0, end day, end hour, int8 latitude, int16 longitude (east is positive), int8 standard UTC offset in quarter hours`

- Zones without daylight saving time have zeros in bytes 0-7.
- The dates carry no year, so write them again at least once a year.
- **Bytes 1 and 5 select the format.** With 0, the next byte is the day of the month, which is what the integration writes. Otherwise they are the week of the month, counted from 1, and the next byte is the weekday, where 1 is Sunday. `03 02 01 02` is the second Sunday in March at 2:00.
- Some blinds hold weeks counted from 0. They change their clock on the wrong dates until `1502` is written again.
- The integration writes the hour after the change as the start hour, such as 3 in the United States. The blind compares it with standard time, so 2 may be more exact *(unconfirmed)*.

Examples:

| Place | Bytes |
|---|---|
| New York, with the changes of 2027 | `03 00 0E 03 0B 00 07 01 28 B6 FF EC` |
| Phoenix | `00 00 00 00 00 00 00 00 21 90 FF E4` |

## 11. Schedule, `1501`

A 2001 time, which says when it was saved, followed by a uint32 for each event. The time alone, 4 bytes, clears the schedule. When reading, `FFFFFFFF` marks the end.

| Bits | Field |
|---|---|
| 0-10 | Minute of the day |
| 11-14 | Gradual; write 1 |
| 15 | Follows the sun |
| 16-22 | Days, where bit 16 is Sunday |
| 23 | Enabled |
| 24-31 | Angle, 0-200 |

**Limits**

- **15 events.** A 16th is stored and can be read, but never runs.
- **64 runs a week.** Each enabled event counts once for each of its days, and daylight saving time takes up two. The blind silently ignores further ones.
- **A schedule with more than 4 events is longer than 20 bytes** and needs a long write. Only `1501` and `1401` accept those. Write `1502` and `1603` normally, or they never reach the motor controller.

**Behaviour**

- A gradual event moves at a constant rate of about 3 seconds for each step.
- An event that follows the sun is stored with its time on the 80th day of the year. The blind converts it every day, using the location in `1502`. [solar.py](../custom_components/mysmartblinds/blind/solar.py) explains how.
- After a shorter schedule is written, the end of a longer one can still follow it when it is read on the same connection *(unconfirmed)*. Compare only as many bytes as were written.
- An interrupted long write can leave a part of a schedule behind *(unconfirmed)*. Treat a record with the right time but other content as damaged.
- Reading the same bytes back does not prove that the motor controller has them. The acknowledgement is needed as well.

Example: open at 7:30 from Monday to Friday, saved at 2026-12-23T12:00:00Z → `40 EF DB 30 C2 01 BE 64`

## 12. Energy savings, `1603`

| Offset | Field |
|---|---|
| 0-3 | 2001 time at which it was saved |
| 4, 5 | Angles for "open" and "close" in the MySmartBlinds app |
| 6-7 | int16: temperature above which the blind moves, in 0.1 °C |
| 8 | Angle to which it moves |
| 9 | Bit 0: enabled. Bit 1: return afterwards |
| 10 | How far it has to cool down before the blind returns, in 0.1 °C: 30 |
| 11 | 0 |

- Always write all 12 bytes, because a write replaces the whole record.
- A record that was never saved is `FF FF FF FF 64 C8 96 00 FF FC 00 FF`, or `FF FF FF FF 64 C8` followed by six zeros. The time identifies both. Both are switched off.
- Only bit 0 of byte 9 tells whether it is enabled. To switch it off, change only that bit.

Example: enabled, returns, 32.0 °C → `40 EF DB 30 64 C8 40 01 C8 03 1E 00`

**What the blind does by itself**

1. Above the temperature, it moves to the angle, unless it is already closed further.
2. At 3.0 °C below the temperature, it returns to the last angle that was scheduled or requested, if bit 1 is set. If the motor controller has restarted in between, it no longer knows that angle.
3. A move by the user always wins, and lasts until the window has cooled down and warms up again.

- Raising the temperature far enough ends the condition at once.
- Switching it off while it is active does not move the blind, and leaves bits 22 and 23 of the status as they were. If bit 1 is clear, bit 23 stays set until the next move.
- Every write reaches the motor controller, even an identical one, which does not move the blind. Switching it off and on while the window is warm does.

## 13. What survives a loss of power

The Bluetooth chip keeps `1501`, `1502` and `1603` in flash, but **saves them only after the disconnect**. If the power fails before that, the earlier ones come back. The motor controller keeps the calibration in flash, and everything else in RAM.

| After | `1501`, `1502` and `1603` read | The motor controller has |
|---|---|---|
| A restart of the motor controller | Unchanged | The location and the schedule, which the Bluetooth chip sends again. No clock, and no energy savings |
| A loss of all power | What was saved | The same as after a restart: no clock, and no energy savings |
| A factory reset | Blank | Probably everything until its next restart *(unconfirmed)* |

After a restart, `1603` can therefore read "enabled" although energy savings is not running. Writing the same record again brings it back.

**"The clock is not set" means a restart only if this client has set the clock before.** Otherwise, the clock may never have been set, and setting it could start an old schedule.

## 14. Calibration, `1407`

Commands are `[command] [length] [payload]`. Positions are 0 for the direction, 1 for closed upwards, 2 for open and 3 for closed downwards.

| Bytes | Action | Reply |
|---|---|---|
| `60 01 pos` | Read a position | `60 02 pos value` |
| `61 02 pos value` | Save the current angle as a position, with the value 1 | `61 02 pos value` |
| `61 02 00 dir` | Direction for turning, **only during a calibration**: 0 is normal, 1 reversed | `61 02 00 dir` |
| `62 01 speed` | Turn, with an int8 as the speed in percent | `01 01 62` |
| `62 00` | Stop turning | `01 01 62` |
| `63 01 pos` | Move to a saved position | `01 01 63` |
| `64 00` | Delete the calibration | `01 01 64` |

- Subscribe with notifications. Each reply is sent once, and is lost if the radio is busy.
- Replies are filled up with `FF` to 20 bytes. Compare only their beginning.
- Unknown commands get no reply, so everything needs a timeout.
- `50` to `55` on this characteristic start firmware updates. **Never send them.** A failed one could make a blind unusable.

**Positions**

- Save closed upwards, closed downwards and open, in this order.
- **Once both ends are saved, the motor controller saves the middle itself** and sets bit 16 of the status. Saving the open position afterwards only corrects it. Confirm with `60 01 01`, `60 01 02` and `60 01 03`.
- Leave 2 seconds between saving two positions, because the motor controller erases a block of flash each time.
- **Never send the direction to a calibrated blind.** Open and closed would change places. Once all positions are saved, the motor controller works out the direction itself.
- After the calibration is deleted, the blind acknowledges moves and does nothing until it is calibrated again. It still reports angles, but they mean nothing.
- Moving to a position that is not saved is acknowledged, but does nothing.

**Turning**

- On a calibrated blind with bit 0 of the status clear, a positive speed raises the edge that faces the room. **Without a calibration, the direction depends on how the motor is mounted**, so the user has to check it.
- Once both ends are saved, the motor controller sets bit 0 if its counter is lower at closed upwards than at closed downwards. The bit can therefore change whenever a position is saved.
- Each command keeps the motor running for 0.3 seconds. Repeat it every 200 ms to go on.
- The motor needs about 0.6 seconds to get going, so short pulses hardly move the slats:

| Commands, 200 ms apart, then stop | Turns the slats by about |
|---|---|
| 8 at 100% | 31 of 200 steps |
| 3 at 100% | 4 to 6 steps |
| 3 at 40% | 1 step |

- **Turning does not stop at the ends**, whether they are saved or not.
- One indication of the angle follows each stop.

## 15. Name, `1401`

A 2001 time, followed by up to 28 bytes of UTF-8.
