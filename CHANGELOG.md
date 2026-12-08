# Changelog

All notable changes to RT-Gaia are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, minor versions may contain
breaking changes.

## [Unreleased]

## [0.2.0] - 2026-12

Dose calculation, experimental inverse planning, image registration, agents and research modules for
protons, electrons, BNCT, brachytherapy and MR-Linac. RT-Gaia is research software; it is not a medical
device, and the bundled beam models are demo models.

### Contouring and structures

- Expand and shrink by a margin (the same in all directions or set per direction), opening, closing and
  booleans of several structures.
- **Body outline** operation that finds the body on the CT without the couch.
- Density overrides from the RTSTRUCT (relative electron density, mass density) and implant materials,
  editable and exported.

### Dose calculation

- Three dose engines: GPU Monte Carlo (photons, electrons and protons), collapsed cone convolution
  (CCCS) on the GPU, and OpenTOPAS (Geant4) in a container.
- Recalculation of photon plans: static, step-and-shoot and VMAT beams, enhanced dynamic and physical
  wedges, bolus, a per-voxel uncertainty map and the dose split by source.
- Demo beam models (6 MV flattened and flattening-filter-free, dual-layer MLC, HD120; 6–15 MeV electrons)
  fitted to public data.
- Beam data pages with public CC BY datasets and CSV and IBA OmniPro import; beam model check, fitting
  and activation; a beam model page with its MU calibration.
- CT calibration curves (HU to density and material) managed by administrators, matched by scanner.
- 3D gamma, a one-click comparison with the TPS dose (gamma and DVH) and a verification report.
- Electron plan recalculation with applicators and cutouts.
- Brachytherapy plans: display, TG-43 dose and an Ir-192 Monte Carlo (research).
- Proton pencil-beam scanning: RT Ion Plan display and plan checks, Monte Carlo dose in Gy(RBE) with
  LETd, treatment record analysis and reconstruction, robustness evaluation and replanning triggers.
- Magnetic field in the GPU Monte Carlo for MR-Linac plans (research).
- BNCT planning with a Geant4 transport engine (research).
- Dose on a daily image (CBCT or repeat CT), rigid or deformable.
- Calculated doses are reported inside the body and solid objects only; the dose in air can be shown for
  display.

### Image registration

- Rigid, affine and deformable registration (demons, B-spline, MIND demons for MR to CT) on the GPU with a
  CPU fallback, as server jobs with quality figures.
- Registrations kept with the case: displacement and Jacobian maps, deformed grid, fusion, structure
  propagation and dose mapping; export and import of Spatial Registration and Deformable Spatial
  Registration.

### Inverse planning (experimental)

- Goal sets with hard constraints and objectives, templates with TG-263 name matching, and
  knowledge-based goals from past plans.
- Techniques: IMRT (step-and-shoot and sliding window), VMAT, 3D conformal with field-in-field and EDW,
  dynamic conformal arcs, electron forward planning and robust IMPT.
- Dual-layer MLC machines, automatic beam angles, jaw tracking and MU efficiency options.
- Several suggested plans with trade-off navigation, Monte Carlo final doses, setup-error robustness and
  a report (CSV, PDF).
- Suggested plans saved as unapproved research RTPLANs with their RTDOSE.
- Goal sets stored with the case and evaluated live on any dose.

### Agents

- Copilot in the viewer: from a patient summary it plans the ROIs, contours organs with the
  auto-contouring plugin and targets with nnInteractive, builds derived structures (PTV, PRV, Lungs-GTV),
  checks each result and hands over a review table; it can go on to prescribe, optimize and load a plan.
- Everything an agent does is marked and can be undone in one step; targets and prescriptions wait for the
  physician.
- Autopilot for external agents over MCP (`scripts/rtgaia-mcp.py`) with agent keys.
- Admin → Agent: model connections, permissions per function group, budgets and idle timeout.

### Plugins

- Interactive segmentation plugin example with nnInteractive.
- SDK: mask access for tools, commands for agents, token-protected result files.
- Quarantined plugins and approved result origins on the administration page.

### Review, export and collaboration

- More complete DICOM conformance of created doses and registrations.
- Sign-ins, failed sign-ins and sign-outs in the audit log.
- The structure list follows changes made elsewhere right away.

### Platform

- Long jobs run in their own worker queue.
- The interface language follows the browser until one is chosen.
- DICOM query and retrieve report failures from the node; in-app dialogs.

## [0.1.0] - 2026-10

First public release. RT-Gaia is research software; it is not a medical device.

### Library and data management

- DICOM import from the browser (files, folders, zip), from a server directory, and from DICOM nodes;
  staged validation, de-duplication and content-addressed storage, with a PostgreSQL catalog.
