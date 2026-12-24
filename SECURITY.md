# Security Policy

## Supported Versions

Only the latest release gets security fixes. Please update before reporting a problem.

## Reporting a Vulnerability

1. **Do NOT open a public issue**
2. **Email**: pentafive@gmail.com with subject "peakflow-ha-bridge Security Issue"
3. **Include** a description, steps to reproduce, the potential impact, and any suggested fix

You can expect an answer within 48 hours, a first assessment within a week, and a fix depending on severity,
typically within 1 to 4 weeks.

## Your Health Data

- Readings stay in your Home Assistant. The integration contacts no cloud service
- They are stored unencrypted in Home Assistant's configuration folder (`.storage/peakflow.*`), with the names of
  the people you add kept separately in its configuration, and both are part of its backups
- Everyone who can log in to your Home Assistant can see them, and give a reading to someone else
- Debug logs contain readings, the meter's Bluetooth address and its id. The diagnostics download contains
  readings, but not the address or id. Check both before sharing

## Bluetooth

- Neither meter uses pairing or encryption. Someone nearby with the right equipment can read what the meter sends
- A device that pretends to be your meter could send false readings. Don't base treatment on a number you did not
  see on the meter itself
- The Sonmol meter has a "delete all data" command. The integration cannot build it

## Scope

This policy covers the integration in `custom_components/peakflow` and the examples. It does not cover the meters,
their phone apps, or Home Assistant itself.

*Not a medical device.*
