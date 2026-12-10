<p align="center">
  <img src="assets/branding/rt-gaia-icon.png" alt="RT-Gaia" width="112" height="112" />
</p>

<h1 align="center">RT-Gaia</h1>

<p align="center">
  Web-based radiotherapy imaging, contouring, review, dose calculation and planning research.<br/>
  Images, structures, dose, plans and measurements share <strong>one 3D + time space</strong>.
</p>

<p align="center">
  <a href="docs/user-guide.md">User guide</a> ·
  <a href="docs/administration.md">Administration</a> ·
  <a href="docs/architecture.md">Architecture</a> ·
  <a href="docs/plugins.md">Plugins</a> ·
  <a href="docs/agent.md">Agents</a> ·
  <a href="docs/README.md">All documentation</a> ·
  <a href="#中文簡介">中文簡介</a>
</p>

> **Research software.** RT-Gaia is not a medical device. It has not been cleared or approved by any
> regulatory authority and must not be used for clinical decision making. Use only de-identified data
> for testing and demonstrations. The project is in pre-release: interfaces and data formats may still
> change.

<p align="center">
  <a href="docs/assets/demo/rt-gaia-demo.mp4"><img src="docs/assets/demo/demo-preview.gif" alt="RT-Gaia in action: threshold-brush contouring, dose-volume histograms, 4D CT playback, beam's-eye view of a VMAT plan, 3D volume rendering, AI auto-contouring, a Monte Carlo recalculation with gamma against the TPS dose, and an agent running on a local model that contours a lung case and plans it (public demo data)" width="960" /></a>
</p>

https://github.com/user-attachments/assets/3a6b670b-d590-4de9-9594-ce18e0bc7b89

<p align="center"><strong>▶ The 5-minute demo</strong> (English captions)</p>

## What it does

RT-Gaia is a browser application with a Python backend for the DICOM objects of radiotherapy: planning
CT, CBCT, MR and PET images, structure sets (RTSTRUCT), doses (RTDOSE), plans (RTPLAN) and spatial
registrations (REG). It is built to sit next to auto-contouring and registration engines and give
clinicians and researchers one place to view, edit, compare, review and export the results.

Everything you open is placed in a single shared space. A CBCT registered to the planning CT is drawn in
the CT's coordinates together with its own structures and dose; the crosshair, readouts and
measurements refer to the same physical point in every view; a 4D series adds time to the same space.

### Highlights

- **Library** — import from the browser (files, folders, zip), from a server directory or from DICOM
  nodes; a patient / study / series tree with RT objects attached to their images; 4D groups detected
  from real DICOM; trash with restore.
- **Viewing** — linked axial, coronal and sagittal views, oblique MPR with slabs, several series in one
  space through registrations, overlay / checkerboard / difference fusion, a configurable layout, PET
  SUV readout.
- **Contouring** — brush, eraser, threshold brush, lasso, region growing, threshold segmentation and
  post-processing; each user edits a personal working set and merges explicitly; one stroke is one undo
  step.
- **Dose** — colorwash and isodose lines, DVH with D98 / D95 / D50 / D2 and V(ref), dose arithmetic
  (add, subtract, scale, sum beam doses), results saved as RTDOSE.
- **Plans** — beam table, isocenter markers, beam's-eye view with jaws and MLC, control-point timeline,
  DRR and a gantry sketch; photon, electron, proton (RT Ion Plan) and brachytherapy plans.
- **Dose calculation** — independent recalculation of photon and electron plans with a GPU Monte Carlo
  engine, a GPU collapsed cone engine or OpenTOPAS; CT calibration curves, beam data from open-access
  articles, beam model fitting on the GPU, 3D gamma against the TPS dose, and benchmark validation
  scripts. The bundled beam models are demo models, not commissioned machines.
- **Inverse planning (experimental)** — goal sets with TG-263 templates, IMRT (step-and-shoot and sliding
  window), VMAT, 3D conformal and conformal arcs, automatic beam angles, knowledge-based goals, several
  suggested plans along the trade-offs, setup-error simulation and robustness evaluation; plans saved as
  RTPLAN for rebuilding in a clinical TPS.
