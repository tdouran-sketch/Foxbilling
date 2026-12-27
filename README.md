# Home energy apps for Home Assistant

One app: **FoxESS Billing**, a power bill estimator for a FoxESS inverter with solar and a battery. It works out the
bill so far and the likely final bill from hourly inverter data, using time-of-day usage and feed-in rates.

Made for one household's setup. It reads its settings from Home Assistant helpers whose names start with `bill_`, so
it will not do much without them.

No keys or personal details belong in this repository. The FoxESS API key and inverter serial number are entered on the
app's Configuration tab, and history is kept in the app's own storage in Home Assistant.
