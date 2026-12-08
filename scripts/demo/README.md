# Demo recording

Scripts that record the RT-Gaia demo video: an overview with burned-in English captions and an English
interface, from the library to dose recalculation and an agent that contours and plans a case, plus one short
clip per scene. They drive a real browser with a real mouse on a virtual screen, so the
video shows the actual application, cursor and animations. Only public data under Creative Commons
Attribution licenses is used.

Everything is written to `.rtgaia/demo/media/`, which is not stored in the repository. The copies used
by the project README (a smaller encode of the overview and an animated preview) are generated with
`render.mjs --readme docs/assets/demo` and are committed.

## Requirements

- Linux with `Xvfb`, `xdotool`, `ffmpeg` (with `libx264` and `libass`), Google Chrome, and the
  Noto Sans font.
- Docker (the demo stack uses its own PostgreSQL container).
- The repository's development environment (`uv sync --all-packages`, `npm install` in `apps/viewer`,
  the WebAssembly kernel built with `./scripts/build-kernel.sh`).
- For the plugin scene: the nnU-Net example plugin's own environment with the inference extras
  (`cd examples/plugin-nnunet && uv sync -p 3.12 --extra inference`; see its
  [README](../../examples/plugin-nnunet/README.md)) and an NVIDIA GPU. TotalSegmentator downloads its
  weights on first use.
- For the agent scenes: the [nnInteractive example plugin](../../examples/plugin-nninteractive/) with its own
  environment, and an OpenAI-compatible model server that accepts images. The video uses Inkling 2 Mini on
  llama.cpp's `llama-server` on the same GPU (about 21 GB with a 16k context); any vision model served this way
  works. The dose recalculation and the agent's plan use the GPU dose engines (`uv sync --all-packages --extra
  gpu`; see the [administration guide](../../docs/administration.md#gpu-monte-carlo-engine)).
- An NVIDIA GPU also lets Chrome on the virtual screen use WebGL through ANGLE and Vulkan, so the
  viewer behaves as on a normal workstation. Set `DEMO_NO_GPU=1` to record without it.

If Chrome hangs on every page load, check whether the user's inotify instances are exhausted
(`/proc/sys/fs/inotify/max_user_instances`); raise the limit, for example
`sudo sysctl -w fs.inotify.max_user_instances=1024`.

## Data

Put the demo data under `data/demo/` (ignored by Git):

| Folder | Data | License |
|---|---|---|
| `pancreatic/` | Pancreatic-CT-CBCT-SEG, patient `Pancreas-CT-CB_014` | CC BY 4.0, doi:10.7937/TCIA.ESHQ-4D90 |
| `cctumor/` | CC-Tumor-Heterogeneity, patient `CCTH-A06` | CC BY 4.0, doi:10.7937/ERZ5-QZ59 |
| `4dlung/` | 4D-Lung, patient `113_HM10395` | CC BY 3.0, doi:10.7937/K9/TCIA.2016.ELN8YGLE |
| `vs/` | Vestibular-Schwannoma-SEG, patient `VS-SEG-131` | CC BY 4.0, doi:10.7937/TCIA.9YTJ-5Q73 |
| `proteas/P21/` | PROTEAS brain metastases (Flouri et al.), patient P21 | CC BY 4.0, doi:10.5281/zenodo.23171182 |

The first four come from The Cancer Imaging Archive through the NCI Imaging Data Commons:

```sh
uv run --no-project --with idc-index idc download-from-selection --download-dir data/demo/pancreatic --patient-id Pancreas-CT-CB_014
uv run --no-project --with idc-index idc download-from-selection --download-dir data/demo/cctumor --patient-id CCTH-A06
uv run --no-project --with idc-index idc download-from-selection --download-dir data/demo/4dlung --patient-id 113_HM10395
uv run --no-project --with idc-index idc download-from-selection --download-dir data/demo/vs --patient-id VS-SEG-131
```

For PROTEAS, download `P21.zip` from the Zenodo record
(`https://zenodo.org/api/records/23171182/files/P21.zip/content`) and extract its CT, RTSTRUCT, RTPLAN and
RTDOSE files into `data/demo/proteas/P21/` (the RT image files are not needed). The PROTEAS images are
not defaced, so the video shows this case only in axial views and the beam's-eye view: no 3D rendering
and no sagittal view.

The registration tutorial (`--set registration`) uses its own library with one case from RIRE (Retrospective
Image Registration Evaluation, Vanderbilt University; CC BY 3.0 US; cite West et al., J Comput Assist Tomogr 1997):
the CT and MR T1 of `training_001`, converted to DICOM as two studies with their own frames of reference, plus Brain
and External contours on the CT. Download RIRE as described in
[`validate-registration-mr-ct.py`](../validate-registration-mr-ct.py), then
`uv run python scripts/demo/rire_dicom.py --out data/demo-registration/rire` and start a separate stack on that folder
(see [`scenes-registration.mjs`](scenes-registration.mjs)). RIRE is not defaced either: axial and coronal views only.

The nnInteractive tutorial (`--set nninteractive`) uses its own library with only the pancreatic case
(`mkdir -p data/demo-nninteractive && cp -al data/demo/pancreatic data/demo-nninteractive/`; the library scan does
not follow symbolic links), its own stack, and the [nnInteractive example plugin](../../examples/plugin-nninteractive/)
registered on that stack. It needs an NVIDIA GPU; see [`scenes-nninteractive.mjs`](scenes-nninteractive.mjs).