- **Registration** — rigid, affine and deformable (demons, B-spline, MIND for MR to CT) on the GPU or CPU,
  DICOM deformable registrations, dose and contour mapping, and same-day dose on CBCT.
- **Agents** — a language model works through the same commands as the interface: the Copilot panel
  contours organs at risk with the auto-contouring model, draws targets with nnInteractive, builds
  derived structures and can go on to a prescription, an optimized plan and its dose. Every agent edit
  is marked and can be undone. External agents connect through MCP; local models (llama.cpp, vLLM,
  Ollama) work as well as hosted ones.
- **Research modules** — proton dose with LETd and IMPT, BNCT, brachytherapy (TG-43 and Monte Carlo) and
  MR-Linac (dose in a magnetic field), each with its own validation suite.
- **3D and 4D** — server-rendered volume rendering with structures and dose; 4D playback, time-intensity
  curves, temporal structures and ITV.
- **Review and export** — sign-off by role, RTSTRUCT export to a file, to the library or to a DICOM node,
  an export log, an append-only audit trail.
- **Plugins** — out-of-process services in any language behind a versioned HTTP contract, with a Python
  SDK, an nnU-Net auto-contouring example and an nnInteractive interactive segmentation example.
- **Anywhere** — English and Traditional Chinese interface; a phone and tablet layout with touch and
  stylus input; no GPU needed on the client (dose calculation, registration and AI run on the server).

See the [user guide](docs/user-guide.md) for the full feature tour and the [changelog](CHANGELOG.md)
for what is in the current version.

## Demo

