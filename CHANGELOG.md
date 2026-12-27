# Changelog

## 1.0.1
### Fixed
- **Sonmol:** Home Assistant now waits 20 seconds after the meter is switched on before connecting. Connecting while
  someone was blowing could leave the meter unreachable, with its Bluetooth icon on, until it was switched off and on
- **Sonmol:** switching the meter off and on soon after a sync is noticed after 40 seconds of silence instead of 60

## 1.0.0
First release.

### Meters
- **Sonmol SMPF-2S:** collects the readings the meter has stored, and takes live results while connected
- **CMI Health SpiroLink:** takes each reading as it is blown, with the meter's own time
- Both are discovered automatically, through a local Bluetooth adapter or an ESPHome Bluetooth proxy

### People
- Add a person, and they get their own peak flow, FEV1, personal best, % of reference and zone, from their readings
  on every meter
- A meter can belong to one person or be shared. On a shared meter, pick the person before the blow (**Next reading
  is for (10 min)**) or after it (**Last reading belongs to**), or use the `peakflow.assign_reading` action
- Each person's last 20 readings, with the time each was taken, for a table on a dashboard

### Zones
- Green, yellow and red against the expected PEF you enter, or against the personal best
- Without an expected PEF there is no zone for a person's first four readings, because there is nothing to compare
  them with
- With two meters, each gets its own personal best once there are enough readings on it

### Safety
- A reading is saved before the meter is told to remove or forget it
- SpiroLink readings are only accepted if they arrive whole, with a checksum that fits
- The Sonmol's "delete all data" command cannot be sent

### Also
- Events `peakflow_reading` and `peakflow_reading_assigned` for automations
- Two example dashboards, single cards and a notification
