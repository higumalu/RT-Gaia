# plugin-nninteractive

Interactive 3D segmentation for RT-Gaia (plugin contract v1) with [nnInteractive](https://github.com/MIC-DKFZ/nnInteractive) (MIC-DKFZ). While drawing a structure, click the target, drag a box, circle it with a lasso or scribble across it on one slice; the model segments the object in 3D and the result is written straight into the selected structure. Each prompt is one undo step, like a brush stroke, and is saved like any other edit.

RT-Gaia is research software. It is not a medical device, has not been cleared or approved by any regulatory authority, and must not be used for clinical decision making. Contours produced with this plugin are research outputs; review them like any other contour, and use only de-identified data.

## Models and licenses

| Component | License |
|---|---|
| This plugin | Apache-2.0 |
| nnInteractive code (`nnInteractive`, `nninteractive-client`) | Apache-2.0 |
| nnInteractive v1.0 weights ([Hugging Face](https://huggingface.co/MIC-DKFZ/nnInteractive)) | **CC BY-NC-SA 4.0: non-commercial use only** |
| nnU-Net (`nnunetv2`) | Apache-2.0 |
| PyTorch | BSD-3-Clause |

The weights are not part of the plugin. nnInteractive downloads them (about 400 MB) the first time a session starts, into `NNINTERACTIVE_MODEL_DIR` (default `~/.nninteractive`); the model folder carries its `LICENSE`. The manifest lists the weights in `soup` with `kind: "model-weights"`, so the admin **Plugins** tab marks them as non-commercial.

## How it works

One interactive session is one RT-Gaia plugin job:

1. The first time the user prompts with the tool, the panel starts a job with `POST /api/v1/plugins/nninteractive/run` (for an Autopilot run, the RT-Gaia server does; see [Agents](#agents)). Its only parameter is `mask_grid`, the grid of the structure being drawn; the image is the series in the structure's frame of reference that is shown.
2. The plugin downloads the image (resampling it onto `mask_grid` if the two grids differ), loads the model, and reports `ready`. The model goes onto the GPU only now.
3. Each prompt goes through RT-Gaia's proxy to the plugin's custom endpoints. Before a prompt, the tool compares the structure's local revision with the one it saw after its own last write. If something else changed the structure since (undo, the brush, another user), it first sends the structure's current mask, and nnInteractive starts over from it.
4. The plugin answers with the block that changed; the tool writes it into the structure with `applyPatch` and `endStroke`.
5. Switching to another structure keeps the session (the model does not depend on the structure); the next prompt starts over from that structure's current mask.
6. **Finish** in the panel, leaving the case, closing the page, or 10 idle minutes end the session. The job completes and the GPU memory is released (the plugin process keeps its CUDA context, about 0.5 GB). A later prompt starts a new session by itself.

Custom endpoints (RT-Gaia proxies them as `/api/v1/modules/nninteractive/...`):

| Method | Path | Body | Answer |
|---|---|---|---|
| GET | `/sessions/{job}` | | `status` (`loading`, `ready`, `failed`), `shape`, `device`, `scribble_thickness` |
| POST | `/sessions/{job}/seed` | `box`, `bits` (or `box: null` for an empty structure) | `voxels` |
| POST | `/sessions/{job}/interact` | `kind` (`point`, `bbox`, `scribble`, `lasso`), `positive`, and `point` or `box` (+ `bits`) | `box` of the change (or `null`), `bits`, `ms` |
| POST | `/sessions/{job}/close` | | `204` |

Indices are `(k, j, i)` on `mask_grid`; a box is half-open `[[k0, k1], [j0, j1], [i0, i1]]`. Boxes, scribbles and lassos lie on one slice: one of the three ranges has length 1. `bits` is the block's voxels in `(k, j, i)` order, packed eight per byte with the lowest bit first (`numpy.packbits(..., bitorder="little")`) and base64-encoded. Only the user who started a session can use it (`X-RTGaia-Actor`), with at least the `contourer` role; a session that has ended answers `410`.

## Agents

Both kinds of agent run contour with this plugin (see [Agents](../../docs/agent.md)):

- **Copilot** (the Agent panel in the viewer) uses the commands the UI bundle registers (`@rtgaia/sdk` 0.1.3): `nninteractive.point` (`structure_id`, `world` in patient coordinates, `positive`) `nninteractive.box` (`structure_id`, two `corners` on the slice shown in the axial viewport, `positive`), `nninteractive.lasso` and `nninteractive.scribble` (`structure_id`, `points` on that slice, `positive`; since 0.1.5) do what a click, a box, a lasso or a scribble does and wait for the result; `nninteractive.close` ends the session. The session belongs to the user's tab, as when they contour by hand, and is opened on the case shown in that tab (since 0.1.6 also when the panel is closed, so a second tab with another case does not take it).
- **Autopilot** (an external agent over MCP) does not load the UI bundle. The RT-Gaia server starts a job for the run, in the name of the user whose agent key started it (with at least the `contourer` role), and calls the custom endpoints itself: it seeds from the structure's current mask, sends the points, boxes, lassos and scribbles the agent aimed (on an axial, coronal or sagittal slice; the server rasterizes lassos and scribbles the same way the panel does), and writes the result into the structure. The job id is kept with the run, so after an RT-Gaia restart the run carries on in the same session; the session is closed when the run ends.
- In both, every prompt is aimed and checked on three planes before it reaches the plugin, and an agent's undo writes the structure back as it was before the prompt; the next prompt then starts over from that mask (step 3 above). See [Aim, then prompt](../../docs/agent.md#aim-then-prompt).

What this means for setting the plugin up:

- Register it under its own id, `nninteractive`. Autopilot looks for the active plugin with that id; when there is none (not registered, disabled, quarantined), the agent is told that the server has no nnInteractive plugin.
- **Sessions.** Every person contouring with the tool (by hand or through Copilot in their tab) and every active Autopilot run holds one session. Set `RTGAIA_NNI_SESSIONS` to the number you expect at the same time, within the GPU's memory (a session can peak at 9 GB). When all sessions are taken, an Autopilot run's first prompt is told at once that nnInteractive could not start, instead of waiting.
- **First use.** The weights are downloaded the first time a session starts (about 400 MB). The server waits up to three minutes for a session to become ready, then answers the agent that the model did not load in time; start one session by hand after installing so the first agent run does not pay for the download.
- **Idle sessions.** `RTGAIA_NNI_IDLE_S` also applies to agent runs. When an agent pauses longer than that (or a person pauses its run), the session ends and the next prompt opens a new one that starts from the structure as it is, so nothing is lost. An agent that disappears without finishing keeps its session until the run is stopped for lack of news (Admin → Agent, five minutes by default) or the session's idle time ends, whichever comes first.
- **Trying it without a GPU.** `RTGAIA_NNI_ENGINE=fake` is enough for both kinds of run. `scripts/verify-agent.mjs` drives Copilot and Autopilot over MCP end to end in headless Chrome against a running RT-Gaia with the plugin registered; its header lists the stack it expects.

## Run it locally

Contract and interface tests use the `fake` engine, which needs no model and no GPU: a point takes the connected region within 150 of the clicked value and 20 voxels, a box, lasso or scribble takes that area.

```sh
# From the repository root
uv run pytest packages/rtgaia-plugin-sdk/tests/test_e2e_nninteractive.py
```

Real inference needs the optional `inference` dependencies (PyTorch, nnInteractive) in the plugin's own environment, outside the RT-Gaia workspace. An NVIDIA GPU is strongly recommended: nnInteractive recommends 10 GB of memory, and a session peaked at 9 GB on a head-and-neck sized CT.

```sh
cd examples/plugin-nninteractive
uv sync -p 3.12 --extra inference
RTGAIA_PLUGIN_TOKEN=change-me RTGAIA_PLUGIN_ARTIFACTS=/tmp/nni-artifacts \
  .venv/bin/uvicorn plugin:app --port 8703
```

The contract check opens a session on a synthetic phantom and waits until it ends, so start the plugin with a short `RTGAIA_NNI_IDLE_S` (for example `5`) for the check, then run, at the repository root:

```sh
uv run rtgaia-plugin-check http://127.0.0.1:8703 --token change-me --no-results
```

The UI bundle (`ui/dist`) is not in the repository: build it first (see [Panel and tool](#panel-and-tool)), then start the plugin, which serves whatever is in `ui/dist` at start-up. Without it the plugin still registers and Autopilot runs still work, but the viewer has no nnInteractive panel, tool or agent commands.

`scripts/dev-plugins.sh start` starts it next to the other example plugins on port 8703. Register the endpoint with its token in the admin **Plugins** tab.

`scripts/verify-nninteractive.mjs` drives the whole flow in headless Chrome against a running RT-Gaia with the plugin registered: it opens a case, adds a structure in the panel, clicks, undoes and clicks again, excludes, draws a box, and finishes the session.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `RTGAIA_NNI_ENGINE` | `nninteractive` | `nninteractive` or `fake` |
| `RTGAIA_NNI_DEVICE` | `gpu` | `gpu` (falls back to the CPU when no CUDA device is available) or `cpu` |
| `RTGAIA_NNI_SESSIONS` | `2` | Sessions at the same time; more are refused and the user is told the plugin is busy |
| `RTGAIA_NNI_IDLE_S` | `600` | A session without prompts for this many seconds ends |
| `RTGAIA_NNI_MODEL` | nnInteractive's recommended model | Model id, for example `nnInteractive_v1.0` |
| `NNINTERACTIVE_MODEL_DIR` | `~/.nninteractive` | Where the weights are downloaded |
| `RTGAIA_PLUGIN_TOKEN`, `RTGAIA_PLUGIN_PUBLIC_URL`, `RTGAIA_PLUGIN_ARTIFACTS` | | SDK settings; see the [SDK reference](../../packages/rtgaia-plugin-sdk/README.md#configuration) |

Prompts from different sessions run one at a time on the GPU.

## Panel and tool

The panel appears in the right sidebar when **nnInteractive** is turned on in the **Plugins** menu:

- **Structure to draw**: the structures the user may edit, and a field to add a new one. Choosing one also selects the tool.
- **Prompt**: point, box, lasso or scribble, and include or exclude. Holding Shift while prompting does the opposite.
- The session's state (not started, loading, ready on GPU or CPU, the last prompt's time), **Start over** (forget the previous prompts and continue from the structure as it is) and **Finish**.

The tool (✋ in the toolbar) needs an editable structure. Points work in any view; boxes, lassos and scribbles need a slice aligned with the image axes (axial, coronal or sagittal). Structures of 4D series are not supported.

The panel's text is in Traditional Chinese with English translations in `ui/src/en.ts`. Build and check it with the viewer's toolchain:

```sh
cd apps/viewer
npx tsc -p ../../examples/plugin-nninteractive/ui/tsconfig.json --noEmit
npx vite build --config ../../examples/plugin-nninteractive/ui/vite.config.ts
node ../../examples/check-ui-bundle.mjs ../../examples/plugin-nninteractive/ui/dist/index.js nninteractive 0.1.6
```

The geometry, rasterization and wire format live in `ui/src/model.ts` and are tested by `apps/viewer/tests/plugin-nninteractive-ui-model.test.ts`. The bundle needs `@rtgaia/sdk` 0.1.3 or later: 0.1.2 lets a tool read a structure's local mask, 0.1.3 adds the agent commands.

**Upgrading.** When you change the plugin, raise `VERSION` in `plugin.py` (the manifest and the bundle report it), rebuild `ui/dist`, run `check-ui-bundle.mjs` with the new version, and restart the plugin. RT-Gaia sees the new version on its next health check, validates the manifest, re-pins the bundle and offers open viewer pages a reload in the **Plugins** menu. A rebuilt bundle with an unchanged version puts the plugin in quarantine. Restarting the plugin ends the sessions it has open, so upgrade while nobody is contouring and no agent run is active.

## Not done

- No Docker image or Compose service yet; run it from its own environment.
- No remote mode (nnInteractive's own client and server could provide one).
- nnInteractive's own undo is not used: the viewer's undo reverts the structure, and the next prompt starts over from it.