When you publish recordings, credit the datasets as listed in [`credits.mjs`](credits.mjs) (the end card
of the video) and cite TCIA: Clark K et al., *The Cancer Imaging Archive (TCIA): Maintaining and
Operating a Public Information Repository*, J Digit Imaging 2013;26(6):1045–1057.

## Usage

```sh
scripts/demo/stack.sh start     # PostgreSQL container, backend, built frontend; indexes data/demo
scripts/demo/stack.sh plugin    # nnU-Net plugin on the GPU, registered with the demo backend
scripts/demo/stack.sh nninteractive   # nnInteractive plugin, registered with the demo backend
DEMO_AGENT_URL=http://127.0.0.1:8790/v1 DEMO_AGENT_NAME="Inkling 2 Mini" scripts/demo/stack.sh agent   # model connection
node scripts/demo/record.mjs    # records every scene into .rtgaia/demo/media/raw/
node scripts/demo/render.mjs    # captions, title and end cards → .rtgaia/demo/media/rt-gaia-demo.mp4 and clips/
```

| Command | Purpose |
|---|---|
| `stack.sh start`, `stop`, `status` | The demo stack: PostgreSQL on port 5436, backend on 8096 (sign-in required), frontend on 5186. It never touches a development database. Accounts `admin`, `physicist` (contourer), `oncologist` (approver) and `dosimetrist` (contourer, used by the agent scenes so that the agent works in a structure set of its own; the scenes create it if it is missing); the password is `DEMO_PASSWORD` (default `demo-password-2026`). |
| `stack.sh plugin` | Starts the nnU-Net plugin (TotalSegmentator on the GPU) on port 8722 and registers it. |
| `stack.sh nninteractive` | Starts the nnInteractive plugin on port 8725 and registers it. Its weights (CC BY-NC-SA 4.0, non-commercial) are downloaded on first use. |
| `stack.sh agent` | Turns agents on and adds (or replaces) the model connection `demo`: `DEMO_AGENT_URL` (up to `/v1`, default `http://127.0.0.1:8790/v1`), `DEMO_AGENT_MODEL`, `DEMO_AGENT_NAME` (also shown in the captions) and `DEMO_AGENT_EXTRA` (JSON merged into every request, for example to turn the model's reasoning down). The agent scenes take 30 to 60 minutes of model calls and optimization; the video speeds them up, and their captions report what the run produced. |
| `stack.sh reset` | Deletes the container, its volume and the demo data directory, keeping recordings. Run it before a final take, so that every scene starts from the same state. |
| `record.mjs --scenes a,b` | Records only these scenes (the scene list is in [`scenes.mjs`](scenes.mjs)). Scenes build on each other's data (for example, the review scene approves the structure drawn in the contouring scene), so record them in order after a reset. |
| `record.mjs --scenes a --dry 1` | Runs only the setup of a scene and saves `<scene>-setup.png`, for measuring positions. |
| `render.mjs --scenes a,b --out-name x.mp4` | Renders a subset. |
| `render.mjs --readme docs/assets/demo` | Also writes the README copies: `rt-gaia-demo.mp4` (CRF 27, about 10 MB) and `demo-preview.gif` (about 20 seconds of highlights, 800 px wide) and `phone-preview.gif` (the phone scene, cropped to the phone, 360 px wide). GitHub plays inline only videos uploaded through its web interface, so the README shows the animated preview and links to the MP4. The highlights are listed in `PREVIEW` in [`render.mjs`](render.mjs), positioned relative to the captions so that they survive a new take. |
| `record.mjs --set <name> --lang zh-TW --out <dir>` | Records another scene set instead of the demo (`render.mjs` takes the same `--set` and `--out`): `validation` (dose calculation and inverse planning checks), `physicist` (a physicist's plan from prescription to independent recalculation), `tutorial` (a step-by-step lesson from sign-in and import to sending the plan to a TPS; it needs an empty library and `DEMO_IMPORT_ZIP`, see [`scenes-tutorial.mjs`](scenes-tutorial.mjs)) and `techniques` (one video per technique: placing beams by hand, VMAT, 3D conformal, conformal arcs, electrons and IMPT; record it after `tutorial`, and render each video with its own scenes as listed in `VIDEOS` in [`scenes-techniques.mjs`](scenes-techniques.mjs)) `registration` (MR to CT: rigid, deformable with MIND, checking the result and propagating structures, on its own stack with the RIRE case; see [`scenes-registration.mjs`](scenes-registration.mjs)) and `nninteractive` (drawing structures with the nnInteractive plugin: a point, a box, a lasso, a scribble, excluding and undoing; see [`scenes-nninteractive.mjs`](scenes-nninteractive.mjs)). The scenes check what they show (beam angles, drawn beams, results) and stop when something is wrong. Set `DEMO_DISPLAY` when display `:99` is taken. |
| `render.mjs --play 1` | Renders at the recorded speed. By default the video plays 1.2 times faster than it was recorded (the scenes are performed at a human pace). |

Each scene has a `setup` step that prepares the screen without recording and a `run` step that is
recorded. Captions are timed with `rec.cue(...)`; `rec.mark('fast', ...)` marks a section that the render
speeds up (for example waiting for AI inference) and labels as sped up. The phone scene runs in a
second, phone-sized browser and is placed in the middle of the frame.

If the application shows a native browser dialog during a take, the recorder accepts it so that the take
does not hang, and lists it at the end: check that part of the video.
