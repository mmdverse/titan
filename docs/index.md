# TITAN Documentation

Current documentation describes repository code at `192dbd9`, reviewed 2026-12-06; it does not assert the live production state. Source code and runtime configuration win over prose. Historical reports, ADRs, and deployment logs record point-in-time evidence.

- [راهنمای جاری فارسی](PROJECT_HANDBOOK_FA.md)
- [Architecture](architecture.md) · [Engine behavior](engines.md) · [Data model and retention](data-model.md)
- [Configuration](configuration.md) · [Operations](operations.md) · [API](api.md)
- [Getting started](getting-started.md) · [Deployment](deployment.md) · [Security](security.md)
- [Development](development.md) · [Research](research-methodology.md)
- [Historical ADRs](adr/README.md) · [Historical reports](reports/)

The former structural floor engine is retired; historical ATL is separate. Production is signal-only; do not enable services or notifications, push, deploy or expose the web API without the owner's separate explicit approval.