- Library page with a patient / study / series tree, search and filters, RT objects attached to their
  images (plans carry their doses; registrations attach to the moving series), case status badges and a
  worklist.
- 4D and dynamic series grouped from real DICOM: one series per phase (4DCT), several time points in one
  series (DCE, cine), parameter axes (multi-echo TE, diffusion b-value), Enhanced multi-frame CT and MR.
- Deleted data goes to a trash with a restore window; deleted signed-off items are kept in an archive
  visible to administrators. Storage capacity warning and an integrity check of stored files.
- Decoding of JPEG 2000, RLE and baseline JPEG compressed images on import; images that cannot be decoded
  are listed and cannot be opened.

### Viewing

- Axial, coronal and sagittal MPR, oblique MPR with an averaging slab (3, 5 or 10 mm), slice scroll bar,
  window/level presets that you can edit, and a readout of image value, dose and the structures at the
  cursor.
- Several series in one space through registrations: overlay, checkerboard and difference fusion, and
  manual registration adjustment saved as a new transform.
- Layout editor (split, resize and close cells, choose what each cell shows; dockable side panels);
  layouts follow the account.
- PET SUV (body weight) readout; diffusion b-values inferred from series descriptions when the tags were
  removed by de-identification.
- 4D playback with ranges and time-intensity curves; composing several 3D series into a 4D group and
  expanding a group back into 3D series; a phase lock per viewport cell; resampling of phases whose grids
  differ.
- Server-rendered 3D view: volume rendering with transfer-function presets, a crop box drawn on the 2D
  planes, structure surfaces and dose, double-click to move the crosshair, PNG export.

### Contouring and structures

- Brush and eraser (2D or 3D), threshold brush, polygon lasso, region growing, threshold segmentation and
  post-processing operations; one stroke is one undo step.
- Imported structure sets are read-only; each user edits a personal working set and merges explicitly.
  Filled or outlined display, TG-263 name suggestions, moving and copying structures between sets.
- Temporal structures across 4D phases, copy to other phases, and ITV creation.
- Save status in the header and recovery of edits that did not reach the server.

### Dose and plans

- Dose colorwash, isodose lines (prescription-relative, or evenly spaced in Gy without a prescription),
  per-cell legend, color range, jump to Dmax.
- DVH for any dose and structure through the registration chain, with D98, D95, D50, D2 and V(ref);
  partial coverage is flagged; CSV and PNG export.
- Dose operations: add or subtract two doses (rigidly resampled), multiply or divide by a constant, chain
  steps, sum beam doses into a plan dose, and save results as RTDOSE.
- Plan display (view only): beam table, isocenter markers, beam's-eye view with jaws and MLC, a
  control-point timeline, arc ticks on axial images, beams in 3D, a gantry and couch sketch, and a DRR
  computed from the planning CT.

### Measurements

- Distance, area, volume ROI with HU statistics, landmarks with target registration error, angle, Cobb
  angle, curve length and measurement templates; CSV export.

### Review, export and collaboration

- Local accounts with roles (viewer, contourer, approver, administrator), password policy, lockout and
  CSV account import; append-only audit log.
- Sign-off of structures (signed-off structures are locked for everyone), presence showing who is in a
  case and what they are editing.
- RTSTRUCT export by download, to the library, or to a DICOM node, with export profiles and optional
  de-identification; an export log with resend.

### Plugins

- Out-of-process plugin contract (HTTP, versioned, OpenAPI and JSON Schema), a Python SDK with a contract
  checker, UI bundles for side panels, and examples including nnU-Net-based auto-contouring.
- UI bundles can register translations (`registerMessages`, `t` in `@rtgaia/sdk` 0.1.1), so plugin panels,
  names and descriptions follow the viewer's language.
- The Python SDK, the contract checker and the example plugins report in English.

### Platform

- English and Traditional Chinese user interface (English by default; the choice is saved per account).
  Server messages follow the interface language; API clients get English unless they ask for Traditional
  Chinese with `Accept-Language`. Command-line help and logs are in English.
- Phones and tablets (Android Chrome): touch gestures, a single-viewport phone layout, touch and stylus
  contouring, sign-off on a phone, and an "add to home screen" shortcut.
- CPU rendering in the browser (Rust compiled to WebAssembly); no GPU required on the client.
- Docker Compose deployment with separate API, job worker and DICOM receiver processes.
- Continuous integration for Rust, Python and the frontend, including end-to-end tests, performance
  budgets and a deployment smoke test.

[Unreleased]: https://github.com/higumalu/RT-Gaia/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/higumalu/RT-Gaia/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/higumalu/RT-Gaia/releases/tag/v0.1.0
