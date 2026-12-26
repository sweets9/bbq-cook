# Connect an Inkbird IBBQ-4T

The IBBQ-4T is a Tuya device. [Tuya Local](https://github.com/make-all/tuya-local) reads it over your home network, with one temperature sensor per probe.

1. **Pair it with Smart Life.** Remove it from the Inkbird app, then add it in the Smart Life app. Check that the temperatures show there.
2. **Give it a fixed IP address** in your router.
3. **Install Tuya Local** in Home Assistant through [HACS](https://hacs.xyz), then restart Home Assistant.
4. **Add the integration.** Go to Settings → Devices & services → Add integration → Tuya Local, choose the cloud-assisted setup, and scan the QR code with Smart Life. The code expires after a few minutes.
5. **Pick the device.** If Home Assistant can't find it on the network, type in its IP address. Protocol version 3.3 works with the unit this was tested on.
6. **Choose the probes in BBQ Cook.** Go to Settings → Home Assistant, press **Pick** beside each probe, choose its temperature sensor and leave the value type on °C.

## Good to know

- A probe that isn't plugged in shows as `unknown`. That's normal.
- Pairing the Inkbird again changes its local key, so repeat step 4 afterwards.
- LocalTuya works too. If it gives you a single "DP 107" sensor, choose it for all four probes, set the value type to **DP 107 base64**, and use probe index 0 to 3.
