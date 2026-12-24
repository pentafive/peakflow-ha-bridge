# Dashboard examples

The readings in the pictures are made up.

## Full dashboards

| File | For |
|---|---|
| [`home_assistant_dashboard.yaml`](../../examples/home_assistant_dashboard.yaml) | One person, one meter |
| [`home_assistant_dashboard_family.yaml`](../../examples/home_assistant_dashboard_family.yaml) | Two people sharing two meters |

![Dashboard for two people](../../images/dashboard-main.png)

On a phone, *Take a reading* comes first in the family view, so you can pick the person before the blow:

<img src="../../images/dashboard-phone.png" width="300" alt="The top of the family dashboard on a phone">

### Setup
1. Install **Mushroom** and **mini-graph-card** from the Marketplace (Settings → Marketplace).
2. In the integration, add a person for everyone who uses a meter.
3. Open a dashboard, edit it, add a view, choose *Edit in YAML* and replace everything there with the file.
4. Replace the names as described at the top of the file.

### Good to know
- A person's gauge and 10-day chart appear with their fifth reading, or with the first one if you entered an
  expected PEF for them. Before that there is nothing to compare a reading with.
- A warning appears above the gauge while the person's last reading is in the yellow or red zone.
- The charts show a reading at the time it *arrived*, and days without a reading repeat the last value.
  The table shows when each reading was really taken.
- The colors on the gauge and in the 10-day chart change at 50 and 80 %. If you set other zones for a
  person, change those numbers in the file too.

## Entity IDs

| What | Example |
|---|---|
| A person's sensors | `sensor.alex_peak_flow`, `sensor.alex_zone`, `sensor.alex_peak_flow_of_reference` |
| A person's recent readings | attribute `recent` of `sensor.alex_readings` |
| A Sonmol meter | `sensor.sonmol_peak_flow`, `select.sonmol_next_reading_is_for` |
| A SpiroLink | `sensor.spirolink_peak_flow`, `select.spirolink_next_reading_is_for` |

## Single cards

These use only cards that come with Home Assistant.

### Gauge
```yaml
type: gauge
entity: sensor.alex_peak_flow_of_reference
name: Alex
min: 0
max: 120
needle: true
segments:
  - from: 0
    color: "#f44336"
  - from: 50
    color: "#ff9800"
  - from: 80
    color: "#4caf50"
```

### Recent readings
```yaml
type: markdown
content: |
  | Taken | L/min | FEV1 | Zone | Meter |
  |:--|--:|--:|:--|:--|
  {% for r in (state_attr('sensor.alex_readings', 'recent') or [])[:10] %}| {{ as_timestamp(r.time) | timestamp_custom('%b %-d, %H:%M') }} | {{ r.pef }} | {{ r.fev1 }} | {{ r.zone }} | {{ r.meter }} |
  {% endfor %}
```

## Notification
This tells you when a person's reading is in the yellow or red zone. On a shared meter that is only known once
the reading has been given to someone, so it listens for that too. Replace `notify.notify` with your phone's
notify action. (Without any people set up, leave out the first condition.)

```yaml
alias: Peak flow warning
triggers:
  - trigger: event
    event_type: peakflow_reading
  - trigger: event
    event_type: peakflow_reading_assigned
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.person is not none }}"
  - condition: template
    value_template: "{{ trigger.event.data.zone in ['yellow', 'red'] }}"
actions:
  - action: notify.notify
    data:
      title: "Peak flow: {{ trigger.event.data.zone }} zone"
      message: >-
        {{ trigger.event.data.person }}: {{ trigger.event.data.pef }} L/min,
        {{ trigger.event.data.percent }} % of the reference.
```

A meter that stores readings sends them when it syncs, so a notification can be about a blow from hours
ago. `trigger.event.data.measured_at` has the time it was taken; it is empty if the meter didn't say.

*Not a medical device. Follow the action plan from your doctor.*
