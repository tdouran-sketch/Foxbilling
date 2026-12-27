# FoxESS Billing
Your power bill estimator, running inside Home Assistant. Open it from **Power Bill** in the sidebar.

**Settings** (billing period, tariffs, supply charge, solar panels, battery, checks) are in Home Assistant under
**All settings > Billing settings**. Changes there update the totals within a few seconds.

**FoxESS API key and inverter serial number** are set on this add-on's **Configuration** tab. If they are left blank
here, the app keeps using the ones it already has saved.

History and the day-by-day data are kept in the add-on's own storage and are included in Home Assistant backups.

**Where the inverter data comes from** is chosen in **All settings > Billing settings > Inverter data**: the FoxESS
cloud (needs the key and serial above) or Home Assistant sensors, for example from a local Modbus connection. For
Home Assistant sensors, pick the entity for each reading on that page. No key or serial is needed. Days already
saved stay as they are; Home Assistant only keeps its own history for about ten days by default.
