# rtgaia-dosecalc

Dose calculation for RT-Gaia: calculation packages, beam geometry (IEC 61217 → patient LPS), beam and CT
models, the dose engines, inverse planning (experimental), BNCT (research), benchmarks and the physics
validation suite.

RT-Gaia is research software. It is not a medical device and must not be used for clinical decision
making. The built-in beam models are demonstration models fitted to published data; they do not represent
any machine, and every dose calculated with them is labelled as such.

The package knows nothing about cases, sessions or the API. `rtgaia-core` writes a *calculation package*
(a directory: `input.json` and NumPy arrays, see `package.py`), runs this package's command line in a
subprocess, reads `progress.json` while it runs and loads the results from the output directory. An engine
can therefore be cancelled by killing its process. Dependencies are `rtgaia-geom`, NumPy, SciPy and
pydicom; the GPU engines need the `gpu` extra (CuPy with the CUDA runtime) and an NVIDIA GPU.

## Engines

| Name | What it calculates | Needs |
|---|---|---|
| `gpu` | Photon and electron beams by Monte Carlo (coupled photon–electron transport, class II condensed history), including static magnetic fields for MR-Linac research | GPU; cross-section tables generated once with Geant4 from the OpenTOPAS image |
| `cccs` | Photon beams by collapsed cone convolution/superposition; the fast engine of inverse planning, and a second, independent algorithm for recalculation | GPU; kernels generated once with `gpu` |
| `proton` | Proton pencil beam scanning plans (RT Ion Plan) by Monte Carlo, with LETd | GPU and the same tables |
| `brachy` | Brachytherapy plans: AAPM TG-43U1 (GPU or CPU) and, as a research option, a low-energy photon Monte Carlo in the patient's tissues (TG-186 direction) | Source data in a local directory (only a demo source is built in) |
| `topas` | Photon beams with OpenTOPAS (Geant4) in its official container image (`opentopas/opentopas:v4.3.0-geant4-11.4.2`); the reference for the GPU engines | docker and the Geant4 11.4 datasets (`RTGAIA_G4DATA`) |
| `pipeline-test` | A deterministic attenuation model that tests the calculation pipeline and the beam geometry. Not a dose calculation; offered only when `RTGAIA_DOSECALC_TEST_ENGINE=1` | — |

`rtgaia-dosecalc engines` lists which of them are usable on this machine and why the others are not.
BNCT transport is not one of these engines: it runs as its own job (`bnct/`, a Geant4 reference engine
built in the OpenTOPAS image; OpenMC is used only for validation), and its post-processing (blood boron,
tissue ratios, weighting) is recomputed in seconds without repeating the transport.

## Layout

| Module | Content |
|---|---|
| `package.py`, `cli.py`, `engines/` | Calculation package format, command line, engine registry |
| `from_rtplan.py`, `delivery.py`, `edw.py`, `wedge_filter.py` | Reading RTPLAN into a delivery (unsupported features are refused with reasons), beam geometry, enhanced dynamic and physical wedges |
| `beam_models.py`, `beam_data.py`, `commissioning.py`, `fitting.py`, `public_beam_data/` | Beam models, beam data sets, comparison of a model with measurements, fitting a model to them, and the published CC BY data sets (see `public_beam_data/NOTICE`) |
| `electron_beam.py`, `electron_plan.py`, `electron_models/` | Electron beam models (demo) and electron forward planning |
| `ct_calibration.py`, `water.py`, `phantoms.py` | HU → density and elemental composition (Schneider 2000 by default), virtual water-tank measurements for beam models, test phantoms |
| `gpumc/`, `cccs/`, `proton/`, `brachy/`, `bnct/` | The engines and their physics |
| `planning/` | Inverse planning: goals and their metrics, templates, fluence and aperture optimization, leaf sequencing (step-and-shoot, sliding window, VMAT), trade-off navigation, IMPT, knowledge-based goals, robust optimization |
| `robustness.py` | Setup and range scenarios for robustness evaluation |
| `magnetic.py` | Static magnetic fields of MR-Linac presets (research) |
| `benchmarks/`, `physval/` | ICCR 2000, IAEA TECDOC-1540, PSTAR and MR-Linac benchmarks; the particle physics validation suite |

## Command line

```
rtgaia-dosecalc run --input DIR --output DIR [--engine NAME]   # a calculation package
rtgaia-dosecalc plan --input DIR --output DIR                  # an inverse planning package (experimental)
rtgaia-dosecalc engines                                        # engines usable on this machine
rtgaia-dosecalc check-model --model ID --dataset ID --data-dir DIR --output DIR
rtgaia-dosecalc fit-model --model ID --fit DATASET... [--validate DATASET...] --data-dir DIR --output DIR
rtgaia-dosecalc physval --data-dir DIR --output DIR [--test ENGINE]
rtgaia-dosecalc proton-commission --data-dir DIR --output DIR
```

Exit codes: 0 success, 2 invalid input, 1 engine failure (the reason is in `error.json`). `--data-dir` is
the cache for physics tables, kernels and MU calibrations; RT-Gaia uses `RTGAIA_DATA_DIR/dosecalc`.

## See also

- Using it: [user guide](../../docs/user-guide.md), sections
  [Recalculating the dose](../../docs/user-guide.md#recalculating-the-dose),
  [Proton plans](../../docs/user-guide.md#proton-plans),
  [Inverse planning (experimental)](../../docs/user-guide.md#inverse-planning-experimental),
  [Brachytherapy (research)](../../docs/user-guide.md#brachytherapy-research) and
  [BNCT (research)](../../docs/user-guide.md#bnct-research).
- Installing the engines, beam models and beam data:
  [administration guide](../../docs/administration.md#dose-calculation-engine).
- How calculation jobs fit into RT-Gaia: [architecture](../../docs/architecture.md#dose-calculation-and-planning).
