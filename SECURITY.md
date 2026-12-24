# Security

Please report weaknesses privately: open the security tab of this repository on GitHub and choose **Report a vulnerability**. Do not open an issue for them, because issues are public.

Only the latest release gets fixes.

## What to keep private

- **Backups of the MySmartBlinds app.** They contain the address and the key of each blind. Whoever has them and comes near your home can control your blinds.
- **The `.storage` folder of Home Assistant, and backups of Home Assistant.** They contain the keys as well.

The diagnostics of the integration contain no keys, addresses, names or coordinates. Home Assistant adds details of your system, including your time zone and a list of your custom integrations.

A key that has become known cannot be changed, except by resetting the blind and pairing it again.
