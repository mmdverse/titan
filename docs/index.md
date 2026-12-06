# TITAN Documentation

Current documentation describes the strategy-upgrade branch after `67d3dd1`. [Production status](CURRENT_STATUS_FA.md) is a dated observation, not live telemetry. Source code and runtime configuration win over prose. Historical reports, ADRs, and deployment logs record point-in-time evidence.

- [راهنمای جاری فارسی](PROJECT_HANDBOOK_FA.md) · [آخرین وضعیت بررسی‌شده](CURRENT_STATUS_FA.md)
- [Architecture](architecture.md) · [Engine behavior](engines.md) · [Data model and retention](data-model.md)
- [Configuration](configuration.md) · [Operations](operations.md) · [API](api.md)
- [Getting started](getting-started.md) · [Deployment](deployment.md) · [Security](security.md)
- [Development](development.md) · [Research](research-methodology.md)
- [Historical ADRs](adr/README.md) · [Historical reports](reports/)

The former structural floor engine is retired; historical ATL is separate. Production is signal-only. Changes, notifications and deployments must comply with the owner’s current authorization and safety constraints; do not expose the web API incidentally.
