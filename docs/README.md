# RT-Gaia documentation

| Document | Audience | Content |
|---|---|---|
| [User guide](user-guide.md) | Clinicians, physicists, dosimetrists, researchers | The library page, the viewer, image registration (rigid and deformable), contouring, dose and DVH, gamma, plans and dose recalculation (photons, electrons, protons, daily images, robustness), inverse planning (experimental), brachytherapy and BNCT (research), 3D and 4D, measurements, review and export, plugins, agents, phones and tablets, keyboard and mouse reference. |
| [Administration guide](administration.md) | Administrators, hospital IT | Installation from source and with Docker Compose, configuration reference, accounts and roles, audit log, DICOM nodes and the receiver, storage and backups, plugins, agents, CT calibration curves, dose calculation engines, beam models and beam data, security, monitoring, troubleshooting. |
| [DICOM conformance statement](dicom-conformance.md) | PACS and TPS integration | Network services and SOP classes, transfer syntaxes, association policies, objects RT-Gaia creates, character sets, security. |
| [Architecture](architecture.md) | Developers | The shared 3D + time space, package layering, data flow, rendering, multi-user model, jobs, plugin host, dose calculation and planning jobs, agents (keys, permissions, Copilot and Autopilot), testing strategy. |
| [Architecture diagrams](diagrams.md) | Developers | Mermaid class diagrams and flowcharts of the whole repository: packages, deployment, external systems, geometry, application state, persistence, viewer core, plugin SDK; request pipeline, import, opening a case, rendering, editing, push, jobs, events, plugin runs, dose calculation jobs, agent runs, review and export. |
| [Agents](agent.md) | Users, administrators, developers | The Agent panel (Copilot: contouring ROIs from a patient summary with the auto-contouring model and nnInteractive while you watch, and optionally prescribing, optimizing and loading the dose; chat), aiming every prompt on three planes before it runs and undoing prompts that went wrong, Autopilot by external agents over MCP (following, pausing, stopping and undoing their runs), review of agent-drawn structures, administration (model connections, permissions, budgets, timeouts), agent keys, the command list. |
| [Plugin guide](plugins.md) | Plugin developers | Writing a plugin with the Python SDK or in any language, UI bundles, the contract checker, registering a plugin, examples. |
| [Plugin contract](plugin-contract.md) | Plugin developers | The normative contract v1: endpoints, manifest, job lifecycle, ImportBundle, validation rules, error codes, limits. |

In the repository root: [README](../README.md), [CHANGELOG](../CHANGELOG.md),
[CONTRIBUTING](../CONTRIBUTING.md), [SECURITY](../SECURITY.md) and
[THIRD_PARTY_NOTICES](../THIRD_PARTY_NOTICES.md). The machine-readable plugin contract (OpenAPI and JSON
Schema) is in [`packages/rtgaia-plugin-api/`](../packages/rtgaia-plugin-api/); the dose calculation package is
described in [`packages/rtgaia-dosecalc/`](../packages/rtgaia-dosecalc/README.md).