The [demo video](https://github.com/user-attachments/assets/3a6b670b-d590-4de9-9594-ce18e0bc7b89) (5 minutes, MP4, English captions) walks through the
library, the viewer, contouring, dose and DVH, PET/CT, 4D, plan review, 3D, AI auto-contouring through a
plugin, review and export, the phone layout, an independent Monte Carlo recalculation compared with the TPS
dose, and an agent on a local model (Inkling 2 Mini on llama.cpp) that contours a lung case with the
auto-contouring model and nnInteractive, builds the PTV, prescribes, optimizes a VMAT plan on a demo beam model
and loads its dose. The agent's 15-minute run is sped up.

| | |
|---|---|
| ![Contouring the spinal canal with the threshold brush](docs/assets/screenshots/contouring-tools.jpg) | ![Plan review: beam's-eye view with MLC aperture over a DRR, and arcs on the axial image](docs/assets/screenshots/plan-bev.jpg) |
| ![4D CT with the tumor contour of each phase and the time curve](docs/assets/screenshots/timebar-4d.jpg) | ![AI auto-contouring results from the nnU-Net plugin](docs/assets/screenshots/plugin-results.jpg) |

### On phones and tablets

<p align="center">
  <img src="docs/assets/demo/phone-preview.gif" alt="RT-Gaia on a phone: swiping through slices, switching to the coronal view, then opening the data and DVH panels from the bottom tab bar" width="300" />
</p>

The same case on a phone: one view at a time, a swipe to change slices, and a bottom tab bar for the
data, contouring, review and DVH panels. Tablets get the desktop layout with larger controls and touch
gestures. Both are tested with Chrome on Android; see
[Phones and tablets](docs/user-guide.md#phones-and-tablets) in the user guide.

### Demo data

The screenshots and videos use public data under Creative Commons Attribution licenses, from The Cancer
Imaging Archive (Clark K et al., J Digit Imaging 2013;26(6):1045–1057) through the NCI Imaging Data
Commons, and from Zenodo:

- Pancreatic-CT-CBCT-SEG (CC BY 4.0, [doi:10.7937/TCIA.ESHQ-4D90](https://doi.org/10.7937/TCIA.ESHQ-4D90))
- CC-Tumor-Heterogeneity (CC BY 4.0, [doi:10.7937/ERZ5-QZ59](https://doi.org/10.7937/ERZ5-QZ59))
- 4D-Lung (CC BY 3.0, [doi:10.7937/K9/TCIA.2016.ELN8YGLE](https://doi.org/10.7937/K9/TCIA.2016.ELN8YGLE))
- Vestibular-Schwannoma-SEG (CC BY 4.0, [doi:10.7937/TCIA.9YTJ-5Q73](https://doi.org/10.7937/TCIA.9YTJ-5Q73))
- PROTEAS brain metastases dataset, Flouri et al. (CC BY 4.0, [doi:10.5281/zenodo.23171182](https://doi.org/10.5281/zenodo.23171182))

[`scripts/demo/`](scripts/demo/README.md) records the demo from these datasets.

## Quick start

### Try it locally

Prerequisites: Python 3.11+ with [uv](https://docs.astral.sh/uv/), Node.js 22.15+, Rust (stable) with
the `wasm32-unknown-unknown` target.

```sh
uv sync --all-packages
(cd apps/viewer && npm install)
rustup target add wasm32-unknown-unknown
./scripts/build-kernel.sh            # Rust kernel: native library for the server, WebAssembly for the browser
./scripts/dev.sh                     # backend + frontend; the library root is ./data
```

Open <http://localhost:5173> and put some de-identified DICOM under `./data`. Without a database there
are no accounts and the test endpoints are enabled, so run this mode only on a trusted machine. To try
accounts, persistence, jobs and DICOM networking, start PostgreSQL with `./scripts/dev-db.sh` and follow
[CONTRIBUTING.md](CONTRIBUTING.md#development-setup).

### Deploy with Docker Compose

```sh
cp deploy/.env.example deploy/.env      # set RTGAIA_SECRET, POSTGRES_PASSWORD and RTGAIA_PUBLIC_URL
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d --build
```

The compose project runs PostgreSQL, the API, a job worker and nginx with the built frontend. The first
visit asks you to create the first administrator. Read the [administration guide](docs/administration.md)
before exposing an installation: it covers HTTPS, host names, the DICOM receiver, storage, backups,
plugins and every configuration variable.

## Documentation

| Document | For |
|---|---|
| [User guide](docs/user-guide.md) | Everyone using RT-Gaia in the browser. |
| [Administration guide](docs/administration.md) | Installing, configuring and operating a server. |
| [DICOM conformance statement](docs/dicom-conformance.md) | Hospital IT and PACS / TPS integration. |
| [Architecture](docs/architecture.md) | Developers: the shared space, packages, data flow, rendering, testing. |
| [Plugin guide](docs/plugins.md) and [plugin contract](docs/plugin-contract.md) | Developers of plugins. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, checks and conventions. |
| [SECURITY.md](SECURITY.md) | Reporting vulnerabilities and the security model. |
| [CHANGELOG.md](CHANGELOG.md) | Notable changes. |

## Architecture at a glance

```
browser  apps/viewer          React UI · rendering core (no React) · Rust reslice kernel as WebAssembly
           │  HTTP /api/v1 (zstd binary payloads) + WebSocket push
server   rtgaia-core          FastAPI app: DICOM loading, catalog, structures, dose, DVH, plans, DIMSE,
                              plugin host, agents and MCP, 3D rendering (VTK)
         rtgaia-dosecalc      dose engines (GPU Monte Carlo, collapsed cone, OpenTOPAS), beam models,
                              inverse planning, registration
         rtgaia-server        production composition: PostgreSQL adapters, migrations,
                              rtgaia-server / rtgaia-worker / rtgaia-scp processes
         rtgaia-geom          geometry contract shared with TypeScript and Rust; native kernel binding
         PostgreSQL           catalog, cases, structure versions, jobs, audit, settings
```

The geometry contract is implemented in Python, TypeScript and Rust and cross-checked by tests; the
same Rust source is compiled to WebAssembly for the browser and to a native library for the server.
Details are in [docs/architecture.md](docs/architecture.md).

| Path | Content |
|---|---|
| `apps/viewer/` | Frontend (TypeScript, React, Vite). |
| `packages/rtgaia-core/` | Backend application (Python, FastAPI). |
| `packages/rtgaia-dosecalc/` | Dose calculation, beam models, inverse planning, registration engines and their validation. |
| `packages/rtgaia-server/` | Production composition, database adapters, Alembic migrations, entry points. |
| `packages/rtgaia-geom/` | Shared geometry contract and wire codec. |
| `packages/rtgaia-reslice/` | Rust reslice kernel. |
| `packages/rtgaia-testbe/` | Test backend: synthetic phantoms, fault injection, end-to-end driver. |
| `packages/rtgaia-plugin-api/`, `packages/rtgaia-plugin-sdk/` | Plugin contract (OpenAPI, JSON Schema) and the Python SDK. |
| `examples/` | Example plugins, including nnU-Net auto-contouring and nnInteractive. |
| `deploy/` | Dockerfile, Compose file, nginx configuration. |
| `scripts/` | Development, build, verification and demo scripts. |

## Current limitations

- Rendering in the browser uses the CPU (WebAssembly); there is no GPU rendering path in the browser
  yet. 3D views are rendered on the server.
- Dose calculation and inverse planning are for research and for comparison with a clinical TPS. The
  bundled beam models are demo models fitted to published data, not commissioned machines; there is no
  collision checking and no record-and-verify.
- Dose calculation, registration and the AI plugins need an NVIDIA GPU on the server for practical speed
  (registration also runs on the CPU, more slowly).
- DICOM networking has no TLS and no DICOMweb. The built-in receiver accepts C-STORE and C-ECHO; RT-Gaia
  is not a query/retrieve provider.
- JPEG Lossless and JPEG-LS compressed images are not decoded.
- Phones and tablets are tested with Chrome on Android only.

## License

RT-Gaia is released under the [MIT License](LICENSE). Third-party components and their licenses are
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Example plugins download model weights with
their own licenses; check them before use.

---

## 中文簡介

**RT-Gaia 是網頁版的放射治療影像檢視、輪廓編輯與簽核工具。** 計畫 CT、CBCT、MR、PET、結構（RTSTRUCT）、
劑量（RTDOSE）、計畫（RTPLAN）與對位（REG）都放在同一個 3D ＋時間空間裡：十字線、讀值與量測在每個視圖
指的都是同一個實體位置。功能包含資料庫與 DICOM 網路、多序列融合、輪廓編輯與多人工作集、劑量與 DVH、
計畫與射束顯示、3D 與 4D、簽核與匯出，以及以 HTTP 契約串接的 plugin（例如 nnU-Net 自動圈選、nnInteractive 互動式圈選）。
研究用的功能還有：GPU Monte Carlo 與筒狀卷積的獨立劑量驗算、射束模型擬合、逆向計畫（實驗性）、剛性與形變配準、
Agent（以語言模型操作介面：自動圈選、推得結構、處方與最佳化，每一步都標記、可復原，可用本機模型），
以及質子、BNCT、近接、MR-Linac 等研究模組。介面提供英文與繁體中文：
預設英文，在登入頁或左上角選單的「Language」切換成中文（有帳號時會記在帳號裡），也可以在網址加 `?lang=zh-TW`。

> **研究用途軟體，不是醫療器材**，未經任何主管機關核准，不得用於臨床決策。測試與展示只能使用去識別化資料。
> 目前為前發布版本，介面與資料格式仍可能變動。

Demo 影片：[5 分鐘總覽](https://github.com/user-attachments/assets/3a6b670b-d590-4de9-9594-ce18e0bc7b89)（英文介面、英文字幕，使用 CC BY 公開資料；含劑量驗算與本機模型的 Agent）。

文件以英文撰寫：[使用者手冊](docs/user-guide.md)、[管理員手冊](docs/administration.md)、
[DICOM Conformance Statement](docs/dicom-conformance.md)、[架構](docs/architecture.md)、[Plugin 開發](docs/plugins.md)。
