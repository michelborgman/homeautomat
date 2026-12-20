# Work Routing

Each work type has one accountable owner. Ask another specialist for a bounded contribution only when needed; avoid speculative fan-out.

## Routing Table

| Work Type | Route To | Examples |
|-----------|----------|----------|
| Architecture and platform | Architect | System boundaries, Pi deployment, PostgreSQL, technical proposals and tradeoffs |
| Backend and external integrations | Integrations | Homey, Calendar, weather/daylight, Qobuz, Spotify and streamer connectors |
| Data and recommendations | Intelligence | Event models, usage metrics, explainable movie recommendations |
| Frontend and UX | Experience | Responsive dashboard, accessible presentation and clear controls |
| Quality, reliability and privacy | Quality | Tests, outage recovery, permissions, data protection |

## Collaboration and support

- Architect owns cross-domain architecture and triage; the relevant specialist owns delivery within its domain.
- Scribe merges accepted durable decisions only; Ralph monitors work when activated. Rai and Fact Checker provide bounded advisory reviews or selected review gates, not specialist routes.
- Cross-domain work has one primary owner; request specific evidence or review from other members when justified. Do not treat calendar free time as proof of occupancy.
- Start read-only and local-first. Verify integration access and playback capabilities before relying on them; do not assume the implementation stack.
