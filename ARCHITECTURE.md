# RigTop architecture

Canonical cross-product architecture: [Radio suite architecture](docs/architecture.md). [Roadmap](ROADMAP.md).

RigTop owns radio state and the serialized rigctld command path, PTT watchdog, station profiles, optional SDR and per-vendor modem lifecycle. Keep UI and local API views of the same state. Generic modem capability/config is independent of vendor; the selected TNC owns audio/PTT. Legacy embedded APRS is a migration path only; APRSTop owns new message state and RF/IS route policy. Expose trusted radio GPS, not a second suite-wide GPS service.

Implementation: [#27](https://github.com/theresiasnow/rigtop/issues/27), [#28](https://github.com/theresiasnow/rigtop/issues/28), [#29](https://github.com/theresiasnow/rigtop/issues/29), [#44](https://github.com/theresiasnow/rigtop/issues/44), [#45](https://github.com/theresiasnow/rigtop/issues/45). No competing hardware sessions or automatic transmission on startup.
