# Squad Team

> homeautomat

## Coordinator

| Name | Role | Notes |
|------|------|-------|
| Squad | Coordinator | Routes work, enforces handoffs and reviewer gates. |

## Members

| Name | Role | Charter | Status |
|------|------|---------|--------|
| Architect | Architecture & Platform | [Charter](agents/architect/charter.md) | Active |
| Integrations | Backend & Integrations | [Charter](agents/integrations/charter.md) | Active |
| Intelligence | Data & Recommendations | [Charter](agents/intelligence/charter.md) | Active |
| Experience | Frontend & UX | [Charter](agents/experience/charter.md) | Active |
| Quality | Quality, Reliability & Privacy | [Charter](agents/quality/charter.md) | Active |
| Scribe | Decision Support | [Charter](agents/scribe/charter.md) | Active |
| Ralph | Work Monitor | [Charter](agents/ralph/charter.md) | Active |
| Rai | Responsible-AI Reviewer | [Charter](agents/rai/charter.md) | Active |
| Fact Checker | Verification | [Charter](agents/fact-checker/charter.md) | Active |

## Coding Agent

<!-- copilot-auto-assign: false -->

| Name | Role | Charter | Status |
|------|------|---------|--------|
| @copilot | Coding Agent | — | 🤖 Coding Agent |

### Capabilities

**🟢 Good fit — auto-route when enabled:**
- Bug fixes with clear reproduction steps
- Test coverage (adding missing tests, fixing flaky tests)
- Lint/format fixes and code style cleanup
- Dependency updates and version bumps
- Small isolated features with clear specs
- Boilerplate/scaffolding generation
- Documentation fixes and README updates

**🟡 Needs review — route to @copilot but flag for squad member PR review:**
- Medium features with clear specs and acceptance criteria
- Refactoring with existing test coverage
- API endpoint additions following established patterns
- Migration scripts with well-defined schemas

**🔴 Not suitable — route to squad member instead:**
- Architecture decisions and system design
- Multi-system integration requiring coordination
- Ambiguous requirements needing clarification
- Security-critical changes (auth, encryption, access control)
- Performance-critical paths requiring benchmarking
- Changes requiring cross-team discussion

## Project Context

- **Project:** homeautomat
- **Requester:** Borgman, Michèl
- **Team approved:** 2026-12-20T13:35:21.226+01:00
- Homey Pro 2023 retains physical automation control. A Raspberry Pi 5 8GB with existing PostgreSQL is the companion intelligence platform.
- Desired dashboard: Calendar, weather/daylight, Homey favorites, usage and Flows, explainable movie recommendations, Qobuz/Spotify and an unspecified streamer.
- Start read-only and local-first; prefer rules and statistics before an optional LLM. Calendar free time does not establish occupancy. API access and playback details remain to be verified.
- The application stack is undecided; no application services are assumed deployed.
- **Proposed first step — Architect:** inventory system boundaries, available interfaces and constraints, and propose a local-first architecture with verification questions. This is not an executed inventory.
