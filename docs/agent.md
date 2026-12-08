# Agents

An agent is a language model that works in RT-Gaia through **commands**: the same actions the interface offers, with a description and a parameter schema. Inside the viewer, an agent can take a patient summary, list the regions of interest the plan needs, and contour them with the nnInteractive plugin while you watch (**Copilot**). To let an agent work through a case on its own (**Autopilot**), connect an external agent such as Claude Code, Codex, Gemini CLI or Hermes through the MCP server with a key you create: it uses RT-Gaia's services directly, without a browser, and you follow, pause or stop it from the Agent panel.

RT-Gaia is research software. It is not a medical device, has not been cleared or approved by any regulatory authority, and must not be used for clinical decision making. Structures an agent draws are research outputs and go through the usual review and sign-off.

Two rules hold everywhere: what an agent did is always marked as the agent's, and it can be undone. Within the permissions an administrator sets, agents are otherwise free to work; there is no separate review step to clear.

## In the viewer: the Agent panel

Press **Agent** in the toolbar. The panel opens in the right sidebar and works in any task; the agent switches tasks itself.

1. **Start.** Choose an agent (an administrator sets them up) and paste a patient summary: diagnosis, stage, site, size, treatment. The templates add a request such as "contour all OARs and targets". You can also choose **Chat** and ask for anything the commands allow.
2. **Plan.** The agent lists the ROIs: name (TG-263), target or organ at risk, drawn, derived (CTV, ITV, PTV, Lungs-GTV and other margin or boolean structures) or computed from the image (the body outline), and waits until you have checked the list: untick, rename or add ROIs, then press **Start contouring**. You can still add or skip ROIs in the progress table while it runs. When the summary names a site (lung, oesophagus, breast, head and neck, brain, liver, pancreas, pelvis, in English or Chinese), RT-Gaia adds the organs at risk usually contoured there that the agent left out, so a one-line request such as "draw the lung OARs" still covers the heart, cord and oesophagus. Each lung is drawn on its own and Lungs becomes a derived structure; the body outline (External) is computed from the image by the **Body outline** operation instead of being clicked out.
3. **Model.** When the automatic segmentation plugin (nnU-Net, TotalSegmentator by default; see `examples/plugin-nnunet`) is enabled, the organs at risk it covers are marked **Model** in the plan and contoured by it in one run, about a minute, before any clicking: RT-Gaia runs the plugin as the user, combines its labels into the planned structures (the lung lobes into Lung_R, Lung_L and Lungs), writes them into `<name>_AI` structures marked as the agent's and drops the plugin's temporary results. Each one goes through the same checks and three-plane look as a drawn one; one with a warning is left for you to check. An organ the model does not cover, or all of them if the model fails, is drawn with nnInteractive instead.
4. **Contour.** For each remaining ROI the agent creates a structure named `<name>_AI`, picks a slice from an overview of the scan (and the slices it expects the ROI to span), and prompts nnInteractive: include or exclude points, a box (for a tumour, a node or a compact organ), a lasso around a large or irregular organ, a scribble along a long thin one, another slice, undo, or done. A box, lasso or scribble can also remove what it covers. Every prompt is aimed first (see [Aim, then prompt](#aim-then-prompt)). The panel shows the picture it looked at (with its earlier clicks marked), what it did, and how the volume changed; its reasoning is folded away. The same clicks appear on the image: green circle include, red cross exclude, yellow box, lasso or scribble (red when it removed), grey for prompts it undid. The budget counts prompts that ran (twelve per ROI by default); moving to another slice, a refused or unconfirmed aim and an undo only count towards a limit of twice as many turns.
5. **Derive.** After drawing, the agent builds each derived structure from the drawn ones: it gives a recipe (for example `Lung_L ∪ Lung_R`, or `CTV, expand 5 mm (superior 7, inferior 7)`, or `CTV, expand 5 mm, close 5 mm` to fill dents), and RT-Gaia runs it as **Boolean**, **Expand / shrink**, **Opening** and **Closing** operations on a new `<name>_AI` structure, marked as the agent's and undoable like any other. The recipe is the structure's note in the review table. A structure built from a target that is waiting for confirmation waits too, with a note to rebuild it if the target changes. If the drawn structures are not enough (a PTV whose GTV was skipped), it says so and builds nothing.
6. **Plan** (when **Then plan (prescription, optimization, dose)** is ticked at the start). After the derived structures, the agent ends its nnInteractive session (freeing the GPU for the optimization) and prescribes the course from the summary (total dose of each planning target, number of fractions, VMAT or IMRT, and why), RT-Gaia applies the goal template for the site it recognised (thorax, head and neck, brain, abdomen, prostate; the generic one for five fractions or fewer or an unknown site) to the agent's structures and saves the prescription and goals as a goal set, which shows in the **Inverse planning** panel. It then starts the optimization (VMAT: two full arcs; IMRT: seven equally spaced beams) and waits for it; only the balanced plan is made deliverable (no trade-off plans), which takes about 5 to 10 minutes for a thoracic VMAT plan. You can pause or stop meanwhile. When the job is done, the agent loads the dose of the best candidate (deliverable first, then the fewest goals missed) into the Dose panel and evaluates every goal. The prescription waits for the physician to confirm, like the targets; the plan is a research plan on a demo beam model, and the hand-over lists the goals it missed. The goal set, the optimization and the loaded dose are marked as the agent's: **Undo what the agent did in this run** deletes the goal set (unless a person edited it), cancels the job if it is still running and removes the dose.
7. **Hand-over.** The run is finished. The review table lists every structure with its volume, the usual adult range and overlaps with other structures, plus the agent's own note on what looks reliable, what needs checking and what is still to do. A structure the run stopped before checking says **Not drawn** (empty) or **Not checked yet**, never that the checks passed. Going through the table is optional; it is a convenient place to accept, fix or delete structures.

When the agent says it is done with a structure, RT-Gaia checks it with numbers instead of trusting it: the volume must be in the usual range for that organ (for a target, the range follows from the size in the summary), it must not overlap other structures it should not overlap, its size must fit the organ (the width of a tubular organ such as the spinal cord on an axial slice, the head-to-foot length of the others), and the last look at it must not have warned that it leaked (to the image edge, into air, too wide or too long). If the check fails and steps remain, the agent is told why and has to fix it. Targets always stop for physician confirmation.

### Aim, then prompt

A single slice is not enough to tell whether a click is on the right organ, and a first prompt that leaks makes every later correction harder. So in Copilot and Autopilot alike, every nnInteractive prompt goes through the same steps, done by the agent itself (no person has to approve them):

1. **Aim.** The agent names a point, a box, a lasso or a scribble on a slice. RT-Gaia answers with one picture of the axial, coronal and sagittal planes through the point (or the centre of the shape), zoomed around it, with a cyan cross there and the shape drawn in, plus the HU there and around it, whether it is inside the body, and which structures it falls in; for a lasso or scribble also how much of it lies outside the body or inside another structure. Nothing is drawn yet.
2. **Check.** RT-Gaia refuses points that are obviously wrong: outside the body, or inside another structure the one being drawn must not overlap (a heart point inside the lung; a target inside an organ such as the lung is allowed). An HU that is unusual for the organ is only a warning, as contrast and lesions change it. The agent itself says what it sees at the cross in each of the three planes; Copilot runs the prompt only when the model confirms, Autopilot requires the three descriptions. They are kept with the step.
3. **Prompt.** nnInteractive runs and the result is written into the structure. An aim is used once, and only while the structure is as it was when the agent aimed.
4. **Look.** The agent gets the three planes through the point with the new outline, the structure's extent (first and last slice in each direction, size in mm, number of pieces) and warnings: it reaches the image edge, contains air, is too wide or too long for the organ, has an unusual volume, or overlaps a neighbour. Going beyond the slices the agent guessed is only a note, because the guess is often off and a good result taken back costs more than one checked.
5. **Undo.** If a prompt went wrong, the agent undoes it, or goes back to how the structure was after any earlier step (step 0 is empty), instead of patching it with excludes. Each undo is a new version, marked as the agent's. Undone prompts stay on the pictures in grey so the agent does not repeat them. An undo is refused when someone else changed the structure since. Small models sometimes take back a good result, so when the look raised no warning that the structure leaked (a note that it is small or longer than guessed does not count), the agent first has to say what is wrong: Copilot shows the model the three planes again with the volume and the expected range, and undoes only if it points at a mistake or the volume is clearly off; Autopilot's `undo` then requires a `why`. When the numbers already say the structure took in too much (a target far larger than the size in the summary, a tubular organ too wide, an organ too long, an unexpected overlap), Copilot undoes without asking.

Each aim is one step under **Earlier runs**, with the three-plane picture the agent looked at; **Follow along** moves your crosshair to the point it aimed at. In Copilot each prompt takes two model calls (deciding and confirming), which the call budget allows for.

While it runs:

- **Pause** and **Continue**. Touching the image (click, drag, scroll, or a key while the image has focus) also pauses the agent, so it never fights you for the viewer. Where the agent clicks always follows the picture it looked at, even if you moved the view in the meantime.
- **Take over** hands the viewer and nnInteractive to you; press **Continue** when you are done and the agent carries on with the next ROI.
- **Stop** ends the run after the current step.
- Functions the administrator set to *ask each time* stop for **Allow once**, **Allow for this run** or **Decline**.
- Time you spend paused or after **Take over** does not count against the run's time budget. While a run is active the tab reports to the server every minute. If the tab is closed or loses its connection, the server marks the run stopped once it has had no news for the time set by the administrator (five minutes by default) and revokes its key; a tab that comes back later shows why the run stopped and does not carry on.

In the review table, **Accept** (or **Confirm** for targets) records that you looked at the structure and can remove the `_AI` suffix; **Fix it myself** selects the structure and opens nnInteractive; **Agent retry** draws it again, optionally with a hint ("the tumour is at the left hilum on slice 61"); **Delete** removes it. **Accept all OARs that passed the checks** accepts those in one go.

How you can tell what an agent did:

- Structures an agent drew carry an **AI** badge in the structure list (hover for which agent and run); after a person edits them it reads **AI + human**. A structure a person drew that an agent then changed reads **AI-edited**.
- In a structure's version history, every version an agent made is noted `agent:<run or key>`.
- Every write an agent makes is recorded in the audit log with `via: agent:<name>`.
- The worklist shows **Agent n** on cases agents worked on, and **Agent running** while one is at work.

**Earlier runs** at the bottom of the panel lists the runs on this case: who, when, which agent, the outcome, and every step with the picture the agent saw. **Undo what the agent did in this run** deletes the structures it created (they go to the holding area and can be recovered) and puts the structures it edited back to the version before it touched them, as a new version. It leaves alone anything a person edited afterwards and anything already approved, and says so. Below the runs, **What external agents did on this case** lists writes made with agent keys (for example through MCP); their structure changes can be taken back from the version history.

## Autopilot: an external agent over MCP

Autopilot runs outside the browser. An external agent (Claude Code, Codex, Gemini CLI, Hermes…) connects through `scripts/rtgaia-mcp.py` with your agent key (see below) and works on the server's own services: it opens a run on a case, looks at pictures the server draws, prompts nnInteractive, checks structures with numbers and hands over. Nothing depends on your tab: you can close it, and the run is not affected by your browser losing its connection.

1. **Start.** The agent finds the case (`list_cases`) and starts a run (`start_run`, with a short summary of what it was asked). From then on everything it writes belongs to this run.
2. **Look.** `overview` returns every n-th axial slice in one picture, labelled with the slice numbers the viewer shows. `view` returns one axial, coronal or sagittal slice with a 0–1000 ruler on all four sides, the outlines of the structures (the one being drawn thick) and its earlier prompts on that slice; with a point and `fov_mm` it zooms in, and the ruler still shows the numbers of the whole slice. The pictures are drawn by the server with the same orientation as the viewer.
3. **Contour.** `auto_contour` with the names in `start_run`'s `model_rois` contours those organs at risk with the automatic segmentation model in one go (a `<name>_AI` structure each, one undoable step each; names it does not cover come back in `missing`). For the rest, `create_structure` (TG-263 name with `_AI`), then for every prompt `aim` (a point, a box, a lasso or a scribble, each to include or exclude, on any plane, with positions read off the ruler, and optionally `expect_slices`) and `prompt` with the `aim_id` it returned and what it saw in each plane. The server runs nnInteractive, writes the result into the structure and answers with the volume, the three planes through the point and the warnings. `operate` runs a structure operation instead: `body` computes the body outline (External) from the image; derived structures are built on a new structure with `boolean` (`other_structure_ids`, `mode` union, intersect or subtract) and then `margin` (`mode` expand or shrink, `margin_mm`, and `right_mm` … `inferior_mm` where a side differs); `open` and `close` take a ball (`radius_mm` and the same six directions); `fill_holes`, `remove_islands` and `smooth` tidy up. `undo` takes back the last prompt or operation, or goes back to an earlier step; `inspect` shows a structure's three planes, extent and warnings at any time. The number of prompts per structure is limited by the budget (operations do not count); undoing does not give prompts back. `start_run` also returns `standard_rois`, the organs at risk usually contoured for the site the summary names.
4. **Check and hand over.** `structure_checks` compares volumes with the usual range and looks for overlaps. `finish` ends the run with what looks reliable, what a person should check and what was not done.

In the viewer, the run appears under **Earlier runs** within a few seconds and opens by itself:

- Its steps come in as they happen, with the pictures the agent looked at (for each aim, the three planes it checked). **Follow along** moves your crosshair to the point the agent aimed at (or your axial view to the slice it looked at). Its outlines appear on your screen as it draws, and the structure list follows.
- **Pause** stops it from acting: until you press **Continue**, every call it makes is refused with "paused" and a hint to wait and try again. **Stop** ends the run and revokes its key; the agent is told the run has ended.
- Afterwards the run shows its hand-over, and **Undo what the agent did in this run** works as for any run. Structures it deleted disappear from everyone's views at once.

A run that hears nothing from its agent for the time set by the administrator is stopped. If the server restarts during a run, the agent carries on where it was: the prompt budget and its earlier prompts are kept.

Autopilot needs the nnInteractive plugin registered on the server. Each active run holds one nnInteractive session, as a person contouring with the tool does; when the plugin's sessions are all in use, the agent is told the plugin is busy. An agent that disappears without calling `finish` keeps its session until the run is stopped for lack of news.

On a phone the panel shows progress and the review table; start runs on a computer or tablet.

## Administration: Admin → Agent

**Model connections.** These are the models for Copilot and Chat in the panel; external agents bring their own. Each connection is an OpenAI-compatible `/chat/completions` endpoint: a local llama.cpp server, vLLM or Ollama, or a cloud provider's compatible endpoint. Set the base URL, the model name and, for cloud providers, the key. Keys stay on the server and are shown masked. **Local** is your statement that data does not leave your network; the panel shows it next to the agent's name. **Can see images** must be on for contouring. `extra` is merged into every request as is (for example `{"reasoning_effort": "low"}` or a model's chat-template options). **Test connection** sends one short request.

**Functions agents may use.** Reading is always allowed. Writing is set per function group (cases and viewing, structures, plugins, dose, planning, registration, library and import): **Allow**, **Ask each time**, or **Deny**. The server enforces the same table for every request an agent makes, whether from the panel or through MCP.

**Dangerous operations** (review and sign-off, deleting, export and sending to DICOM nodes, system settings) are off by default. When you turn one on, a person must still press **Allow** in the panel each time; an external agent can use it once it is turned on, and its own client (Claude Code, Codex and others) is where a person approves each call. Accounts, passwords and the agents' own settings and keys are never open to agents.

*Ask each time* is answered in the Agent panel. Agents outside the viewer (agent keys, MCP) have no panel: for them *Ask each time* counts as *Allow*, and the agent's own client (Claude Code, Codex and others ask before each tool call) is where a person approves. Use *Deny* or a read-only key to keep an outside agent from writing.

**Budget.** Prompts per ROI (default 12), ROIs per run, model calls per run, minutes per run, the output limit per call, how long the model's reasoning may run before it counts as runaway, and how many minutes a run may go without news before it is stopped (2–240, default 5): a Copilot tab that was closed or lost its connection, or an external agent that stopped calling. Past a limit, the run stops and hands back to a person.

## Outside the viewer: MCP and agent keys

Create a key in the account menu: **Agent keys** → name it after the agent, choose a role limit (never above your own role), read-only or not, and how many days it lasts. The key is shown once. It acts for you, with the administrator's agent permissions on top; revoke it there at any time. Administrators see and can revoke everyone's keys.

`scripts/rtgaia-mcp.py` is a stdio MCP server that needs only Python 3.10 or later. It offers `whoami`, `list_routes` (the API routes this key may call; with `detail` and a `filter`, also their parameters, body and full description), `call_api`, `list_structures` and `structure_checks`, and for Autopilot `list_cases`, `start_run`, `overview`, `view`, `create_structure`, `aim`, `prompt`, `undo`, `operate`, `auto_contour`, `inspect`, `run_status` and `finish` (pictures come back as images). While a run is open, every call uses that run's key, so what the agent writes is marked as the run's and can be undone in one go.

Claude Code:

```sh
claude mcp add rt-gaia -e RTGAIA_URL=https://rt-gaia.example -e RTGAIA_AGENT_KEY=rta_… -- python3 /path/to/rt-gaia/scripts/rtgaia-mcp.py
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.rt-gaia]
command = "python3"
args = ["/path/to/rt-gaia/scripts/rtgaia-mcp.py"]
env = { RTGAIA_URL = "https://rt-gaia.example", RTGAIA_AGENT_KEY = "rta_…" }
```

Gemini CLI and other clients that take an `mcpServers` object:

```json
{
  "mcpServers": {
    "rt-gaia": {
      "command": "python3",
      "args": ["/path/to/rt-gaia/scripts/rtgaia-mcp.py"],
      "env": { "RTGAIA_URL": "https://rt-gaia.example", "RTGAIA_AGENT_KEY": "rta_…" }
    }
  }
}
```

Agents without MCP can call the API directly with `Authorization: Bearer rta_…`; `GET /api/v1/agent/routes` lists what the key may call.

## Commands

The viewer's commands are listed with their descriptions and parameter schemas in the chat mode's instructions to the model (so **Chat** can also prescribe, optimize and evaluate on request), and plugins can add their own (`registerModule({ commands })`, SDK 0.1.3; see the [plugin guide](plugins.md)). The built-in ones:

| Command | Writes | Purpose |
|---|---|---|
| `viewer.state` | | The open case, its structures (with volumes) and the viewports with their current slice |
| `viewer.goto_slice` | | Move a viewport to a slice |
| `viewer.snapshot` | | A picture of a viewport, with a 0–1000 ruler and earlier clicks marked |
| `viewer.overview` | | Every n-th slice in one picture, labelled with slice numbers |
| `viewer.point` | | A ruler position to patient coordinates (LPS, mm) |
| `viewer.crosshair`, `viewer.show_structures`, `viewer.wait_saved` | | Move the crosshair, show or hide structures, wait until edits are saved |
| `structure.create`, `structure.select`, `structure.undo` | create, undo | Create and select structures, undo the last edit |
| `structure.checks` | | Volume against the usual range, overlap with other structures |
| `structure.aim` | | Three planes through a point, box, lasso or scribble before prompting, with the HU, body and structure checks |
| `structure.inspect` | | Three planes through a structure, its extent and leak warnings |
| `structure.auto_contour` | plugins | Contour organs at risk with the automatic segmentation model in one run |
| `structure.list_ops`, `structure.run_op` | run_op | Server-side structure operations (margins, booleans, smoothing) |
| `nninteractive.point`, `nninteractive.box`, `nninteractive.lasso`, `nninteractive.scribble`, `nninteractive.close` | point, box, lasso, scribble | nnInteractive prompts in patient coordinates (from the plugin) |
| `planning.context` | | Machines, structures with their ROI type and TG-263 name, clinical plans and goal templates |
| `planning.suggest` | | Goals from a template for a prescription, matched to the structures (`_AI` names included) |
| `planning.save_goals` | planning | Save a prescription, fractions and goals as a goal set (shown in the Inverse planning panel) |
| `planning.optimize` | planning | Start an inverse planning job: VMAT (two full arcs by default) or IMRT (seven beams by default); only the balanced plan is made deliverable unless `candidates` (up to 3) asks for trade-off plans |
| `planning.jobs`, `planning.wait` | | Progress of the jobs; each candidate with whether it is deliverable and the goals it misses |
| `planning.load_candidate` | planning | Load a candidate's Monte Carlo dose as a temporary dose |
| `planning.evaluate`, `dose.list`, `dose.dvh` | | Judge a dose against goals; the open doses; DVH statistics |
| `dose.calculate`, `dose.calc_status`, `dose.load_calc` | dose | Recalculate a plan of the case with GPU Monte Carlo or CCCS, follow it, load the result |
