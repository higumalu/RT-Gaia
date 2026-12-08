# RT-Gaia user guide

This guide explains how to use RT-Gaia in a web browser: finding and importing DICOM data, viewing images with structures, dose and plans, contouring, measuring, reviewing and exporting. It is written for clinicians, medical physicists, dosimetrists and researchers.

For installation, accounts, DICOM nodes and storage, see the [administration guide](administration.md). For writing plugins, see [plugins](plugins.md). Supported DICOM objects and network services are listed in the [DICOM conformance statement](dicom-conformance.md).

> **Research software.** RT-Gaia is research software. It is not a medical device, has not been cleared or approved by any regulatory authority, and must not be used for clinical decision making. Use only de-identified data for testing and demonstrations.

## Contents

- [Introduction](#introduction)
- [The library page](#the-library-page)
- [The viewer](#the-viewer)
- [Structures and contouring](#structures-and-contouring)
- [Dose](#dose)
- [Plans](#plans)
- [Inverse planning (experimental)](#inverse-planning-experimental)
- [Brachytherapy (research)](#brachytherapy-research)
- [BNCT (research)](#bnct-research)
- [3D view](#3d-view)
- [4D and dynamic images](#4d-and-dynamic-images)
- [Measurements](#measurements)
- [Review, approval and export](#review-approval-and-export)
- [Plugins](#plugins)
- [Agents](#agents)
- [Phones and tablets](#phones-and-tablets)
- [Settings, help and shortcuts](#settings-help-and-shortcuts)
- [Troubleshooting](#troubleshooting)

## Introduction

### What RT-Gaia is

RT-Gaia shows planning CT, CBCT, MR and PET images together with structure sets (RTSTRUCT), dose (RTDOSE), treatment plans (RTPLAN) and spatial registrations (REG). Everything you open is placed in one shared 3D space (plus time, for 4D data): a CBCT registered to the planning CT is drawn in the CT's coordinates together with its own structures and dose, and the crosshair, readout and measurements refer to the same physical point in every view.

The server does the heavy work (loading DICOM, resampling, dose statistics, 3D rendering), so your computer does not need a dedicated graphics card.

RT-Gaia has two main pages:

- The **library page** (**RT-Gaia · Library**): browse, search, import and select data.
- The **viewer** (**RT-Gaia · Viewer**): look at a case, contour, measure, review and export.

Switch pages with the brand menu: click the RT-Gaia logo and name at the top left. The same menu has **Export log**, **Trash**, the **Language** switch and, for administrators, the administration pages.

### Browser requirements

- RT-Gaia is developed and tested with Google Chrome. Use a current version of Chrome or another Chromium-based browser (for example Microsoft Edge) on a desktop computer, and Chrome on Android phones and tablets.
- Other browsers, including Safari and any browser on iPhone or iPad, are not tested.
- WebAssembly must be enabled (it is by default). Image reslicing runs in a WebAssembly module in the browser.

### Signing in

Accounts are created by an administrator. You receive a username and usually a temporary password.

1. Open the address of your RT-Gaia server. You can switch between **中文** and **English** on the sign-in page.
2. Enter your **Username** and **Password** and click **Sign in**. **Show** reveals the password while you type.
3. If the password is temporary, RT-Gaia asks you to change it before you can do anything else (**Please change your temporary password first**).

Password rules (defaults; your administrator may change the minimum length):

- at least 12 characters;
- must not contain your username;
- must not be a single repeated character or a common password.

After 5 failed attempts the account is locked for 15 minutes (default). An administrator can unlock it earlier.

You stay signed in for 12 hours in that browser. Your name and role are shown at the top right, next to **Change password** and **Sign out**. Changing your password signs out your other devices.

After signing in, RT-Gaia reopens the case you had open, or shows the library page.

A brand-new installation shows **Create the first administrator** instead of the sign-in form; see the [administration guide](administration.md). Some test installations run without accounts: there is then no sign-in page and no user name in the header.

### Roles

Every account has one role. Higher roles include everything the lower roles can do.

| Role | What it allows |
|---|---|
| **Viewer** | Browse and search the library, open cases, view images, structures, dose, plans and 3D, compute DVHs (including export) and temporary dose-operation results. Cannot change data. |
| **Contourer** | Import DICOM, pull from and send to DICOM nodes, create and edit structures in your own structure sets, measure, adjust and commit registrations, export RTSTRUCT, save dose results as RTDOSE, run plugins whose minimum role is Contourer. |
| **Approver** | Approve, reject and reopen structures. |
| **Admin** | Manage users, DICOM nodes, service settings and plugins; view the audit log and the **Archive**; remove data from the library; edit other users' structure sets. |

Each plugin declares its own minimum role; plugins you may not use are shown disabled in the **Plugins** menu.

### Help inside RT-Gaia

- **Help ▾** at the right end of the viewer's task bar offers **Keyboard and mouse** (also opened with `?` or `F1`), **Feature tour**, **Task: draw a structure** and **User guide** (a short in-app version of this guide).
- The feature tour starts automatically the first time you open a case on a computer or tablet. You can replay it from **Help ▾**.
- On the library page, **How to open a case?** walks you through opening a case.
- Hover over any button to see what it does. On touch devices, long-press the button.

## The library page

The library page lists everything in the DICOM library as a tree and lets you choose what to open together.

![The library page: a patient expanded to its study and series, the CT ticked together with its structure set and dose, and the This load panel](assets/screenshots/library-page.jpg)

The header shows the number of patients, series and files, **Import…**, **More** (**Rescan**, **Compress downloads** and the library directory), **How to open a case?** and your user name.

### Searching and filtering

| Control | What it does |
|---|---|
| **Search** | Matches PatientID, study and series descriptions, structure set labels, plan labels and ROI names (for example `Parotid`). |
| **PatientID**, **Date from** … **to** | Narrow by patient and study date. |
| **CT**, **MR**, **PT**, **RTSTRUCT**, **RTDOSE**, **RTPLAN**, **REG** | Only list these modalities. |
| **Has structure set**, **Has dose**, **Has registration**, **Has plan** | Only list images that have this kind of RT object attached. |
| **Clear filters** | Reset all search text, filters and dates. |

Matching paths are expanded automatically. The list shows 50 patients per page. Patient names are hidden unless the server is configured to show them.

### The patient tree

The tree has four levels: Patient › Study › image series › RT objects. RT objects are listed under the image they belong to: structure sets, plans (with their doses underneath), doses without a plan, and registrations. RT objects whose referenced images are not in the library are grouped under **Unlinked RT objects**.

Each row shows the description, date, a summary (for example matrix size and slice thickness, ROI count, dose units, plan label and prescription), the number of files, badges and actions.

| Badge | Meaning |
|---|---|
| **RS** n, **PLAN** n, **DOSE** n, **REG** n | RT objects attached to this image. |
| **←n REG** | n registrations use this image as their fixed (target) image. |
| **FoR …** | The last characters of the Frame of Reference UID. Images with the same FoR share coordinates. |
| **Cannot decode** | The series uses a compression format that cannot be decoded. It cannot be opened, but it can still be downloaded or sent. |
| **Referenced by n plans** | The structure set is used by plans in the library. |
| **Plan not imported** | The dose refers to a plan that is not in the library. |
| **Derived dose** | The dose was created by RT-Gaia dose operations, not by a treatment planning system. |
| **rigid**, **deformable** | Registration type. Only rigid registrations can be applied. |
| **Dynamic ×N**, **Multi-echo ×N**, **b-values ×N**, **Multi-frame N** | Several images at the same position. They are split into time points or a parameter axis when the case opens. |
| **In progress**, **Under review**, **Approved**, **Exported** | Status of the case for this study (see [Worklist](#worklist)). |

Click a series description to open its details: dates, study, summary, file count, compression, scanner model, Series UID and FoR UID (each with **Copy**), the objects attached to it, **⤓ Download this series (zip)** and **⇪ Send to node (C-STORE)**.

### Selecting what to open

1. Expand a patient and a study.
2. Tick an image series (CT, CBCT, MR or PET). The structure sets, doses, registrations and plans that reference it are ticked automatically; a message tells you what was added.
3. Tick more images if you want them in the same case (for example the daily CBCTs). Ticking an RT object on its own adds only that object; unticking an image does not untick its RT objects.
4. Check the **This load** panel on the right, then click **Open**.

The first image you tick becomes the **primary image** (★ in **This load**). The primary image is the registration reference: other images are placed into its coordinates through the selected REG objects. Choose another ★ to change it. **This load** also shows a one-line summary, an estimate of the memory needed (**Estimated voxels ≈**) and any problem that prevents opening. **Clear** empties the selection.

When the case opens:

- Images in another Frame of Reference are placed with the selected REG. If no usable registration connects them to the primary image, they are placed without registration and a warning is shown.
- Structure sets and doses are loaded only when an image in their Frame of Reference is part of the selection; otherwise they are skipped with a warning.
- Deformable registrations are skipped; only rigid registrations are applied.
- A dose whose DoseUnits is not Gy is shown as relative values, without Gy statistics or DVH.
- PET is shown in SUV (body weight) when the DICOM header contains the required information (units, decay correction, patient weight, injected dose, half-life and injection time); otherwise in Bq/ml.

Warnings appear at the top of the viewer after opening. Opening the same selection again returns to the same case, with your structures and measurements. Your structure sets belong to the image they were drawn on, so they are also there when you open that image with a different selection.

### 4D groups and dynamic series

- A 4DCT exported as one series per phase appears as one row, for example "4D · 10 phases (0%…90%) + AVG, MIP". Expand it to see the phases. Ticking the row selects the whole group, including AVG and MIP; the case opens with one time axis and the 4D group as the primary image.
- **Merge into a time axis** controls whether the group opens as a time axis. Groups without phase labels are marked **Needs confirmation** and open as separate images unless you tick it. You can also untick it for a confident group.
- Phases with a missing slice or a different grid are excluded; the reason is shown on the row.
- MR dynamic series, multi-echo and diffusion series, and Enhanced multi-frame images are split into time points or parameter values automatically when the case opens.

### Worklist

**Worklist (n)** above the tree lists every case with its status. Filter by status, tick **Only mine** to show cases related to you, and click **Open** to reopen a case with its saved selection. The same status appears as a badge on the study row.

| Status | Rule |
|---|---|
| **None** | No structures in anyone's work set yet. |
| **In progress** | Work-set structures exist and the other rules do not apply. |
| **Under review** | At least one work-set structure is under review. |
| **Approved** | All work-set structures are approved. |
| **Exported** | The last successful export is newer than the last change. Editing afterwards returns the case to an earlier status. |

### Importing DICOM

Importing requires the Contourer role and is not available on phones.

1. Click **Import…**.
2. Drag folders, DICOM files or zip archives onto the panel, or use **Choose folder…** or **Choose files / zip…**.
3. RT-Gaia checks only the DICM preamble of each file in the browser; non-DICOM files are skipped and listed. Click **Start upload**.
4. The server validates and de-duplicates the files, stores them and updates the library. Progress is shown, and the result appears under **Recent batches**.

Rules:

- A file with the same SOP Instance UID as an existing file but different content is rejected; existing data is never overwritten. Identical copies are recognized as duplicates. Rejected files are listed under **n need attention**.
- Series in a compression format that cannot be decoded are stored and marked **Cannot decode**.
- **Directory on the server** imports a directory that already exists on the server. The files are copied; the source directory is not changed.
- **Rescan** (under **More**) re-indexes the library directory, for example after files were added on the server.

### Pulling from a DICOM node

The import panel also contains **Pull from a node (C-FIND → C-MOVE / C-GET)**:

1. Choose a **node** and enter search conditions (**PatientID**, **Name**, **Date from** … **to**, **Modality**), then click **Query**. Without conditions the node returns all its studies, which may be many; very large results are cut off with a message.
2. Tick whole studies, or expand a study and tick series.
3. Click **Pull**. RT-Gaia uses C-GET when the node supports it, otherwise C-MOVE (the node must know RT-Gaia's AE title). Retrieved objects are imported like uploads.

Nodes are configured by an administrator. If none is configured, the panel says so.

### Downloading and sending

- **⤓** on a patient, study or series row downloads the original DICOM files as a zip; files are named by UID. Tick **Compress downloads** under **More** for smaller (but slower) DEFLATE-compressed zips.
- **⇪** sends a patient, study or series to a configured PACS or TPS with DICOM C-STORE. Files are sent unchanged, one by one. The dialog shows progress and failed files, and warns when the last connection test (C-ECHO) to the node failed.

### Removing data from the library

Administrators see a trash-can button on each row (**Remove from library**). The files are not deleted immediately: they move to the library's trash folder and are listed under **Trash** (administrators only) until they are purged. If saved cases use the data, RT-Gaia lists how many and asks you to confirm with **Remove anyway**; those cases can then no longer be opened, although their edits and approval records stay in the database.

## The viewer

![The viewer in the 2×2 layout: linked axial, coronal and sagittal views with structures, a 3D cell, the Data panel on the left and the Position readout at the bottom](assets/screenshots/viewer-overview.jpg)

### Screen layout

| Area | Contents |
|---|---|
| Header | Brand menu; case summary (PatientID, study date, primary image, number of other image sets, **● n online**); edit target (**Editing: …**, **Read-only: …** or **No structure selected**); save status; your name with **Change password** and **Sign out**. |
| Task bar | Case controls, tasks, tools, view modes, layout and panel controls, **Diagnostics ▾**, **Help ▾** (see below). |
| Left sidebar | The **Data** panel (images and structures, grouped by image) and the **Dose** panel (when the case has dose). |
| Image cells | Axial, coronal, sagittal or 3D views, or panels such as the DVH chart. |
| Right sidebar | Settings panels for the open task and view modes. |
| Bottom bar | **Position** readout, the 4D time bar and notices. |

The task bar is organized in groups:

| Group | Controls |
|---|---|
| Case | The case name, **Library…**, **Close case** (or **Reload** after closing). |
| Tasks | **ROI editing**, **Registration** (only when the case has a secondary image set), **Measure**, **Review**, **Export**, **Plugins**. Only one task is open at a time; opening one closes the other. |
| Tools | **Crosshair**, plus the tools of the open task; **Undo**, **Redo** and the number of undo steps. |
| View | **Reference lines**, **MPR**, **DVH** and **Dose operations** (when the case has dose), **Plans** (when it has a plan), **3D**. View modes can be combined with any task. |
| Right side | **Layout**, **◂ Left**, **Right ▸**, **Focus images**, **Compact** / **Comfortable**, **Diagnostics ▾**, **Help ▾**. |

### Moving through images

| Action | Mouse or keyboard |
|---|---|
| Change slice | Mouse wheel (one notch = one slice), the slice bar on the right edge of each cell (drag or click), `↑` / `↓`, `PageUp` / `PageDown` (10 slices), `Home` / `End`. Keys act on the cell you clicked last. |
| Zoom | `Ctrl` + wheel (zooms around the pointer), or the −, +, **Fit** and **1:1** buttons in the cell corner. **Fit** shows the whole image; **1:1** shows one screen pixel per voxel. |
| Pan | Middle-drag, or `Ctrl` + left-drag. |
| Window / level | Right-drag on the image (left–right changes the width, up–down the level). |
| Move the crosshair | With the **Crosshair** tool (`C`), `Shift` + click or `Shift` + drag. |
| Use the active tool | Left-drag (brush, measurement, …). |

On macOS, `Cmd` works like `Ctrl`. The top-right corner of each cell shows the slice number (for example "45 / 120"), or "Oblique" for an oblique plane, plus the slab thickness when a slab is set. When the layout has more than one cell, the cell you used last is highlighted.

With the **Crosshair** tool, a plain left-drag moves handles: measurement vertices, the 3D crop box and the oblique rotation handles. These handles are not available while a drawing or measurement tool is active.

### Window and level

Right-drag changes the window of the image marked **Active** in the **Data** panel (by default the bottom-most visible image). For exact values, open the image row's **Settings ▸**:

- **W/L** presets: **Soft tissue** (40 / 400), **Lung** (−600 / 1500), **Bone** (400 / 1800), **Brain** (40 / 80), **Mediastinum** (50 / 350), or type the center and width.
- **+** saves the current window as your own preset (marked ★); **×** deletes a preset of your own.

PET images converted to SUV are windowed in SUV units.

### Crosshair, reference lines and readout

The crosshair is one point in the shared space: placing it in one cell moves the other cells to planes through that point. Besides `Shift` + click, you can move it by long-pressing on a touch screen, double-clicking in the 3D view, and with buttons such as **Go to Dmax**, **Go to ISO** and **Go to region**.

**Reference lines** draws, in each cell, where the other planes cut it (red = axial, green = coronal, yellow = sagittal); the lines cross at the crosshair. In side-by-side layouts a cyan cursor shows where the pointer is in the other cell.

The **Position** readout at the bottom left follows the pointer:

- LPS world coordinates in mm;
- the value of each visible image (HU, SUV, Bq/ml or arbitrary units) with its acquisition grid index (i, j, k), and the dose in Gy;
- **ROI**: the visible structures that contain the point, smallest first, up to five (**+n** for more; **n not loaded** for structures whose data is not loaded yet).

**N/A** means the pointer is outside the image cells or outside the volume. A value prefixed with ≈ was read from a reduced-resolution copy of the image, not from the acquired grid.

### Layouts and cell contents

The **Layout** menu offers **2×2** (axial, coronal, sagittal, 3D), **1×1 axial**, **1+3**, **Side-by-side axial**, **Side-by-side coronal**, **Side-by-side sagittal** and **Dose review (axial + coronal + DVH)**.

Each cell has a menu in its top-right corner:

- **Axial**, **Coronal**, **Sagittal** or **3D**;
- a panel: **DVH chart**, **Measurement table**, **ROI list** or **BEV / MLC**;
- **Split left / right**, **Split top / bottom** or **Close this cell**.

Drag the divider between cells to resize them; double-click it to make the cells equal. Layout choices are saved with your account; **Reset layout** (next to the **Layout** menu) clears the splits, sizes and cell contents of the current layout.

### Oblique MPR and slabs

Click **MPR** to show rotation handles on the crosshair in each 2D cell and the **Oblique MPR** panel on the right.

- Drag a handle like a dial: the left and right handles sweep the plane horizontally, the top and bottom handles tilt it. The pivot is the crosshair point.
- The panel shows the sweep and tilt angles of each cell and has buttons for exact steps (±1°, ±5°).
- **slab**: 0, 3, 5 or 10 mm, or type a thickness up to 20 mm. Images are averaged across the slab; dose shows the maximum within the slab.
- **Orthogonal** returns a cell to its original orientation without moving the crosshair point.
- **Outlines within the slab**: **A center plane** (default; one outline, as in the RTSTRUCT), **B union outline** (outer outline of the union of all planes in the slab) or **C stacked planes** (one faint line per sampled plane). B and C fall back to A while you interact and for slabs thicker than 10 mm.

The handles are shown only while the **Crosshair** tool is active. Turning **MPR** off hides the handles and panel; the slab settings are kept.

### Several image sets in one space

The **Data** panel has one section per image group (one Frame of Reference), the primary group first. A section header shows:

- the modality, date and description;
- **Solo**: show only this group's images and dose;
- **Compose 4D** (when the group has two or more images; see [4D](#composing-expanding-and-splitting));
- a registration badge, and for secondary groups the **Apply registration** checkbox. Untick it to place the whole group (images, dose and structures) without registration and compare before and after.

| Registration badge | Meaning |
|---|---|
| **primary** | The reference frame. |
| **Same FoR** | Shares the primary Frame of Reference; no registration needed. |
| matrix type and Δ shift (for example "RIGID · Δ(1.2, −0.4, 3.0) mm") | Placed with an imported REG. **manual ·** in front means a committed manual adjustment. |
| **Adjustment not submitted** | The registration panel has uncommitted changes. |
| **No registration** | No REG was found; placed without registration. |
| **Registration off** | You unticked **Apply registration**. |

Each image row has a visibility checkbox, **Active** (the target of right-drag window/level and of the threshold brush), an opacity slider and **Settings ▸**.

### Fusion

In an image row's **Settings ▸**:

- **Opacity**: slider or a value in %.
- **Colormap**: **Grayscale**, **Green**, **Magenta**, **Cyan**, **Warm** or **Cool**.
- **Blend**: **Overlay**, **Checkerboard** (with the tile size in pixels; reveals the image below) or **Difference** (misregistration lights up at edges).

### Adjusting a registration

The **Registration** task appears when the case has a secondary image set. Its **Registration adjustment** panel lets you correct a rigid registration:

1. Choose the **Series to move**.
2. Shift it with **Translation (primary mm)** (±1 and ±0.1 mm per axis) and **Rotation (about the volume center, degrees)** (±1° and ±0.1°), or click **Drag to translate** and left-drag in any 2D cell to move the series within that plane. Middle-drag panning and right-drag window/level keep working.
3. **vs REG** shows the difference from the current registration.
4. Click **Commit** to store the result as a manual registration for this case, or **Reset to REG** to discard it. Uncommitted adjustments are lost when you reload or close the case.

**Landmark pairs (TG-132 TRE)** in the same panel record target registration error for QA: put the crosshair on an anatomical feature in the primary image and click **Record fixed point**; show the secondary image (with **Solo**, checkerboard or side-by-side), put the crosshair on the same feature and click **Record moving point**. The table lists each pair's TRE, recomputed with the current registration, plus mean, RMS and maximum. Set the **Threshold** for your QA procedure (default 2 mm); pairs above it are highlighted. Click a row to move the crosshair to its fixed point; **Copy CSV** copies the pairs for your records.

### Image registration

The **Image registration** block of the registration panel computes registrations on the server:

1. Choose **fixed (reference)** and **moving (to be aligned)**, the **Type** (**Rigid (6 degrees of freedom)** or
   **Deformable (rigid first)**), the **Region** where the images are compared (the body, the whole image or a
   structure) and the **Start** (the current alignment, or the centres of mass when the images are far apart). A
   deformable registration also takes a **Method**, a working **Grid** (1.5–4 mm; finer is slower) and whether the
   rigid step is computed first or the current alignment is used:
   - **demons**: the same modality (CT to CT; CBCT after HU matching).
   - **B-spline**: a smooth control-point grid.
   - **MIND (different modalities)**: MR to CT and other pairs of modalities. It compares where edges are, not
     intensities. It is chosen for you when the two images are different modalities, and it sets the grid to
     1.5 mm (coarser grids only see coarse edges). Demons and B-spline move anatomy where nothing moved on such
     pairs (7–19 mm in the brain on public MR/CT data), and the form warns when you choose them.
2. Click **Register**. The job runs in the background with its progress; **Cancel** stops it. The badge shows whether
   the server computes on the GPU or the CPU.
3. Check the result: rigid translation and rotation, mutual information, and for a deformable registration the HU
   RMS difference before and after (images of the same modality only), the maximum displacement, the minimum Jacobian and the fraction of folded voxels
   (Jacobian ≤ 0, highlighted). With landmark pairs on the two images the table lists their TRE with the current
   alignment, the rigid part and the deformable registration.
4. A rigid result can be **Preview**ed as an uncommitted alignment and **Accept**ed, which replaces the case
   alignment (shown as *auto*). A deformable result is **Saved to the case**; **Save and apply the rigid part** also
   uses its rigid part as the alignment. **Dismiss** leaves everything unchanged.

Saved registrations, and Deformable Spatial Registration objects imported with the case, are listed below. Click one
for its tools:

- **|u|** and **Jacobian** add the displacement magnitude (mm) and the Jacobian determinant (< 1 contraction,
  > 1 expansion, ≤ 0 folding) to the **Dose** panel as colour washes (temporary, only you see them).
- **Grid lines** draws the deformed grid on the 2D views: every grid point is drawn where it lands in the moving
  image (after the rigid part).
- **Deformed image** adds the moving image deformed onto the fixed anatomy to the **Data** panel; set its blend to
  checkerboard or difference to judge the registration.
- **Propagate structures** maps the visible structures of either image to the other (new structures named
  "(DIR)", pending review).
- **Landmark TRE**, **Use as alignment** (the rigid part becomes the case alignment), **Save as DICOM** (Spatial
  Registration or Deformable Spatial Registration; listed in the export log) and **Delete**.

A saved deformable registration also appears in the Dose panel's **Apply REG** list, to move a dose onto the other
anatomy (for example to add a daily dose to the planned one), and in **Recalculating the dose** on a daily image,
where it replaces the built-in demons step. Registration errors go straight into anything mapped with it; check the
Jacobian and the landmarks before using it.

#### Image registration engine

The registrations are computed by RT-Gaia's own engine. It runs on an NVIDIA GPU when the server has one, and
otherwise runs the same algorithms on the CPU, more slowly. If the GPU runs out of memory, the job switches to the CPU
by itself. The badge in the registration block shows which one is used. The same input always gives the same result.

- **Rigid** registration:
  - Starts from the current alignment or from the centres of mass. From the current alignment it also tries the
    centres of mass and keeps whichever matches better, so a secondary image that was never aligned (placed as
    imported, which can be tens of centimetres away when the scanners differ) is still found; an alignment you set
    by hand is kept when it is about right.
  - Searches translations on a coarse grid (±48 mm in 8 mm steps), then refines over three resolution levels with
    Mattes mutual information.
  - Is restricted to the body of each image and to the part that both images cover: an MR of only the top of the
    head registers to a CT of the whole head. The region outside a CBCT's field of view is left out.
  - There is no coarse search over rotations. On public brain MR/CT it recovers rotations up to 60° when both
    images cover the head, but only about 20° when the MR covers half of it or less. For larger rotations (for
    example a wrong patient position in the header), rotate the image roughly by hand first and start from the
    current alignment.
- **Demons** (diffeomorphic, symmetric forces) is meant for images of the same modality, such as two CTs or a
  histogram-matched CBCT. It is the fastest method. It is weak on large motion: on the POPI case with 14 mm mean
  motion, 2.7 mm error remains after demons and 1.2 mm after B-spline.
- **B-spline** (cubic free-form deformation with a bending-energy penalty) has three similarity measures:
  - mutual information (the default);
  - local correlation (`lncc`; robust to CBCT shading and HU offsets);
  - mean squared difference.

  Each step is bounded so that the transformation cannot fold.
- Other displacement-field tools: inverting a deformable registration (fixed → moving → fixed returns to within a
  few hundredths of a millimetre on smooth fields) and the Jacobian.

Accuracy on the public POPI lung 4DCT benchmark: six patients plus the POPI model, 40–113 expert landmarks each,
inhale to exhale, 2 mm grid, lung region. The mean landmark error is 5.9–14.0 mm before registration and, after it:

| Method | Mean error (all cases) | Range per case |
| --- | --- | --- |
| B-spline, local correlation | 0.97 mm | 0.82–1.16 mm |
| B-spline, mutual information | 1.12 mm | 0.85–1.49 mm |
| B-spline, mean squared difference | 1.23 mm | 0.97–1.74 mm |
| Demons | 1.38 mm | 0.91–2.73 mm |

`scripts/validate-registration.py` reproduces these numbers; the data has to be downloaded separately.

Timing for a full-size lung CT pair (512 × 512 × 150 slices; 2 mm working grid, 8.6 million voxels):

| Step | GPU (high-end) | CPU (multi-core) |
| --- | --- | --- |
| Rigid | about 1 s | about 15 s |
| Demons | about 0.5 s | about 1 min |
| B-spline | about 8 s | 1–2 min |
| Inverse | 0.2 s | about 30 s |

`scripts/bench-registration.py` measures this on your own server. Timings vary with other GPU work running on the
same card.

Limits:

- Organs that slide along each other (lung against the chest wall) are not modelled. Restrict the region to the
  lungs, or accept errors near the pleura.
- There is no inverse-consistent (symmetric) option.
- The GPU and CPU results agree to within a few tenths of a millimetre, not bit for bit.
- The B-spline and demons parameters can be set per job. The defaults were tuned on lung CT.

### Side-by-side comparison

The side-by-side layouts show two linked cells: scrolling, panning, zooming and rotating in one cell moves the other. The **Side-by-side** panel chooses which image group each cell shows (**Left cell**, **Right cell**), the **Orientation**, and **⇄ Swap**. Each cell shows only the images, dose and structures of its group.

### Arranging the workspace

- **◂ Left** and **Right ▸** collapse the sidebars; **Focus images** collapses both, and **Working layout** restores them.
- Drag a sidebar's inner edge to resize it, or focus it and use `←` / `→` (`Shift` for bigger steps); double-click or `Enter` resets the width.
- Panels can be folded (▾), dragged by their header to the other sidebar or to another position, or moved with the **⋯** menu (**Move to right sidebar**, **Move up**, **Reset all panels to default positions**, …).
- **Compact** / **Comfortable** switches the interface density (13 or 14 px text).

### Closing and reloading a case

**Close case** releases the memory used by images, dose and structures in your browser and on the server. Your structure sets, approvals and measurements stay in the database; **Reload** rebuilds the case.

To free memory without closing the case, click **Unload hidden (n)** at the top of the **Data** panel: data of hidden images, doses and structures is released and fetched again when you show them.

If edits are still being sent, or you have unsaved plugin results, RT-Gaia asks for confirmation before you close the page, switch case or sign out.

## Structures and contouring

### Structure sets

Structures are grouped into structure sets in the **Data** panel, under the image they belong to.

| Set | Shown as | Who can edit |
|---|---|---|
| Imported RTSTRUCT | badge **Import** | Nobody (read-only). |
| Your work set | badge **Mine** | You. |
| Another user's work set | the owner's name | Only the owner (and administrators). Others can view it and merge from it. |
| Plugin results | **Plugin results (unsaved)** | You; visible only to you until you save it. |

New structures you create, copy or merge always go into your own work set for that image group; RT-Gaia creates the work set when needed. You can have more than one set per image group (see [Managing structure sets](#managing-structure-sets)).

### Showing structures

- **▾ Structures (n, k shown)** in each image group opens the list. **Show all** loads and shows every structure of the group (progress is shown); **Hide all** hides them.
- Each set header shows how many structures are visible and has an eye button for the whole set.
- The checkbox on a row shows or hides that structure without changing the editing target.
- With more than eight structures, a search box and the filters **All**, **Editable**, **Under review** and **Visible** appear.
- When a case opens, structures of the primary image are shown, except that sets with more than 24 structures show only their first 8. Structures of secondary images start hidden.

A row shows the color, name, status, volume in cc (or the number of phases for 4D structures), **✎ name** when another user is editing that structure in their own set, **Only in …** for structures that exist on some 4D frames only, and **Alternative representation (read-only)** when the structure cannot be shown in its original form.

The selected row also shows an opacity slider, the display style (**Outline**, **Fill** or **Fill + outline**) and **Delete**. Outline is the default. At most four structures can be filled at the same time, and body-type (EXTERNAL) structures are outline only. A warning suggests the 3D view when more than 50 outlined structures are visible.

### Choosing the structure to edit

Click a structure name to make it the editing target. The name is highlighted and the header shows **Editing: My structure set / name**. If the structure has not been loaded yet, show it first.

If the structure is read-only, the header shows **Read-only: …** with the reason:

- imported structure sets and other users' sets are read-only: click **Merge into mine** (header) or **Merge into my structure set** (ROI editing panel) to copy the structure into your work set and switch to the copy;
- approved structures are read-only for everyone until an approver reopens them: their mask, name and color cannot be changed. They can still be deleted (see below).

### Creating and changing structures

Open **ROI editing** in the task bar. The **ROI editing** panel on the right contains:

- **New**: enter a name (for example `PTV_7000`), pick a color and, if the case has several image groups, the image the structure belongs to; click **Create**. For a few common names (for example names containing `cord`, `body`, `gtv`, `ptv` or `lung`) RT-Gaia shows the TG-263 standard name (**TG-263 suggests: …**); when the suggestion is a single name, such as `SpinalCord`, click **Use** to rename.
- The editing target: color picker (recolor), name field (rename with `Enter`), volume and status, **Copy** (duplicate into your work set) and **Delete**.

Deleting a structure cannot be undone with `Ctrl+Z`. In installations with a database it goes to the **Trash** for 14 days by default; deleted approved structures go to the **Archive**, which only administrators can access.

### Drawing tools

![ROI editing: the threshold brush with its radius and HU range, painting the spinal canal on a zoomed axial image](assets/screenshots/contouring-tools.jpg)

Pick a tool in the **Freehand** row of the panel or in the task bar. The tools need an editable target structure.

| Tool | Key | How to use |
|---|---|---|
| **Brush** | `B` | Drag to paint. One drag is one undo step. |
| **Eraser** | `E` | Drag to erase. |
| **Threshold brush** | `T` | Paints only voxels whose value in the **Active** image is inside the range (default −200 to 300 HU). |
| **Lasso** | `S` | Click point by point to draw a polygon; close it by clicking the first point or pressing `Enter`; `Esc` cancels. **Add** fills the polygon, **Remove** clears it. |

For the brush tools, set the **Radius** (0.5–30 mm, default 3 mm) and the shape: **Circle (single plane)** (default) or **Sphere (across slices)**. A preview circle follows the pointer. The tools also work on oblique planes.

### Region growing and threshold segmentation

- **Region growing** grows the target structure from a seed over connected voxels within a value range. Click **Seed at crosshair** to use the voxel under the crosshair, choose a range (presets **Soft tissue**, **Bone**, **Lung / air**, **Fat**, **Body (non-air)** or your own values), set the connectivity and, optionally, **Only the seed's slice (2D)**. Click **Run**.
- **Threshold segmentation** puts all voxels within a value range into the structure, applied as `replace`, `union`, `subtract` or `intersect`. Click **Run**.

Both use the image of the structure's own image group.

### Post-processing

Choose an operation under **Post-processing** and click **Run**:

| Operation | What it does |
|---|---|
| **Fill holes** | Fills enclosed holes, in 3D or **Per slice (2D)**. |
| **Remove islands** | Keeps the N largest connected parts, or removes parts below a minimum volume (cc). |
| **Smooth** | Gaussian smoothing with σ in mm. |
| **Boolean** | Union, intersection or subtraction with other structures; tick one or more. Union and intersection take all of them; subtraction removes their union (Body − Lung_L − Lung_R in one step). |
| **Expand / shrink** | Grows or shrinks the structure by a margin in mm, for example CTV → PTV or a PRV. **All directions** sets the margin; **Right**, **Left**, **Anterior**, **Posterior**, **Superior** and **Inferior** (the patient's directions) override it where they are filled in, and 0 leaves that side alone. Computed by FFT convolution, so a 4 cm margin on a whole body takes a few seconds. |
| **Opening** | Shrinks, then expands by the same ball: removes spurs, thin links and pieces narrower than it. The ball's six directions can be set like the margins (0 = not in that direction, for example only in the axial plane). |
| **Closing** | Expands, then shrinks by the same ball: closes gaps, notches and small holes narrower than it. Directions as for opening. |
| **Body outline** | Computes the patient's outline from the image: above an HU threshold, without the couch, lungs filled. Replaces the contour. |
| **Interpolate slices** | Fills the slices between contoured slices along an axis; **Start = current** and **End = current** set the range from the slice you are on. |

The panel shows the last operation. Results can be undone like strokes.

### Undo and redo

`Ctrl+Z` undoes and `Ctrl+Y` or `Ctrl+Shift+Z` redoes; **Undo** and **Redo** are also in the task bar and the panel. One drag is one step; up to 50 steps are kept. Strokes, post-processing results and measurements share the same undo history.

### How edits are saved

Every stroke is sent to the server immediately; you never need to save. The save status in the header shows:

| Status | Meaning |
|---|---|
| **Sending…** | Edits are still on their way to the server. Wait before leaving. |
| **Saved 14:02** | The server has written your edits to the database. |
| **Synced** | No edits yet; what you see matches the server. |
| **n not saved** | Sending failed after retries. |

When an edit cannot be saved, a notice at the bottom names the structure and offers **Send again**, **Go to region** (moves the crosshair to the unsaved area) and **Discard, use server version** (confirm with **Discard**). If the same structure is changed elsewhere (for example in another browser tab), RT-Gaia reloads it and clears its undo history.

### Managing structure sets

- **+ New structure set** creates another set of your own for this image group (name and optional description).
- **Edit ▾** on a set of your own offers **Rename / describe…**, **Move "name" here** (moves the editing target into this set) and **Delete structure set…**. Deleted structures go to the **Trash**. A set that contains approved structures cannot be deleted until the approvals are withdrawn (or an administrator forces the deletion).
- **Merge into mine…** on an imported set or another user's set copies structures into your work set. Tick the structures; for names that already exist in your set, choose **Overwrite as a new version** (default), **Rename to name_2** or **Skip**. An approved structure in your set cannot be overwritten; the default for it is **Rename**. The source set is not changed, and each copy records which version it came from.

### Working with other people

Several people can work on the same case at the same time. Each person edits their own work set; changes made by others appear live. The header shows **● n online** (hover to see who is viewing or editing what), and the **Data** panel lists who is online. Combine the results with **Merge into mine…** or approve them in the review step.

## Dose

### Displaying dose

Doses are listed in the **Dose** panel in the left sidebar, grouped by the image space they belong to. Each dose row has a visibility checkbox, the maximum dose and plan name, **Go to Dmax** (moves the crosshair to the maximum dose point), an opacity slider and **Settings ▸**:

| Setting | Description |
|---|---|
| **colorwash** | Color overlay (on by default). |
| **Isodose lines** | Lines at the levels below (on by default). |
| **Units** | **Gy** or **% of reference**. |
| **Reference** | 100 % in percent mode; defaults to the prescription, or the maximum dose without one. |
| **Threshold** | Doses below it are not colored (default 10 % of the reference). |
| **Color range** | Lower and upper bounds of the colorwash; **Auto** restores the automatic range. |
| **level** | Isodose levels, comma-separated (Gy or %, depending on **Units**). |
| **Colormap** | **jet** (default), **hot**, **viridis** or **Diverging (difference)**. |

![Dose shown as colorwash and isodose lines with a legend in every view, and the dose settings in the Dose panel](assets/screenshots/dose-isodose.jpg)

### Isodose levels and legend

- With a prescription, the default lines are 110, 105, 100, 95, 90, 80, 70, 50 and 30 % of the prescription.
- Without one, lines are evenly spaced (steps of 1, 2 or 5 × a power of ten), at most 12 lines.
- Editing **level** applies to that dose only. **Save as default** stores the lines (as % of the reference) as your default for doses you open later; it follows your account. **Use default** returns a dose to the default lines; **Clear my default** returns to the built-in rule.

The legend at the bottom right of each 2D cell lists every line with its color and value. Click a swatch to change that line's color; **Reset colors** restores the colormap. The legend can be collapsed (it starts collapsed on phones and tablets).

### Dose-volume histograms

![The Dose review layout: axial and coronal views with dose, and the DVH chart with its metrics table](assets/screenshots/dose-review.jpg)

Click **DVH** in the task bar to open the **DVH** panel:

1. Tick one or more doses. Each dose gets its own line style (solid, dashed, dotted).
2. Tick structures. They are grouped by image, and any structure can be combined with any dose, also across image groups (for example planning-CT structures with a CBCT dose).
3. Optionally enter a **Reference** dose in Gy: the table then gets a V(ref) column (percent of volume receiving at least that dose) and the chart an orange dashed line.

Click a curve or a table row to highlight that structure (click again to restore); hover over a curve to read values. The table lists volume (cc), Dmin, Dmean, Dmax, D98, D95, D50 and D2.

A structure that lies partly outside the dose grid is marked **outside**: the dose there is unknown, so the curve is a lower bound and the whole-structure statistics show "–" (Dmax uses only the voxels inside the grid).

Export from the buttons above the chart: **CSV (full)** (metrics table and curves, with export time and reference dose), **CSV (curves)** (four columns: structure, dose, Gy, % volume) or **PNG** (chart and legend). **Anonymize** is ticked by default and leaves out the patient ID and plan name. Each export is recorded in the audit log.

The chart is shown inside the panel; **Put in cell** moves it into a layout cell and **Take back** returns it. The **Dose review** layout shows it next to axial and coronal views. Doses that are not in Gy and dose differences have no DVH.

### Working with doses: apply REG and dose operations

A dose belongs to the space (Frame of Reference) it was calculated in. In the **Dose** panel, click a dose name to select it; its actions appear below:

- **Apply REG**: choose one of the case's REG objects, or the current registration (including manual adjustments), and click **Apply → new dose**. The dose is resampled into the target space as a new dose; the original stays unchanged.
- **Operation**: **+** or **−** with another dose in the same space, or **×** or **÷** by a positive number k (up to 1000). Buttons next to k fill in the plan's number of fractions. The expression is previewed; click **Compute**.
- **Show in DVH** adds the dose to the DVH.
- For results: **Difference statistics**, **Save…** and **Discard**.

Results can be used in further operations, so you can chain steps. For example, apply the REG of fraction 1 and fraction 2 to the planning CT, add them, and subtract the plan dose × delivered fractions ÷ planned fractions to see the difference between delivered and planned dose.

When the case contains beam doses that together form all beams of a plan, **Beam doses → plan dose** offers **Combine into plan dose**.

Results are temporary: only you can see them, and they disappear when the case is closed.

### Dose differences

A result with negative values (a difference) is shown with a diverging colormap: blue is negative, red is positive and 0 is white. In its settings, **|Difference| threshold** hides small differences and a **±** slider narrows the **Color range** so that small differences become visible; **Auto** restores the range. **Difference statistics** lists the maximum positive difference, maximum negative difference and mean difference for the whole grid and for each visible structure (**Partial** when part of the structure has no data). Differences have no DVH curve.

### Gamma comparison

A 3D gamma comparison checks one dose against another in the same space. Select the **reference** dose in the **Dose** panel; under **Gamma comparison**, choose the **Evaluated** dose (doses in other spaces must be moved with **Apply REG** first; differences and gamma maps cannot be compared) and set the criteria: dose difference (%), distance to agreement (mm), **Global** or **Local** normalization and the low-dose threshold (%). The default is 3% / 2 mm, global, 10%. **Advanced** sets the **Search step** (DTA ÷ 3, ÷ 5 or ÷ 10; finer is more accurate and slower) and the **γ cap** (2 or 3). Click **Compute γ**.

- **Global** relates the dose difference to the reference maximum; **Local** relates it to each point's own dose. Reference points below the threshold are not evaluated, and neither are points where the evaluated dose has no data (they are counted separately, not as failures).
- The result is a **gamma map** listed under the same space. It is not a dose: it cannot be used in dose operations, has no DVH and cannot be saved as RTDOSE.
- The colormap splits at γ = 1: passing points run from blue to light green, failing points from yellow to red. **γ = 1 line** draws the boundary; **Failures only** colors only γ > 1.
- The pass-rate badge is green at ≥ 95%, yellow from 90% to 95% and red below 90% (the TG-218 tolerance and action limits); this judgment is shown only for 3% / 2 mm, global, 10%.
- Select the gamma map to see the explanation: how many points were evaluated, how many failed, and whether failures lie in **high-gradient regions** (moving by the DTA changes the dose by more than the dose criterion, so a failure there mostly means a position mismatch: field edges, MLC, registration) or in **flat regions** (a different dose value, split into evaluated-high and evaluated-low; a large same-direction deviation is usually systematic, such as output, MU or density conversion). A histogram, the mean and 95th-percentile γ, and **Pass rate per structure** for the visible structures follow. **Discard** removes the map.

### Saving a dose as RTDOSE

Click **Dose operations** in the task bar to open the **Dose operations** panel, which lists the **Temporary results**. Click **Save as RTDOSE…** (or **Save…** in the **Dose** panel):

- DoseType is set by the operation. A difference is saved as **ERROR (difference, default)**; if all its values are ≥ 0 (for example remaining dose = plan − delivered) you may choose **PHYSICAL (treat as an ordinary dose)** after confirming **I understand the TPS will treat it as an ordinary physical dose**.
- **Purpose**: **Download file** (with the **Anonymize (replace patient identity with a pseudonym)** option) or **Save to library** (always with the patient identity, so the file attaches to the right patient).
- **DICOM tags (optional; empty uses the default)** lets you set descriptive tags such as the series description.
- Click **Generate and download** or **Save to library**, then **⤓ Download** or **Send to node**. Sending a derived dose requires ticking **I understand this is a derived dose computed by RT-Gaia, not a TPS calculation**.

Saved doses appear in the library as **Derived dose**; their details list the operations that produced them. To use one in a case, select it in the library again.

A dose that was moved into another space records the registration it used, so that a TPS can find it. The form shows **SpatialTransformOfDose** (`RIGID` or `NON_RIGID`) and how many registrations are referenced. Imported registrations are referenced as they are. A deformable registration that RT-Gaia computed and that has not been saved as DICOM yet is exported together with the dose (same purpose and anonymization); its download appears under the dose's download as **Deformable registration referenced by the RTDOSE (exported along with it)** and in the export log. Once it is in the library, later doses reference that copy. Doses whose summation type needs references RT-Gaia cannot write (for example a brachytherapy or treatment-record dose) cannot be saved; the form says why.

## Plans

### The Plans panel

When the case contains an RTPLAN, the task bar shows **Plans**. Its panel lists:

- the plan (choose one if the case has several), **Machine**, **Position** and **Prescription** with the number of fractions and total MU;
- **Show ISO on images**, **Arc ticks on images** and **Beams in 3D**;
- each isocenter with **Go to ISO** and the beams that use it;
- a beam table (gantry, collimator, couch, energy, MU, number of control points; electron beams also show the applicator and whether there is a cutout); treatment beams first, setup fields last, arcs as start → stop with direction.

With **Show ISO on images** (on by default), isocenters are drawn in every 2D cell as a gold cross with a ring. When the isocenter is not on the current plane, the marker is dashed and labeled with the distance and direction, for example "ISO 12.3 mm S".

### BEV / MLC and control points

![Plan review: the axial view with the isocenter and arc ticks, the BEV / MLC cell with the MLC aperture over a DRR, the control-point timeline and the gantry sketch, and the Plans panel](assets/screenshots/plan-bev.jpg)

**BEV / MLC** below the plan panel is the beam's-eye view of the selected beam: the aperture in yellow, the jaws as a dashed line, and the aperture area in cm². For an electron beam the aperture is the cutout outline, the applicator opening is drawn as a dotted line, and the area is that of the cutout; **Beams in 3D** also draws the cutout. **Put in cell** moves it into a layout cell.

- For dual-layer MLCs choose **MLC layers overlaid** (light passes only where both layers are open) or **MLC layers separately**.
- **Fit aperture** zooms to the largest aperture over all control points; **Whole field** shows the full leaf and jaw range. `Ctrl` + wheel zooms further. **Follow collimator** rotates the view with the collimator angle.
- The timeline below steps through control points: first, previous, **Play** / **Pause**, next, last, or drag the slider. Playback speed is 5, 10, 20 or 30 control points per second; this is not the real delivery time. With the view focused, `←` / `→` step and `Space` plays or pauses; the mouse wheel over the view also steps.
- The readout shows gantry, collimator and couch angles, cumulative MU and MU per degree.

**DRR** (on by default) draws a digitally reconstructed radiograph of the current control point, computed on the server from the CT. Choose the contrast (**High contrast**, **Soft**, **Original**, or **Custom** with center and width), the DRR opacity and the **Leaves** opacity, and tick **Projected contours** to project up to 12 visible structures onto it. During playback a smaller DRR follows; the full size is filled in when playback stops.

### Arcs, beams in 3D and the gantry sketch

- **Arc ticks on images** draws the current beam's arc around the isocenter in axial cells: one tick per control point, longer ticks for more MU per degree; the dashed line is the beam direction at the current control point.
- **Beams in 3D** draws every treatment beam's trajectory and the current aperture in the 3D cell, with a small BEV in its corner. The 3D image updates when playback stops.
- **Gantry sketch** draws a ring gantry (Halcyon / Ethos) or a C-arm, depending on the machine, seen from the foot of the couch and from above, following the gantry and couch angles of the current control point.

### Recalculating the dose

**Recalculate dose** in the Plans panel recalculates a photon or electron plan on the planning CT with an independent engine, so that the result can be compared with the TPS dose (gamma, DVH, dose difference). It is research software: the built-in beam model is a demo that represents no real machine, and every result says so.

- Choose the engine: **GPU Monte Carlo (RT-Gaia)** (the default when the server has an NVIDIA GPU), **OpenTOPAS (Geant4) Monte Carlo** (the reference engine, on the CPU), **CCCS convolution (RT-Gaia, GPU)** (a deterministic collapsed cone engine, about a second per beam, without statistics; 1–2% from the Monte Carlo engines except in the first few millimetres of the build-up region; penumbrae within about 0.5 mm; output of 1–10 cm jaw and MLC fields within about 2%), or the **Pipeline test engine (not a dose calculation)** when the administrator has enabled it for testing. An engine that is not available on the server is listed with the reason. Both Monte Carlo engines use the same beam model, source and patient model; the GPU engine runs about a hundred times more histories per second, so its results are far less noisy for the same waiting time. Its collimators only attenuate the beam (no collimator scatter or electron contamination), which makes its absolute dose about 1.5% higher than the OpenTOPAS head simulation.
- **Dose grid**: **Same grid as the TPS dose** (when the case contains a dose that references the plan) or **CT extent, 2.5 mm**.
- **Statistics**: for OpenTOPAS **Quick (2 million histories)**, **Standard (20 million histories)** or **Fine (100 million histories)**; for the GPU engine **Quick (200 million)**, **Standard (1 billion)** or **Fine (4 billion)**. More histories give a smaller statistical uncertainty and take longer, roughly in proportion. Use Standard or Fine for comparisons; Quick results are noisy, especially on a 2.5 mm grid. With the GPU engine a whole VMAT plan at Standard takes about half a minute, so the calculation grid can stay at the dose grid's own spacing.
- **Calculation grid**: **4 mm (recommended)**, **3 mm**, **5 mm** or **same as the dose grid**. The Monte Carlo dose is scored on this grid and then interpolated to the dose grid. The statistical noise falls with the voxel volume (a 4 mm grid has about half the noise of a 2.5 mm grid for the same histories) and the run is faster; the cost is that the penumbra is averaged over the larger voxels.
- Click **Recalculate dose**. The job lists what it uses: the beam model, the CT calibration (and why it was chosen), the dose grid, and the beams, MU and fractions. The calculation runs on the server; the progress bar follows it and **Cancel** stops it.
- **Model sensitivity** (GPU engine only): a beam model fitted to beam data often has parameters that the data
  cannot pin down — other values fit the measurements equally well (the fit report marks them *weakly
  constrained*). With this box ticked, the plan is recalculated once with each of those alternatives (up to two per
  fit stage, with the same random seeds so that most of the noise cancels), and the job lists, for each one, how
  much the dose in the high-dose region (≥ 50% of the maximum) changes: the median and the 5–95% range. This is
  the part of the result's uncertainty that comes from the beam model rather than from statistics; it takes one
  extra calculation per alternative. Built-in demo models and fitted models without weakly constrained
  parameters have nothing to vary, and the job says so.
- When it is done, the job shows the statistical uncertainty (1σ) where the dose is at least 50% of the maximum: the median and the maximum. When the median is above 3% it warns that the result is noisy, because noise alone then makes points fail a 3% gamma criterion; run again with more histories or a coarser calculation grid.
- **Load result** adds the dose of all fractions to the **Dose** panel as a temporary result, plus one dose per beam (hidden) when the plan has several beams, plus the **uncertainty map** (hidden): the statistical uncertainty (1σ, % of the local dose) of each voxel where the dose is at least 10% of the maximum, coloured from 0 to 10% with a line at 3%. The uncertainty map is not a dose: it cannot be used in dose operations, the DVH or saved as RTDOSE. A gamma comparison with a recalculated dose notes when its uncertainty is large compared with the dose criterion, because some failures in flat regions are then noise.
- When the case contains the TPS dose of the plan, two buttons compare the loaded result with it: **Gamma vs TPS (3%/2 mm)** runs a gamma comparison with the TPS dose as reference and the recalculated total dose as evaluated (global, 10% threshold; the TG-218 verdict applies) and shows the pass rate in the job; **DVH comparison** adds both doses to the DVH. Compare it with the TPS dose with **Gamma comparison**, add both to the DVH, or save it as RTDOSE (the derivation description names the engine, beam model, CT calibration and number of histories).

The built-in demo beam models are 6 MV with a flattening filter (single-layer MLC and jaws), 6 MV flattening-filter-free with a single-layer MLC and jaws, and 6 MV flattening-filter-free with a dual-layer MLC and no jaws (Halcyon-type, with a fixed primary collimator limiting the field to 28 × 28 cm); the model is chosen from the beam's energy, fluence mode and MLC type. Enhanced dynamic wedges are expanded into moving jaws; physical wedges need a matching wedge in the beam model (the 6 MV demo models have 15–60°; not with OpenTOPAS). Bolus referenced by the plan is calculated through its structure, which needs a density override. A structure's density override (in the structure's row of the ROI panel) is a relative electron density, a mass density, or an implant **Material** (titanium, Ti-6Al-4V, stainless steel 316L, CoCrMo, gold, PMMA, silicone) with its density; the first two change the HU inside the structure, a material replaces the tissue composition as well, so metal implants are not treated as dense bone. Material overrides work with the GPU Monte Carlo and CCCS engines (not OpenTOPAS, and not on a deformably registered CT) and are exported in the RTSTRUCT as a mass density with the elemental composition. Plans that cannot be calculated are refused with every reason listed: ion beams other than proton pencil-beam scanning (proton plans have their own engine, see Proton plans), photon beams with blocks, compensators or applicators, gantry pitch, couch pitch or roll, collimator or couch angles that change within a beam, MLCs along Y, unknown beam limiting devices, beams without MU, unsupported patient positions, and beams with no matching beam model. Dose is reported only inside the BODY contour (dilated by one voxel; without a BODY structure, the body found on the CT) and in solid objects outside it (above −600 HU: couch, mask, head rest); everywhere else counts as air. The air around a patient often reads −950 to −900 HU (0.05–0.1 g/cm³), where the Monte Carlo dose to the thin "air" is high and noisy. The same rule applies to inverse planning results. Inverse planning also leaves out voxels below 0.1 g/cm³ with at least half of their 26 neighbours in air (partial-volume skin voxels next to air, whose Monte Carlo dose is too noisy to use), both when it evaluates goals and in the saved dose. **Show in air too** in a calculated dose's row (Data panel) adds the dose in air with the same colour scale, for display only: it is not part of the dose for the DVH, goal evaluation, dose operations or exported RTDOSE.

Electron beams (GPU Monte Carlo only) use demo models for 6, 9, 12 and 15 MeV fitted to published Elekta Versa HD commissioning data; they represent no real machine. The field is the cutout outline in the plan (the aperture block, projected to the isocentre plane), or the applicator opening when there is no cutout (from the applicator geometry, or from a name such as `10x10` or `A10`, in cm). The cutout plate follows the plan: its material (lead, or Cerrobend and other low-melting alloys), thickness and tray distance with the mounting side, with divergent edges unless the plan says otherwise; what the plan leaves out comes from the beam model (13 mm of Cerrobend whose lower face is 95 cm from the source), and the job notes a cutout far from where the model was fitted or a material it does not recognise. The applicator itself adds no scatter, so output differences between applicators are not modelled. Against public measurements of small cutouts (Han 2025, 6 MeV, 2-5 cm), the demo model makes the depth dose of cutouts under about 4 cm too shallow (R90 of a 2 cm cutout about 6 mm short) and the penumbra 1.5-2 mm too wide. The patient surface is found on the CT, so the stand-off follows the setup; the job notes when it differs from the plan's SSD by more than 5 mm. One MU gives 1 cGy at the depth of maximum dose for a 10 × 10 cm applicator at SSD 100 cm in water; the output of other cutouts and SSDs comes out of the simulation. Only the region within about 4 cm of the beam edge and 30 cm below the skin is calculated, on a 2 × 2 × 1 mm grid along the beam that is interpolated to the dose grid. **Statistics** for electron plans count incident electrons: **Quick (10 million)**, **Standard (40 million)** or **Fine (160 million)**, each with as many contamination photons; Standard takes one to two minutes per beam. The calculation grid and model sensitivity settings are hidden for electron plans. **Split by source** gives the dose of the source electrons and of the photon contamination, and electron plans can be calculated on a daily image like photon plans. Electron arcs, shielding blocks, wedges and model sensitivity are not supported for electrons; electron plans cannot be the starting point of inverse planning, but **Electrons (forward planning)** creates new ones (see Inverse planning).

### Proton plans

For an RT Ion Plan (proton pencil-beam scanning) the beam table shows, for each beam, the energy range, the number of energy layers and spots, and the range shifter. The BEV shows the spot map of the energy layer at the current control point, each spot drawn with an area proportional to its weight, with the spot count and energy. **Check plan** checks the plan against a machine profile and lists failures first:

- the machine name, the prescription and fractions, and how the plan is written (absolute or relative weights, MU or particle count, paintings);
- energies within the machine's range (and energy table, when it has one), spots within the scan field, spots below the minimum or above the maximum MU per painting, and that the spots add up to the beam meterset;
- range shifters known to the machine with the same water-equivalent thickness, inserted in at least one layer; a snout that moves within a beam; the virtual source distances;
- an estimated delivery time per beam (layer switches, spot switches and the dose rate).

Without a profile for the plan's machine, the built-in demo profile (typical values, not a real machine) is used and the check says so.

#### Proton dose calculation

**Recalculate dose** for a proton plan recalculates it with the **Proton GPU Monte Carlo (RT-Gaia)**, an independent engine (the engine cannot be changed for proton plans). Every spot of the plan is simulated from the beam model through the patient CT: each beam on its own grid along the beam axis, the CT converted to proton media with the same calibration curve as photons (material overrides for implants and couch structures included), and range shifters simulated as real PMMA slabs. The slab thickness is the stated water-equivalent thickness converted with the same Geant4 stopping powers the transport uses (the CSDA range difference at the mean energy of the layers that use it, about 1.166 mm of water per mm of PMMA), and a slab face that falls inside a voxel fills that voxel with proportionally reduced density, so the slab pulls the range back by its stated WET on any grid (within 0.15 mm in the validation at 120–180 MeV for 30 and 57 mm WET; before, the slab was rounded to whole voxels, up to 2 mm of PMMA on a 2 mm grid). The options are:

- **Statistics**: **Fast (1 million protons)**, **Standard (4 million protons)** or **Fine (16 million protons)**, shared among the beams by their number of protons. A two-beam plan at Standard takes about one and a half minutes on a free GPU, plus about 10 seconds to load the physics tables. The statistical uncertainty (1σ) of a proton result is computed from the simulation's batches after they have been resampled onto the dose grid, so it includes the interpolation from the beam grid and the correlation between neighbouring voxels; it agrees with the difference between two runs with different random numbers (an earlier estimate interpolated the variance and was about 1.5 times too high on a 3 mm grid).
- **Calculation grid**: **3 mm (recommended)**, **2 mm** or **4 mm**, the voxel size of the beam grids. Bragg peaks and distal fall-offs are steep, so the grid is finer than for photons; 2 mm is noisier for the same number of protons.
- **Dose quantity**: **dose-to-water** (the default, as clinical proton TPSs report) or **dose-to-medium**. Dose-to-water is scored during the simulation with the water-to-medium stopping-power ratio of each step; the two differ by a few percent in bone and near metal.
- **RBE**: **Gy(RBE): constant RBE 1.1** (the default, ICRU 78) or **Physical dose (Gy, no RBE)**.
- **Density overrides** and **Image to calculate on** work as for photon plans: an image of the day (a verification CT or a CBCT) is resampled onto the planning CT grid with the current registration, or deformed with the built-in demons step or a saved deformable registration.

**Load result** adds the total dose (named with "(RBE 1.1)" or "(physical)"), one dose per beam (hidden), the uncertainty map and the **LETd map** (hidden) to the **Dose** panel. RBE-weighted doses are shown in Gy(RBE) in the dose legend, colour bar and Dose panel, and are saved as RTDOSE with DoseType EFFECTIVE (physical doses: PHYSICAL); the derivation description names the RBE, the dose quantity and the beam model. The verification report against the TPS dose works as for photons; for proton plans the isocentres come from the ion plan, the report lists the RBE and the DoseType of both doses, and it explains when they differ (an RBE-weighted TPS dose against a physical recalculation differs by the factor 1.1) or when the recalculation is dose-to-medium.

The built-in beam model **demo PBS (synthetic)** covers 70–220 MeV with single-Gaussian spot optics and typical spot sizes; it represents no real machine, and every result and report says so. Energies outside the model are refused. Only pencil-beam scanning is calculated: apertures, compensators and range modulators are refused.

#### LETd map and LET statistics

The **LETd map** is the dose-averaged linear energy transfer in keV/µm as defined by the ESTRO-EPTN consensus on LET reporting (2024): in water at unit density, primary and secondary protons, unrestricted; the beams are combined weighted by their dose. It is drawn only where the dose is at least 10% of the maximum (LETd is dominated by noise elsewhere), from 0 to 10 keV/µm with a line at 4 keV/µm that can be switched off. LETd is not a dose: it cannot be used in dose operations, the DVH or saved as RTDOSE. Prescriptions and evaluations still use Gy(RBE) with the constant RBE; high LETd in an organ, especially at the end of range, means the biological dose there is probably higher than with 1.1.

**LET statistics (EPTN)** in a finished proton job reports, per structure and only for voxels with a dose at or above the **Dose threshold** (default 10% of the reference maximum dose, or a value in Gy): the share of the volume above the threshold, the mean and dose-weighted mean LETd, the median, **L2%** (the LETd exceeded in 2% of the volume, a near-maximum not driven by a single noisy voxel), the maximum, the mean D·LETd (Gy·keV/µm) and the share of the volume with LETd ≥ 2 and ≥ 4 keV/µm, with an LET-volume histogram (LVH) for each structure. The statistics are stored with the job.

#### Verification CT and replanning triggers

To see whether anatomical changes call for a new plan, calculate the plan once on the planning CT and once on a verification CT (or another image of the day) by choosing it as the **Image to calculate on**. A verification CT in the same frame of reference is used directly; others need a registration. When several CTs share the plan's frame of reference, the plan is calculated on the primary image unless a daily image is chosen.

**Replanning triggers** in the job on the verification image compares its dose with the nominal plan dose and judges each criterion of a template:

- **Mayo Clinic head and neck** (Evans et al., Int J Part Ther 2020): CTV D95 < 100%, V100 < 90% or D1 > 115% of the prescription → replan; organs of priority 1–2 whose key metric increases by more than 5%, priority 3 by more than 10% → review.
- **University of Florida head and neck CBCT** (Reiners et al., Cancers 2023): high-risk CTV D99 drops by more than 3%, standard-risk CTV by more than 5% → review.
- **Emory virtual CT** (Stanforth et al., JACMP 2022): CTV D95 drops by more than 2.6% → replan.
- **Generic** (starting values): target D95 drops by more than 3%, D99 by more than 5% or D2 rises by more than 5% → review; organs of priority 1 increase by more than 5%, others by more than 10% → review.

The **nominal plan dose** is, by default, the latest finished calculation of the same plan on the planning CT (same engine, so differences come only from the anatomy), otherwise the TPS dose (engine differences then count as changes too, and the result says so). The **prescription** comes from the plan (targets with a dose in their name use that) and can be entered; without one, criteria relative to the prescription are not evaluated. Structure roles are suggested from the names and can be changed: target (with high or standard risk), organ (priority 1–3 and key metric maximum or mean) or not evaluated; a CTV (or ITV) is the target when there is one, otherwise the PTV. A criterion relative to the prescription that the nominal plan already fails is shown as **Nominal already fails** and does not trigger; organ increases also need an absolute change above 1% of the prescription. The result is **Replanning suggested**, **Review suggested** or **No trigger**, and is stored with the job.

Limitations: with a rigid registration the planning structures are applied unchanged to the dose of the day; with a deformable registration the dose is mapped back to the planning anatomy, and registration errors go straight into the result. The thresholds are published practices of individual centres for specific sites; they are prompts for review, not clinical decisions, and must be reviewed by your department. With the demo beam model the verdict only demonstrates the workflow.

### Robustness evaluation

**Robustness evaluation** in the Plans panel recalculates the plan once per error scenario in a single dose calculation job and reports how the dose holds up. It works for proton plans (setup and range errors) and photon plans (setup errors only); electron plans are not supported.

- **Setup ±** (default 3 mm): the isocentre is shifted by this distance along each of the six patient axes (left/right, anterior/posterior, superior/inferior), which is the same as the patient moving the opposite way; all beams move together. **with diagonals** adds the eight diagonal directions with the same length (14 directions in all, as in the Dutch protocol).
- **Range ±** (protons, default 3.5%): the CT-derived density (and so the stopping power) is scaled by 1 ± this fraction for all beams together. Material overrides (implants, couch) and range shifters are not scaled.
- **Scenario combination**: **Setup × range combined (7 × 3)** calculates every setup position (including no shift) with the range unchanged, + and −, as the ESTRO-EPTN consensus asks for static targets (21 scenarios with the defaults); **Separate (nominal + 6 + 2)** calculates the setup and range errors one at a time (9 scenarios). The button shows how many scenarios will be calculated. Photon jobs only have the setup scenarios.
- **Statistics**: the nominal dose uses the chosen number of histories; the scenarios use 1/4, 1/2 or the same. Scenario doses are calculated with the same random number sequence as a low-statistics copy of the nominal (correlated sampling), and the proton engine measures, batch by batch, how much of the noise this actually cancels: on the synthetic two-beam phantom the noise of the difference was still 83–91% of that of two independent runs (a changed density or isocentre soon sends the histories apart). Each scenario is therefore stored either as the nominal dose plus its difference from the low-statistics copy, or as the scenario dose itself, whichever is less noisy relative to the nominal (with 1/4 of the histories this was the scenario dose itself in every scenario). Each scenario's statistical uncertainty in the high-dose region is listed with the evaluation, for the stored dose.
- **Noise in the voxel-wise doses**: the voxel-wise minimum over many noisy scenarios is pulled down, and the maximum up, by noise alone — by up to σ × E[max(0, Z₁…Z_K)] (1.42 for 8 scenarios, about 1.9 for 20), where σ is the noise of a scenario relative to the nominal. The report gives this bias, how much of the spread between the voxel-wise minimum and maximum it explains, and marks voxel-wise goals missed by less than the bias with ≈ (more histories needed before concluding); goals in each scenario are marked within statistical uncertainty as in inverse planning. On the synthetic phantom with 4 million nominal and 1 million scenario histories (9 scenarios) the bias was about 3.3% of the local dose and about 30% of the min–max spread in the high-dose region; more scenario histories reduce it as 1/√N.
- When the job is done, **Evaluate** judges the clinical goals in every scenario. The goals are the case's most recent goal set (your own first, from Inverse planning); without one, every target with a prescription (from the plan or the dose in its name) gets **D98 ≥ 95%** (constraint) and **D2 ≤ 107%** (objective) of the prescription. The evaluation is stored with the job and is also available from the API with explicit goals.
- The report follows the ESTRO-EPTN consensus (Fracchiolla 2026) and the Dutch national protocol (Korevaar 2019): target metrics (D98, D95, D50, D2, Dmean) on the **nominal** dose; robustness as the **scenario pass rate** (a scenario passes when all its constraints are met, or all goals when there are no constraints); **serial organs** (spinal cord and canal, brainstem, optic chiasm and nerves, cauda equina, sacral and brachial plexus, retinas, cochleas, by their TG-263 name) reported on the **worst scenario**; other organs on the nominal dose. Every metric also lists the range over the scenarios and the **voxel-wise** value: goals of the form ≥ (coverage) are judged on the voxel-wise minimum dose and goals of the form ≤ (hot spots, serial organs) on the voxel-wise maximum. The **worst scenario** is the one with the lowest D98 of the main target (a CTV when there is one).
- **DVH band** shows, for each structure, the range of the DVH over all scenarios with the nominal curve (solid) and the worst scenario (dashed).
- **Voxel-wise minimum**, **Voxel-wise maximum** and **Worst scenario** load those doses into the **Dose** panel as temporary results. The voxel-wise doses are not dose distributions that can actually occur; they are for judging CTV coverage and hot spots.

A proton evaluation with 21 scenarios takes roughly 21 × (scenario fraction) + 1 times as long as the nominal calculation. Rotational errors, independent setup errors per beam, random (fractionated) errors, breathing motion and probabilistic evaluation are not included.
#### Treatment records (machine logs)

RT Ion Beams Treatment Records (the DICOM form of a proton machine's delivery log) are imported like other RT objects; on the Data page they sit under the plan they reference (**REC n** on the plan row), and they open together with their plan. A record whose plan is not in the library is listed under the study's unlinked objects. **Treatment records (machine logs)** in the plan panel lists the records of the plan (treatment date and time, fraction, beams, and **Interrupted** when a beam did not end normally). Selecting a record compares it with the plan spot by spot:

- the delivered position of every planned spot against the plan (dx, dy and the distance dr, at the isocentre plane) and the delivered meterset against the planned one (%), with the mean, standard deviation, 95th percentile and maximum, histograms, and the share of spots within the tolerances — by default ±1 mm and ±10 %, the criteria used in published log-based QA (Ates 2023), adjustable before **Analyze again**;
- per beam the planned, specified and delivered meterset, delivered energy layers, out-of-tolerance spots and the termination status; spots of the plan that were not delivered count as −100 %, and beams absent from the record are listed but not counted as undelivered;
- the out-of-tolerance spots (first 30 listed); **Mark out-of-tolerance spots on the BEV** circles them on the BEV spot map (red ring at the planned position, a line to the delivered position, dashed ring for spots not delivered).

**Reconstruct dose from the record** recalculates the dose on the planning CT with the proton GPU Monte Carlo from the delivered spots (positions, metersets and energies; the plan's geometry), projected over the plan's number of fractions so it can be compared with the plan. **Also recalculate the plan** calculates the plan itself with the same engine and beam model, and **Compare with planned** gives the γ pass rate (2 %/2 mm by default), DVH metric differences and the high-dose ratio of the reconstruction against that recalculation; reconstructions load into the Dose panel like other recalculations. Several records of the same fraction (for example an interrupted beam and its continuation) can be combined through the API (`with=` on the analysis, a list in `treatment_record_sop`). When the record's meterset unit differs from the plan's (MU against particle count, NP), every energy layer is converted with the beam model's protons per MU at that layer's energy (the same number the dose engine uses, so the reconstructed dose does not depend on the unit); layers outside the beam model's energy range use the machine profile's constant. The analysis notes say which unit was converted, with which factor and from where; other units are refused. Vendor log formats other than the DICOM record are not read yet.

### Brachytherapy plans

Brachytherapy plans show their sources, channels and dwell positions instead of beams; see
[Brachytherapy (research)](#brachytherapy-research).
### MR-Linac (research)

**Magnetic field (MR-Linac)** in **Recalculate dose** calculates a photon plan in a static magnetic field, as on an MR-Linac: the secondary electrons are bent by the Lorentz force, which shifts the dose laterally, makes the build-up shallower and raises the dose where the beam leaves tissue into air (the electron return effect, ERE). It is shown for photon plans when the **GPU Monte Carlo** engine is chosen.

- **Presets**: **Elekta Unity 1.5 T** (field along IEC −Y, the bore axis: from head to feet for a head-first supine patient; the beam is always perpendicular to it) and **ViewRay MRIdian 0.35 T** (along the bore axis; the sign of its direction is an assumption, the job says so). **Custom field** takes a strength up to 3 T and an IEC fixed axis. The field is fixed in the room; for each beam it is turned into patient coordinates with the patient position and couch angle.
- The field is listed with the job, appended to the result's name (**B 1.5 T**), stored with the result and written into the RTDOSE derivation description.
- **MU**: the machine is calibrated in its field, so the GPU engine calibrates the beam model in the same field at the model's reference conditions (10 × 10 cm, SSD 100 cm, depth of maximum dose); 1 MU still gives 1 cGy at the depth of maximum dose, which moves from about 15 to 11 mm for the demo 6 MV FFF beam at 1.5 T.
- Only the GPU Monte Carlo has the field. CCCS (its kernels are calculated without a field) and OpenTOPAS (the field is not yet set up for the patient calculation) are refused instead of silently calculating a field-free dose; electron and proton plans cannot have a field.
- **Inverse planning** accepts the same field (`options.magnetic_field` of the planning request; there is no control in the planning panel yet). The fluence and aperture optimization uses CCCS without a field; the field enters through the Monte Carlo corrections of the aperture optimization and the final Monte Carlo dose on which the goals are judged. A field therefore needs a deliverable plan and the GPU Monte Carlo, and the result says how the field was used.

**Method.** Between interactions a charged particle moves on a helix around the field: over each straight segment of the condensed-history step its direction is turned about B by κ·L (κ = 0.2998·B/p, with the momentum at the middle of the step) and it moves along the chord of the helix, which is exact in vacuum; the multiple-scattering deflection stays at the random hinge between the two segments. A step turns at most 0.1 rad about the field. In the field, the energy lost in a step and the energy left when an electron stops are deposited in the voxel where the step started, and a discrete interaction is skipped when the step ended in another voxel, so that a step crossing from dense tissue into air cannot leave dense-tissue energy in an air voxel. Photons are not affected. Without a field the engine runs exactly as before (bit-for-bit identical results).

**Validation** (`scripts/validate-mr-linac.py`, checks in `test_gpumc_magnetic.py`; the reference engine is OpenTOPAS / Geant4 11.4 with a dipole field, ClassicalRK4 and a 0.01 mm chord distance):

- **Gyroradius**: 0.5 and 2 MeV electrons and positrons in near vacuum at 0.35 and 1.5 T circle with radii within 0.6 % of p/(0.2998·B), on the side given by the sign of the charge.
- **Fano cavity test** in a field (Malkov & Rogers 2016; with an isotropic source uniform per unit mass, as Bouchard & Bielajew 2015 showed a field requires): 1 MeV electrons, water walls with a 2 mm low-density layer. Density ratio 100: 0.997–1.000 for 0, 0.35, 1.5 and 3 T, field parallel or perpendicular to the layer, step angle limits 0.05–0.2 rad (1σ 0.07 %). Density ratio 1000: 0.996–1.007 (1σ 0.2–0.3 %). The field-free engine gives 1.001 at ratio 100 but 1.055 at ratio 1000, because it lacks the boundary handling of the field path.
- **Electron return effect and lateral shift** (6 MV spectrum, 5 × 5 cm parallel beam, water 40 mm / air 20 mm / water, field perpendicular to the beam, 2 mm voxels): the dose in the 4 mm of water before the air gap rises by 38.9 % at 1.5 T in both engines (13–15 % at 0.35 T) and falls to 0.60 of the field-free dose in the 4 mm after it (GPU 0.601, OpenTOPAS 0.603); between 15 and 35 mm deep the field raises the dose by about 1 %, and 80–100 mm deep it changes it by less than 0.5 %, in both engines (field-free, the two engines agree within 0.2 % there and within 1.3 % next to the air gap). The profile shifts towards F = q v × B by 1.06–1.11 mm at 1.5 T (OpenTOPAS 0.91–0.98 mm) and 0.37 mm at 0.35 T (OpenTOPAS 0.30–0.36 mm). Raaijmakers et al. (2005) reported about 40 % ERE at a water–air interface at 1.5 T.

**Limitations.** No public beam data exist for MR-Linacs (Unity 7 MV FFF, MRIdian 6 MV FFF), so there is no MR-Linac beam model: the field is applied to the demo beam models, and a real Unity or MRIdian plan needs a beam model of that machine (fitted from its beam data) to be calculated. The MR-Linac head, the cryostat and the field outside the patient are not modelled (electrons leaving the calculation grid are lost; electrons that curl back from air beyond the grid are missing, so keep some air around the patient in the dose grid). The field is uniform; fringe-field gradients are ignored. Electron contamination is transported in the field from the patient surface. Dose to medium only.

### Gamma Knife plans

For a Gamma Knife plan the panel shows a shot table (beam-on time, relative weight and dose at the prescription point) with **Go to shot**, and **Show shots on images** marks shot positions within 8 mm of the current slice. There is no BEV, arc or beam display for these plans.

### Limitations

- Apart from **Recalculate dose**, plans are shown for review only: RT-Gaia does not simulate delivery (leaf speed and dose rate are ignored) and does not check collisions; the gantry sketch is schematic.
- Gantry pitch, couch pitch or roll and unrecognized patient positions are not supported for the DRR; RT-Gaia says so instead of drawing a wrong image.

## Inverse planning (experimental)

**Inverse planning** suggests plans: from goals you set — prescription doses of the targets and tolerance doses of the organs — RT-Gaia optimizes IMRT or VMAT plans, calculates their dose with Monte Carlo and shows how well each goal is met. The suggested plans are for reference and selection. They are not approved and not for treatment: import the one you prefer into the clinical TPS, recalculate it there and edit and approve it with the usual checks. RT-Gaia is a simulation platform close to clinical practice, in which every setting can be changed and every result is evaluated against the same goals.

The **Inverse planning** button in the toolbar (shown when the case has structures) opens the panel on the right.

### Goals and constraints

- **Prescription**: you set it; nothing is taken from structure names or the clinical plan. Choose any structure and click **Add as target** with its prescription dose — the total dose of the whole course, not the dose per fraction — and enter the number of fractions; each target then shows its dose per fraction. Several dose levels are allowed. Every structure is shown with its ROI type (PTV, CTV, GTV, ORGAN, EXTERNAL…) from the RTSTRUCT's RTROIInterpretedType; when the RTSTRUCT gives none, the type is guessed from the name and marked as guessed (`?` in lists). Changing a prescription does not change goals already filled in from it; apply the template again if needed.
- **Templates**: once the targets and the number of fractions are set, choose a template and **Apply template**: every target gets coverage and hot-spot goals from its prescription, and the organ goals are added. Structure names are matched to AAPM TG-263 names (`Lt Parotid` → `Parotid_L`, `BODY` → `External`, PRV and "minus GTV" structures). Template entries without a matching structure are listed so that you can pick the structure by hand. The built-in templates hold common starting values from the literature (QUANTEC, ICRU 83, RTOG; AAPM TG-101 for single-fraction brain radiosurgery), each with its source; they are not clinical limits — review them against your department's protocols. Organ tolerances depend on fractionation: applying a conventional-fractionation template to a plan with more than 3 Gy per fraction, or the single-fraction template to several fractions, shows a warning. Administrators can add department templates.
- **Goals**: each goal is a structure, a metric and a limit: near-maximum dose (D0.03cc by default), near-minimum, mean, Dx (% or cc), Vx (% or cc), gEUD, the homogeneity index HI or the Paddick conformity index CI. Each goal is either a **constraint**, which the optimization must meet, or an **objective**, made as good as possible once the constraints are met, with a priority (1 highest) and a weight. Objectives are optimized in priority order: first the priority 1 objectives; what they achieve is then held while priority 2 is optimized, and so on. The weight orders objectives within the same priority. HI and CI are evaluated but not optimized directly. Goals given as a percentage of the prescription (`%Rx`, possible through the API) are converted to Gy when the goal set is saved or the job is sent: a target's own prescription, the highest one for organs and the body.
- **Evaluate on**: tick up to four doses in the case (the TPS dose, recalculated doses, suggested plans). Every goal then shows its value and margin for each dose (green met, red not met; grey when the dose grid does not cover the structure).
- **Save** stores the goal set with the case. Everyone can see saved goal sets; only the person who saved one can change it, others can **Copy as mine**.

### Optimizing

- **Technique**: **IMRT** with step-and-shoot or sliding window delivery (fixed directions), or **VMAT** (arcs). Sliding window turns the optimized fluence into leaf trajectories: each leaf pair sweeps once across the field at most at the leaf speed you choose (20, 25 or 30 mm/s at the maximum dose rate), and the plan is saved with dynamic beams.
- **3D conformal** (fixed beams with field-in-field and enhanced dynamic wedges) and **conformal arcs** shape the leaves to the target projection and optimize only the MU.
- **Electrons (forward planning)**: see below; there is no optimization.
- **IMPT (proton PBS, research)**: spot placement, robust optimization and proton Monte Carlo; see below.
- **Machine**: by default the beam model that fits the clinical plan's beams (6 MV when there is no plan). Choosing a beam model sets the energy, fluence mode and MLC of the suggested plans; the clinical plan then only provides the directions and isocenter. A dual-layer MLC model (Halcyon-like, without jaws) optimizes on 5 mm effective rows where the two staggered layers overlap: step-and-shoot and VMAT optimize both layers' leaves directly; sliding window splits each direction's fluence into a lower-layer and an upper-layer profile and delivers them as two beams (the lower leaves sweep while the upper layer opens as a backup, then the other way round), which keeps the 5 mm resolution at the cost of more MU. A row that is narrower than both neighbouring rows cannot be shaped by two staggered layers and gets the intersection of its neighbours' openings.
- **Directions**: by default those of the clinical plan you choose (IMRT turns each arc into a direction every 40°; VMAT uses its arcs), otherwise seven equally spaced beams or two full arcs. The beam table always lists the directions the optimization will use; changing any of them makes the list your own (**Clear (use default)** goes back). Use the presets or edit the gantry, collimator and couch of each beam or the start, stop, direction, collimator and couch of each arc. **Automatic angles** (IMRT) chooses 5, 7 or 9 directions from coplanar candidates every 20°.
- **Beams on images** (on by default) draws each beam's central axis through the isocenter (for electrons, through the target centre) in the cells whose plane the gantry rotates in (axial when the couch is at 0°): a solid line towards the source, a faint dashed line for the exit, the beam's name, and the selected beam in gold. VMAT and conformal arcs are drawn as the range of gantry angles they cover, with an arrow for the direction. Click a row of the table to select a beam.
- **Drag beams on images**: with this tool on, press on a beam's line in an axial cell and drag to turn its gantry angle (whole degrees, 5° with Shift); press on empty space to add a beam in that direction. Beams whose couch is rotated can only be edited in the table.
- **BEV preview**: the beam's-eye view of the selected beam before optimization, a DRR with the projections of the structures used by the goals, so that you can see which organs lie along the beam. The apertures appear after optimization.
- **Isocenter**: the clinical plan's, or the centre of the highest-dose target. Without a clinical plan (planning from scratch) the isocenter is the target centre, the directions are the presets or your own, and the RTPLAN refers to the RTSTRUCT whose structures the goals use when they all come from one imported structure set; otherwise the goal structures are exported as a new RTSTRUCT together with the plan (in Export records, or in the library with **Save to library**) and the plan refers to it, because DICOM requires a patient-based plan to name its structure set.
- **MU efficiency** (off, standard, strong; standard by default): among plans with about the same dose, prefer fewer MU. For IMRT, once every priority has been optimized, the fluence is made as smooth as possible without letting any goal get worse; for VMAT, the aperture optimization gets a small cost per MU. Without it, cases with several small targets reached about twice the MU of the clinical plan.
- **Calculation grid** (3, 4 or 5 mm), **beamlet** width (5 or 10 mm), **smoothing** of the fluence, the **normal tissue objective** (outside the targets the dose limit falls from 105% to 60% of the prescription with distance), **setup error ±3 mm** (below), and for VMAT the **leaf travel per degree** limit (3, 5 or 10 mm), the **control point** spacing (2° or 4°), the **aperture optimization sector** (10°, 20° or 40°: the aperture optimization computes each segment's dose with beamlets within this angle, finer is more accurate and slower) and **jaw tracking**.
- **Start optimization** runs a job on the server. On the synthetic phantom it takes a few minutes; for a thoracic VMAT plan with two full arcs on a 4 mm grid each deliverable plan took 5 to 10 minutes (aperture optimization 3 to 6 minutes, Monte Carlo 1.5 to 5 minutes), so with the balanced plan and two trade-offs the job took 18 to 30 minutes. The job:
  1. optimizes ideal fluences with the CCCS engine (the **ideal fluence** result, not deliverable) — a balanced solution and, for each trade-off (target coverage and the highest-priority organs with objectives), a solution that favours it;
  2. turns the balanced solution and the first trade-offs into deliverable plans: leaf sequencing, then direct optimization of the apertures and MU against the CCCS dose of the real apertures, then corrections from the GPU Monte Carlo dose;
  3. evaluates every goal on a final Monte Carlo dose. If a target has a coverage objective such as D95 ≥ prescription, the MU are scaled to meet it exactly, unless any constraint is unmet or scaling would break one.

  A candidate whose target median dose (D50) is more than 15% away from the prescription is marked **on the wrong scale**: the goals' units or values are probably wrong (for example a percentage taken as Gy). Copilot does not load such a candidate.

### Electron forward planning

Choose **Electrons (forward planning)** as the technique. Each electron beam (one by default; **Add beam** for more) is set up from the prescribed targets:

- **Direction**: the gantry, collimator and couch of the beam, or with **Choose the gantry angle automatically** (on by default) the gantry angle, tried every 5°, at which the deepest part of the target is shallowest.
- **Isocenter and SSD**: the central axis passes through the target centre; the isocenter is placed on the skin for SSD 100 cm, or above it for an extended SSD set in the beam table.
- **Energy**: **Automatic** picks the lowest energy whose R90 (of the demo model in water) covers the deepest part of the target (95th percentile of the water-equivalent depth along the rays), or choose 6, 9, 12 or 15 MeV. When even 15 MeV does not reach, the result says so.
- **Cutout**: the target projected to the isocentre plane plus the **cutout margin** (10 mm by default), as a star-shaped outline around its centre, so concave parts are filled in; the cutout is Cerrobend at the beam model's position. **Applicator**: the smallest square applicator (6, 10, 14, 20 or 25 cm) that holds the cutout with 5 mm to spare.
- **MU**: the beams are calculated with the GPU Monte Carlo, each beam's maximum is made equal and the MU are scaled so that the maximum dose (averaged over 3 × 3 × 3 voxels) is the prescription per fraction divided by the **prescription isodose** (90% by default).

**Create electron plan** runs a job (about a minute at Standard statistics). The result lists, for each beam, the energy and why it was chosen, the gantry angle, applicator, cutout area, SSD and MU; every goal is evaluated as for the other techniques, and **Load dose**, **Save as RTPLAN** and **Save to library** work the same way (the RTPLAN has the applicator, the cutout as an aperture block and the SSD). Bolus is not added automatically: when the target comes within 5 mm of the skin the result notes the surface dose; draw a BOLUS structure, give it a density override and create the plan again.

### IMPT (research)

Choose **IMPT (proton PBS, research)** as the technique to optimize an intensity-modulated proton plan with pencil-beam scanning. It is a research tool: the proton beam model and the machine are demos that represent no real machine, and the plan is saved as an unapproved RT Ion Plan.

- **Beams**: two lateral beams by default; edit them in the beam table, use the 2 or 3 equally spaced presets, or clear the table to use the beams of the proton plan chosen as reference. Without beams and without a proton plan, the directions are chosen automatically (1, 2 or 3; two by default): every 10° of gantry angle is tried and those with a short and uniform water-equivalent path to the target, whose range does not stop just in front of an organ at risk, are chosen at least 40° apart. The isocenter is the proton or photon plan's, or the target centre.
- **Spots and energy layers** are placed from the target: a square grid of spots in the isocentre plane (**spot spacing** 4–8 mm, 5 mm by default) wherever the target's projection is within the lateral margin (5 mm plus the setup error); along each ray the target's water-equivalent depth range is extended by the range error and a 3 mm proximal and distal margin. Energy layers start at the deepest depth and step by the width of the Bragg peak. When the shallowest layer would need less than the machine's lowest energy, the whole beam gets the thinnest range shifter that reaches; the snout is placed 30 mm upstream of the patient surface.
- **Optimization**: the dose of every spot in every voxel comes from an analytic pencil beam: depth–dose curves and multiple-scattering widths computed once with the proton Monte Carlo in water for every 5 MeV (cached), the water-equivalent path length along each diverging ray through the CT (the same stopping-power tables as the Monte Carlo), the beam model's spot size in air and range-shifter scattering. The goals, priorities and the normal tissue objective work as for photons. The weights are MU per spot per fraction.
- **Monte Carlo dose and correction**: the optimized spots are calculated with the proton Monte Carlo (dose to water × RBE 1.1, Gy(RBE)); the difference from the pencil beam is added to the optimization as a correction and the spots are optimized again, then the final dose is calculated with Monte Carlo. The correction is smoothed (3 mm) so that the optimization does not chase the statistical noise of one Monte Carlo run; goals missed by less than twice the statistical uncertainty are shown as **within statistical uncertainty** (D95 and maximum doses of a noisy Monte Carlo dose are biased low and high). **Monte Carlo protons** sets the histories of the correction run (4 million by default). The final run, on which the goals are judged, gets as many histories as needed for a median statistical uncertainty (1σ) of about 1% per voxel in the target: the uncertainty measured in the previous run is scaled with 1/√N (plus 15%), and if the final run still misses by more than 15% it is repeated once with the measured value. The number needed grows with the target volume divided by the voxel volume (every voxel must receive as many protons); on the synthetic phantom (a 116 cm³ target, 3 mm grid) it is about 9 million, which brought the target D95 within 0.2 Gy and the maximum within 0.7 Gy of a 32-million-history reference (at 2 million histories they were 0.7 Gy low and 2.6 Gy high) for about 25 seconds more Monte Carlo time. The limit is 40 million (`mc_max_histories`; the goal is `mc_uncertainty_pct`, 0 keeps the fixed number); the result shows the final histories and the uncertainty reached.
- **Robust optimization** (on by default): the plan is optimized for the nominal dose and the error scenarios together — the patient shifted by ± the **setup error** (3 mm by default) along each axis and the stopping power scaled by ± the **range error** (3.5% by default): 9 scenarios including the nominal, or 21 with **Scenarios: shifts × range**. **Voxel-wise worst case** (default) uses, for target goals, each voxel's lowest dose over the scenarios and, for hot spots and organs, the highest; **Worst scenario** minimizes the objective of the worst whole scenario (a smooth maximum). **Compare with a nominal plan** also optimizes the same spots for the nominal scenario only, so that both can be compared under the same scenarios.
- **Minimum MU**: after the optimization, spots below half the machine's minimum MU per spot are removed and the others below the minimum are raised to it, and the plan is optimized again with those bounds; every spot of the result is 0 or within the machine's minimum and maximum MU.
- **Reduce energy layers** (off by default): after the optimization, energy layers with less than a quarter of their beam's mean MU per layer are removed whole and the plan is optimized again, up to three rounds. Fewer layers mean fewer energy switches; on the synthetic phantom the two beams went from 39 to 28 layers with the same coverage.

The result lists for each beam the layers, spots, MU, energy range, range shifter and an estimate of the delivery time; the spot MU range and how many spots the minimum-MU rule removed or raised; the layer count before and after layer reduction; how much the Monte Carlo dose in the targets differs from the pencil beam; and the proton plan check (energies, spot MU, scan field, range shifter). With robust optimization, the **error scenarios** line gives the share of scenarios in which every constraint is met and, for each goal not met in some scenario, its worst value and the scenario. **Load dose** loads the Monte Carlo dose as Gy(RBE); **Save as RTPLAN** and **Save to library** write an RT Ion Plan (modulated scanning, absolute MU spot weights, range shifter and snout settings, spot size) and, for the library, the RTDOSE with dose type EFFECTIVE; the saved plan shows its spot map in the beam's eye view and can be recalculated, checked and evaluated for robustness like any proton plan. On the synthetic water phantom (60 Gy(RBE) target, two lateral beams) a job takes about five to six minutes with the robust and the nominal plan (correction runs at 2 million protons, final runs adjusted to about 1%).

Limitations: the pencil beam has a single Gaussian lateral profile, so the nuclear halo is folded into the core (small fields are a few percent high and large fields 1–2% low before the Monte Carlo correction, which is applied per beam, not per spot or layer); multiple scattering follows the water-equivalent depth only; robustness during optimization and in the result uses pencil-beam scenario doses plus the nominal Monte Carlo correction, not Monte Carlo per scenario (use **Robustness evaluation** on the saved plan for that); the automatic angles are a heuristic with the couch at 0°; there are no LET objectives (LETd is calculated with the final dose), no repainting and no 4D or interplay effects.

### Knowledge-based goals

When an administrator has built a knowledge-based model (Admin → **Knowledge-based models**), the panel shows **Knowledge-based (experimental)**. Choose a model and **Predict**: for every organ whose TG-263 name is in the model, the table shows the mean dose, D20% and D50% that this case should achieve, with the number of past cases each value rests on. The prediction follows the overlap volume histogram method (Wu et al., Med Phys 2009): for each fraction of the organ volume, it takes the lowest dose among past cases whose same fraction of the organ was even closer to the target. When no past case had a less favourable geometry, nothing is predicted (shown as –). Only cases with the same kind of fractionation (conventional up to 3 Gy per fraction, hypofractionated, radiosurgery from 8 Gy per fraction) and a target at least 80% as large as this case's count — a larger target scatters more dose at the same distance; when there are none, all cases are used and the organ is marked ⚠. **Add n objectives** adds the predictions as objectives with priority 3, replacing those added by an earlier prediction; your own goals stay. Predictions are the best results achieved before, not limits: check them against your protocols.

### Reading the results

- Each **suggested plan** shows whether all constraints are met, the counts of met goals, the beams (or arcs), segments (or control points) and MU, how much the Monte Carlo dose differs from CCCS in the targets (already corrected in the optimization), whether it was normalized, and the machine checks (minimum MU per segment, minimum leaf gap, leaf travel; for VMAT leaf travel and MU per degree and the estimated delivery time).
- **When a constraint cannot be met**, RT-Gaia does not relax it. The result lists the constraint, by how much it is missed and which goals pull against it, and target–organ overlaps that make two constraints contradictory. A constraint missed by less than twice the Monte Carlo statistical uncertainty is shown as **within statistical uncertainty**: it may be met with more histories.
- **Setup error ±3 mm** shows, for each goal, the worst value when the patient is shifted 3 mm left–right, anterior–posterior or superior–inferior.
- The **comparison table** lists every goal for each suggested plan and marks the best value in each row. **Download report (CSV)** saves the prescription, every goal with its value, status and margin for each column, and the MU and segments of each beam; **Print / save as PDF** opens the same report as a printable page with each plan's checks, unmet goals and setup-error results. The clinical TPS cannot read optimization goals, so use the report to rebuild them there.
- **Adjust between the trade-offs**: sliders mix the ideal fluences of the balanced solution and of each trade-off; the table gains a **navigated point** column, evaluated instantly. **Make this point a deliverable plan** runs a new job that sequences the mixed fluence and calculates it with Monte Carlo.
- **Load dose** adds a plan's dose to the Dose panel as a temporary result (DVH, gamma, goals). **Save as RTPLAN** creates an RTPLAN file (in Export records) and **Save to library** stores it in the library. The file is marked experimental: approval status UNAPPROVED, plan intent RESEARCH, a label starting with `RTG-` and a description saying it must be recalculated, reviewed and approved in the clinical TPS. RT-Gaia's dose calculation can recalculate it independently.

### Limitations

- Experimental: built-in beam models are demos that represent no real machine; there is no clinical validation of the suggested plans.
- Electron plans are forward plans only (no optimization of energy mixing or intensity) and use demo electron models. With a dual-layer MLC, a 5 mm row narrower than both neighbours cannot be shaped by the two layers in one aperture; sliding window needs two beams per direction. The machine limits of the dual-layer model (gantry 24°/s, leaves 50 mm/s, 800 MU/min) are typical published values, not a specific machine's.
- Knowledge-based predictions are only as good as the past plans in the model: use plans of one treatment site from one department.
- VMAT plans do not yet control hot spots and coverage as well as IMRT plans.
- The optimization engine (CCCS) has no electron contamination; the final dose and every judgement use Monte Carlo.

## Brachytherapy (research)

RT-Gaia reads brachytherapy RT Plans (HDR, PDR, MDR and LDR, including permanent seed implants), shows them in the
**Plans** panel and recalculates their dose. Brachytherapy dose calculation is a research tool: compare it with your
treatment planning system, do not use it for treatment.

### The plan in the Plans panel

For a brachytherapy plan the panel shows, instead of the beam table, isocenters and BEV:

- the treatment type (HDR, PDR, LDR …) and technique (intracavitary, interstitial, permanent …);
- each source with its isotope, model and air-kerma strength S_K at the reference date, and decayed to the plan date;
- the total dwell time of one fraction;
- a channel table (applicator, number of dwell positions, time, step); **Dwells** opens the dwell positions of a
  channel with their times and **Go** moves the crosshair there;
- **Show dwell positions on images** (on by default): every 2D cell shows the channel paths projected as dashed lines
  and the dwell positions within 2.5 mm of the slice as orange dots whose size follows the dwell time.

Notes from the reader (for example how the source direction or PDR pulses were interpreted) are listed under the table.
A plan that cannot be read shows the reasons.

### Recalculating the dose

**Recalculate dose** on a brachytherapy plan uses the brachytherapy engine. Choose:

- **TG-43 (dose to water)**: the AAPM TG-43U1 formalism, as in clinical planning systems. **2D line source** (default)
  orients each source along its channel; **1D point source** uses the anisotropy factor. Sources without a direction
  (seeds, single-position channels) always use 1D.
- **Monte Carlo (research)**: a model-based calculation along the lines of AAPM TG-186, with the tissues and
  densities from the CT, the source capsule and cable, and dose to medium (D_m,m, recommended by TG-186) or dose to
  water in medium (D_w,m). It needs an NVIDIA GPU and the OpenTOPAS image (cross sections come from Geant4), and is
  available for Ir-192 only.
- **Treatment date**: the source strength is decayed from its reference date to this time. Empty means the plan date
  (RTPlanDate); without dates no decay correction is made (the job says so).

The result is the dose of all fractions in Gy (a permanent implant: the dose to complete decay). It loads into the
**Dose** panel like any recalculated dose and can be compared with the TPS dose (γ, DVH, the verification report)
and saved as RTDOSE (Dose Summation Type `PLAN`). A TG-43 result has no uncertainty map; a Monte Carlo result has one.

### How the dose is calculated

TG-43 (Rivard et al., Med. Phys. 31, 633 (2004)):

  Ḋ(r, θ) = S_K · Λ · G_L(r, θ) / G_L(1 cm, 90°) · g_L(r) · F(r, θ)

with the dose-rate constant Λ, the line-source geometry function G_L, the radial dose function g_L(r) and the 2D
anisotropy function F(r, θ). g_L is interpolated linearly, held constant below the first tabulated radius and
extrapolated log-linearly beyond the last; F is interpolated bilinearly and held at the nearest table value outside
the table. Points closer than 0.5 mm to the active segment are evaluated at 0.5 mm. The dose of each dwell position is
S_K × dwell time × the dose rate per unit S_K; dwell times come from the channel's cumulative time weights
(time = weight difference ÷ Final Cumulative Time Weight × Channel Total Time). On a GPU the dose of a whole plan
takes seconds; without one the same calculation runs on the CPU.

The Monte Carlo follows photons only and scores collision kerma (secondary electrons of Ir-192 photons travel less than
1 mm in water) with a track-length estimator. Photons start uniformly in the iridium core, interact in the core, the
steel capsule and the cable, and then in the patient voxels (photoelectric absorption and Compton scattering with
Geant4 cross sections). It is normalized to the source's own air-kerma strength computed the same way in vacuum.

### Source data

The engine needs TG-43 tables for each source model. RT-Gaia includes only a **demo** source, *RT-Gaia generic HDR
Ir-192 (demo)*, whose tables were calculated with RT-Gaia's own Monte Carlo (iridium core 0.65 × 3.6 mm in a 0.9 mm
steel capsule with a steel cable; Λ = 1.109 cGy h⁻¹ U⁻¹). It is not a commercial source model. A plan whose source
has no matching table is calculated with the demo source of the same isotope and the job says so; consensus data
for commercial sources (AAPM/ESTRO, for example from the BRAPHYQS or CLRP databases) can be added by the
administrator (see the administration guide).

Measured against the AAPM/ESTRO consensus data (local copies, not distributed with RT-Gaia):

- TG-43 with the consensus tables reproduces the consensus along-and-away dose-rate tables of six HDR/PDR Ir-192
  sources within 0.5 % for r ≥ 0.5 cm (mHDR-v2: 0.16 % off-axis), and the I-125 model 6711 table within 0.1 % inside
  the range of its F table.
- The Monte Carlo of the demo source in a 50 cm water cube gives Λ within 0.1 % and g_L(r) within 0.7 % (0.25–10 cm)
  of the microSelectron-v2 consensus data; F(r, θ) agrees within 2 % between 10° and 165° (the demo source is
  similar to that source, not identical; near the tip and along the cable the geometry differs).

### Limitations

- TG-43 treats the whole patient as water and ignores applicators, shielding and the patient's finite size. The
  Monte Carlo includes tissues and the patient outline (in a 25 cm water cube it is 1 % below TG-43 at 2–4 cm and
  4 % at 4–8 cm because scatter is missing), but applicators only as far as the CT shows them; metal applicators need
  a material override on their structure.
- The Monte Carlo omits Rayleigh scattering, fluorescence and the binding effects on the Compton angle, which are
  small for Ir-192 but not for low-energy sources: it is not offered for I-125, Pd-103 or Cs-131.
- Plans whose control points have only relative positions (no 3D positions), MANUAL plans, sources whose strength is
  not an air-kerma rate (beta sources) and plans in applicator coordinates (RT Plan Geometry `TREATMENT_DEVICE`)
  are refused. Channel shields are ignored. For PDR plans the Channel Total Time is taken as one pulse and multiplied
  by the Number of Pulses. The source tip direction follows the Control Point Relative Position (increasing towards
  the tip, as Varian and Elekta write it) or, without relative positions, the first control point.
- Brachytherapy plans cannot yet be calculated on a daily image, and per-channel doses are not produced.

## BNCT (research)

**BNCT** (boron neutron capture therapy) planning is a research tool: every result is labelled *research use, not approved, not for treatment*, and results from a demo source are labelled as such. The **BNCT** button in the toolbar (shown when the case has structures) opens the panel on the right.

### How the dose is built

Transport and post-processing are separate. The transport engine calculates, once per beam, four component maps per unit of exposure (monitor unit, MU): boron dose per ppm of ¹⁰B, nitrogen dose, fast-neutron (hydrogen recoil) dose and photon dose, plus thermal, epithermal and fast fluence and their statistical uncertainties. Everything that depends on the patient's boron or on biology is applied afterwards, in seconds and without new transport:

D_w = M × [ CBE × (tissue/blood) × C_blood × D_B + RBE_N × D_N + RBE_H × D_H + w_γ × D_γ ]   (Gy-Eq)

where M is the exposure. Changing the blood boron on the day of treatment, switching the parameter set or running a sensitivity analysis only repeats this step. The decomposition holds while the actual blood boron is within about 25% of the boron used in transport (each ppm depresses the thermal flux by about 0.5%); RT-Gaia notes when it is not.

Two transport engines can be chosen:

- **Geant4 (g4bnct)**, the reference engine, when the administrator has set it up (see the administration guide). Geant4 11.4 with high-precision neutron data (G4NDL 4.7.1, JEFF-3.3 based) and thermal neutron scattering S(α,β) for hydrogen from ENDF/B-VIII.0 when the administrator has installed it (otherwise the JEFF-3.3 data shipped with Geant4, which gives about 2–3 % more thermal fluence and boron dose near the axis; the result records which one was used; the water data are used for all tissues, as in clinical systems), coupled photon transport. Boron, nitrogen and fast-neutron doses are kerma: the neutron track length in each voxel times kerma coefficients computed from the same nuclear data as the transport (¹⁰B(n,α) depositing 2.34 MeV locally — the 478 keV γ is transported as photon dose; ¹⁴N(n,p); elastic recoils and the other charged-particle reactions). The photon dose (hydrogen capture 2.2 MeV γ, beam γ, boron and chlorine capture γ) is transported. Doses are dose to the tissue itself; air voxels are 0. The CT gives the density and a Schneider composition; structures with the tissue class brain, skin, blood or mucosa get the ICRU 46 composition (adult brain, skin, blood; adult soft tissue for mucosa) because the nitrogen content cannot be read from CT. The planning blood boron is put into all tissue during transport. The source disc sits at the collimator exit (the aperture, collimator-to-skin distance before the skin entry point); the collimator and room are not modelled. A calculation uses 2 million source particles by default and takes about 15 minutes for a head.
- **Synthetic demo component maps**: analytic depth curves along the beam (thermal peak at about 2 cm, density-scaled depth, aperture edge widening with depth, inverse square from a 500 mm virtual source). It is not transport and only serves to try the workflow.

One MU is 10⁹ epithermal neutrons/cm² free in air at the aperture centre. The built-in sources are demos synthesised from published parameters, not a facility's beam: **demo-epithermal-synthetic** (10⁹ epithermal n/cm²/s, 60 MU/min) and **demo-thor-like-v1** (THOR-like: 14 cm exit, 1.69×10⁹ n/cm²/s at 2 MW, fast-neutron and γ contamination 2.8×10⁻¹³ and 1.25×10⁻¹³ Gy·cm² per epithermal neutron, current/flux 0.8; 101.4 MU/min). Both have the same spectrum and angular shape; the thermal fraction, spectral shapes and γ spectrum are assumptions. A real comparison with a facility's plans needs its source description and monitor calibration.

The Geant4 engine is checked by `scripts/validate-bnct.py`: kerma against literature, the sampled source against its description, energy conservation, kerma against direct energy deposition, a mutation test (thermal scattering off must change the thermal peak by more than 20%) and an independent second engine (OpenMC with ENDF/B-VIII.0) on a water phantom and a modified Snyder head phantom.

**Geant4 versus OpenMC.** With each code's own nuclear data, Geant4 gives 2–3 % more thermal fluence and boron and nitrogen dose near the beam axis (±1 cm, demo beam, one million source particles) than OpenMC:

| | thermal fluence | boron dose | nitrogen dose | fast-neutron dose | photon dose |
|---|---|---|---|---|---|
| Water, each code's own data | +1.8 % | +1.6 % | – | −1.8 % | −2.2 % |
| Water, same thermal scattering data | −0.4 % | −0.4 % | – | −1.9 % | −3.9 % |
| Head, each code's own data | +2.7 % | +2.4 % | +2.6 % | +1.2 % | −1.1 % |
| Head, same thermal scattering data | +0.3 % | +0.6 % | +0.5 % | +1.1 % | −3.7 % |

(Geant4/OpenMC − 1; statistical uncertainty 0.2 % for the thermal quantities and 0.8 % for fast neutrons and photons, which are compared over ±5 cm around the axis, photons from 2 cm depth on.) The thermal difference comes from the nuclear data, not from either code: the absorption cross sections of the two libraries agree within 0.2 % (¹H capture, ¹⁰B(n,α), ¹⁴N(n,p) at 0.0253 eV), but the thermal scattering law of hydrogen in water shipped with Geant4 (JEFF-3.3) has a 5.5 % larger scattering cross section at 0.0253 eV than ENDF/B-VIII.0 (54.5 b against 51.7 b per hydrogen atom), so thermal neutrons diffuse less far and stay closer to the beam axis. Running Geant4 with the ENDF/B-VIII.0 thermal scattering data — the same evaluation as OpenMC — removes the difference. The 2–3 % is therefore an estimate of the nuclear-data uncertainty of the thermal fluence and the boron and nitrogen doses. The validation accepts 4 % between the codes with their own data and 1 % with the same thermal scattering data, 4 % for fast neutrons and 5 % for photons (each plus three standard deviations). Photons are compared beyond 2 cm because OpenMC deposits the electron energy where the photon interacts, which has no build-up. Both codes produce the same neutron-capture photon energy (within 0.1 %), but Geant4 deposits 1.5–4 % less of it in the phantom; the reason is not yet known.

### Setting up a plan

- **Target and organs**: the target is evaluated as tumour. Each organ has a tissue class (tumour, mucosa, skin, brain, blood, other normal tissue), guessed from the name and ROI type, and an optional tissue/blood ratio (empty = the parameter set's default). Each structure is evaluated with its own tissue class; on the single weighted-dose map, overlapping voxels follow tumour > mucosa > skin > blood > brain > other, and body voxels outside all structures are normal tissue.
- **Beam**: the direction comes from gantry and couch angles (IEC 61217, supine head first) or from a skin entry point picked with the crosshair towards the isocentre (default: the target centre). The skin entry point used for the calculation is where the beam axis enters the body. Also set the aperture diameter and the collimator-to-skin distance. **Suggest directions** ranks candidate directions by a quick estimate — the density-scaled depth to the deepest target point and a thermal-neutron proxy in the target and organs — and flags directions where the body would reach the collimator; the final dose always comes from the engine.
- **Blood boron** is stored as samples (time, ppm, before or after irradiation, method such as ICP-AES, preparation), because methods differ by 5–10%. The effective value is the beam-weighted mean over the irradiation (constant beam intensity):
  - **Mean of pre and post samples** (default; Taipei Veterans General 2023, KURRI);
  - **single pre-irradiation sample**;
  - **linear interpolation** between samples, averaged over the irradiation window;
  - **two-compartment model** (Kiger 2001 population parameters for BPA-fructose) driven by the infusion schedule (default 200 mg/kg/h for 2 h, then 100 mg/kg/h), scaled to the measured samples. With the two-step infusion it gives about 32 ppm at 2 h and 29 ppm at 3 h, within the published human range.
  Without samples the planning blood boron (default 25 ppm) is used; it is also the boron used in transport.
- **Tumour/blood ratio**: the parameter set's default, a fixed value, or **PET T/N** (tumour/blood = T/N × the reference region's tissue/blood ratio, 1 by default, as in Taiwan). Record the T/N reference region; definitions differ between centres. A per-voxel boron distribution from PET is not used yet.
- **Parameter set** (CBE, RBE, photon weight and default tissue/blood ratios, with sources). The built-in sets are:

| Set | RBE fast / N / γ | CBE tumour / mucosa / skin / other | Default tumour/blood (mucosa, skin) | Sources |
|---|---|---|---|---|
| Taipei Veterans General 2023 (default) | 3.2 / 3.2 / 1 | 3.8 / 4.9 / 2.5 / 1.3 | 3.0 without PET (1.0, 1.5) | Wang 2023 Cancers 15:2762; Wang 2016 IJROBP 95:396; Lan 2025 J Neurooncol; Fukuda 2021 Cells 10:2883 |
| Japan NeuCure / JHN002 | 2.4 / 2.9 / 1 | 4.0 / 4.9 / 2.5 / 1.34 | 3.5 (1.0, 1.5) | Hirose 2021 Radiother Oncol 155:182; Hirose 2022 J Radiat Res 63:393; IAEA 2023 |
| Finland FiR 1 head and neck | 3.2 / 3.2 / 1 | 3.8 / 2.5 / 2.5 / 1.3 | 3.5 (2.0, 1.5) | Mälkiä 2025 Acta Oncol 64:1307; Kankaanranta 2012 IJROBP 82:e67 |
| BNL brain (BPA) | 3.2 / 3.2 / 1 | 3.8 / – / 2.5 / 1.3 | 3.5 (–, 1.5) | Coderre 1997 J Neurooncol 33:141; IAEA-TECDOC-1223 |

  CBE values are defined on the blood concentration and belong together with their tissue ratios: Japan's mucosa CBE 4.9 with mucosa/blood 1 and Finland's 2.5 with mucosa/blood 2 give nearly the same weight per ppm of blood boron. Gy-Eq from different parameter sets cannot be compared or added; the panel, the dose layers, the exported RTDOSE and the report always name the set. The BNL set has no mucosa CBE; mucosa then uses the normal-tissue value and the result says so. The photon iso-effective dose model is not available yet.
- **Prescription and limits**: a target metric (for example D80 = 20 Gy-Eq, as in the Taipei head and neck trials) and organ limits (by default mucosa max 12, skin max 11, brain max 13 Gy-Eq). With **Limits first** the exposure is the smallest allowed by the prescription and all limits (the Japanese practice is a mucosa limit only, with a passive tumour dose). An exposure can also be entered directly.

Plans are saved with the case (everyone can see them; only the owner can change them).

### Results

- **Exposure** in MU and minutes, and which prescription or limit decided it. The exposure is not inversely proportional to the blood boron: nitrogen, fast-neutron and photon doses do not depend on boron, so 10% more blood boron needs about 6–8% less exposure. Each limit's maximum is searched again over the whole organ, because the hottest point can move when the boron changes.
- **Structure table**: CBE and tissue/blood, Dmax (and its position), Dmean, D98, D80, D50, D2, the boron share of the mean weighted dose, the mean physical dose and the relative uncertainty at the maximum. The uncertainty combines the statistical uncertainty of the component maps with thermal fluence 5%, fast neutron 10%, photon 5% (IAEA 2023 dosimetry targets), blood boron measurement 5% and method 7.5% (Laakso 2001; Linko 2008), tissue ratio 15% for tumour and 10% for normal tissue, and the ¹⁴N(n,p) cross section 2.5%; the value in brackets adds 20% for CBE and RBE. Biological weighting is the largest source of uncertainty in BNCT.
- **Same-day correction**: enter the measured blood boron (and optionally another parameter set) and **Recompute**: only the post-processing runs. The **correction table** lists the exposure and time for every 1 ppm from 15 to 35 ppm. **Sensitivity** shows the prescription and limit values at the same exposure for blood boron ±10%, tumour/blood ±0.5 and the other parameter sets.
- **Load dose** adds the total weighted dose (Gy-Eq), its four weighted components, the physical dose (Gy) and the relative uncertainty (%) to the Dose panel as temporary results.
- **Export RTDOSE**: DICOM has no BNCT object, so the weighted dose is saved as RT Dose with DoseType EFFECTIVE (the physical dose as PHYSICAL). The model, parameter set, blood boron, tumour/blood ratio, source, engine and exposure are written in DerivationDescription. There is no RT Plan to reference, so the dose is written with DoseSummationType PLAN_OVERVIEW and a plan overview (label, one fraction, the CT images and, for the weighted dose, the prescription). **Print report** and **Download report (JSON)** give all assumptions, the parameter set with its sources, the exposure, the structure table, the correction table and the sensitivity.

### Limitations

- Research use only; no clinical validation. The synthetic component maps are not transport. The Geant4 engine has been compared with a second Monte Carlo code and with physics checks, not with measurements; its sources are demos.
- The boron used in transport is the planning blood boron in all tissue (the tumour's higher boron is not in the transport); the per-ppm boron map is exact only for the transport boron, and the thermal flux changes by about 0.5% per ppm.
- Tissue/blood ratios are constant during the irradiation; per-voxel boron from PET, a bi-exponential blood fit and the photon iso-effective dose are not modelled.
- Material overrides (density overrides) are not applied to the BNCT CT.

## 3D view

![The 3D cell: CT volume rendering on the server with the dose](assets/screenshots/render-3d.jpg)

The 3D cell shows a still image rendered on the server; a new image is requested after each change.

| Action | Mouse |
|---|---|
| Rotate | Left-drag |
| Move forward or back | Wheel |
| Pan | Right-drag, middle-drag or `Shift` + left-drag |
| Move the crosshair | Double-click: the crosshair moves to the first thing hit along that line (**Nothing was hit there** if nothing is). |

The bar at the bottom of the cell has **Front**, **Fit** (keep the direction, reset the distance), **Redraw** and **Export PNG** (a high-resolution image with the current camera, layers and crop). The first time many structures are shown, **Building 3D models n / m…** reports progress.

The 3D image contains the visible images (volume rendering), visible structures (semi-transparent surfaces) and visible dose (high doses stand out). For 4D data it follows the current frame.

Click **3D** in the task bar to open the **3D render** panel:

- **Volume rendering** or **MIP**. In volume rendering mode, **mapper** chooses **Auto (GPU first)**, **GPU** or **CPU** on the server (not on your computer). MIP shows only the primary image group, without dose.
- **Preset**: **CT-Bone**, **CT-Soft-Tissue**, **CT-Muscle**, **CT-Air / Lung**, **CT-Cardiac** or **MR-Default**, and **Shift** to move the whole transfer function along the value axis.
- The transfer function editor: drag control points; double-click empty space to add one; select and press `Delete` to remove it; double-click a color stop to change its color.
- **Lighting**: **Ambient**, **Diffuse**, **Specular**. In MIP mode, window presets and WL / WW replace these.
- **Crop** limits rendering to a box; **Show box in 2D** draws it on the 2D planes. Set the range per axis or use **Full**, **Half height**, **Half width** or **Center ⅛**. While the panel is open, drag the corners or edges of the orange box on the 2D planes with the **Crosshair** tool. **Cropped** appears in the 3D cell when a crop is active.
- **Camera follows crosshair** moves the 3D focus to the crosshair. **Camera** shows the azimuth and elevation; **Front** resets the view.

## 4D and dynamic images

### The time bar

![4DCT in a coronal view with the tumor contour of the current phase, and the time bar with playback controls and the time curve](assets/screenshots/timebar-4d.jpg)

Cases with a time axis (4DCT or 4D-MR phases, DCE time points) or a parameter axis (multi-echo TE, diffusion b-values) show a time bar at the bottom:

- buttons to go to the start of the playback range, previous, **Play** / **Pause**, next and the end of the range, plus a slider;
- the current frame, for example "Phase 40% (5/10)", an amplitude bin, or a time point with its time in seconds; multi-echo and diffusion frames show their TE or b-value;
- the frame rate (1–20 fps), **Loop** and **Range** (play only between two frames);
- a time curve of the value at the pointer (or at the crosshair); click a point to go to that frame.

Playback stays sharp when every frame fits in memory at full resolution; otherwise only the frame you stop on is shown at full resolution, and the bar says how many frames are loaded.

### Per-cell phase and side-by-side frames

The menu in each cell's corner chooses **Follow the timeline** or **Lock to** a frame. A locked cell shows that frame's image, structures and readout, does not move during playback, and the brush draws on that frame. **Side-by-side** in the time bar shows two cells, the left locked to the current frame and the right half a cycle away.

### Composing, expanding and splitting

- **Expand to 3D** turns each frame into a separate image in the **Data** panel, with its own visibility, opacity and window (up to 100 frames). Structures follow the image marked **Active**. **Collapse to 4D** returns to the time axis.
- **Split into images** turns the time axis back into the original separate images. This is not possible while structures exist on individual frames only.
- **Compose 4D** in a **Data** panel group header builds a time axis from images opened separately. Tick the images and put them in playback order, name the frames, choose **Phase (loops; e.g. 4DCT breathing phases)** or **Time (by acquisition time; e.g. DCE)**, optionally tick **Resample images with a different grid onto the first image's grid**, and click **Compose (n frames)**. Structures and measurements are kept.
- When phases were excluded because of a missing or shifted slice, the time bar offers **Resample and include** (interpolate them onto the first frame's grid) and **Exclude again**.

### Contouring on 4D images

- A structure from an RTSTRUCT drawn on one phase is shown only on that frame and marked **Only in …** (for example "Only in 50%").
- A structure you create on a 4D image belongs to the current frame (or to the locked frame of the cell you draw in). An exported RTSTRUCT references that frame's images.
- The ROI editing panel's phase row shows on how many frames the structure exists. **Copy this frame to other phases** fills the frames that do not have it yet; tick **Replace existing** to overwrite frames that already have it.
- **Phase structures…** in the time bar can **Merge into one temporal structure** (for example GTV_c00 … GTV_c90 become one structure that follows the phase; the originals stay unchanged) and **Create ITV** (the union over the frames you choose).
- The brush has no effect on a frame where the structure does not exist; RT-Gaia tells you to switch to a phase that has it or to copy the frame first.

## Measurements

Open **Measure** in the task bar. The measurement tools appear in the task bar, and the **Measure** panel opens on the right.

| Tool | Key | How to draw |
|---|---|---|
| **Distance** | `D` | Press at the first point and drag to the second. |
| **Area** | `A` | Click point by point; finish by double-clicking, clicking the first point or pressing `Enter`. |
| **Volume ROI** | `R` | Drag a rectangle; the depth defaults to the shorter side and can be changed in the table. |
| **Marker** | `P` | Click. |
| **Angle** | `G` | Click three points; the second is the vertex. |
| **Cobb angle** | `O` | Draw two lines, two clicks each. Drawing direction does not matter; angles over 90° are measured correctly. |
| **Curve length** | `L` | Click point by point; finish by double-clicking, clicking the last point again or pressing `Enter`. |

`Esc` cancels a measurement in progress. Measurements need a visible image: they are tied to the coordinates of the **Active** image and follow its registration. They are saved to the server and can be undone.

The panel (**Measurements (n)**) contains:

- the table: name (double-click to rename), value, **Image value (mean ± sd)** for areas, volume ROIs and markers, **Depth** for volume ROIs, a visibility checkbox, ✎ to edit vertices and a delete button;
- **Copy CSV** (copies the table with value statistics and LPS coordinates) and **Put in cell**;
- **Show areas on other planes faded**: areas are shown faded on parallel planes at other depths; on oblique planes only their intersection line is shown, and they can be edited only on their own plane;
- **Template**: the built-in templates **RECIST target lesion (long and short axis)**, **Scoliosis (major and minor curve Cobb angles)** and **HU sampling (lesion, normal tissue)** guide you step by step: **Start** switches the tool and names each measurement; **Skip** and **Stop** control the sequence. **Manage templates** lets you create your own (up to 20 steps) or copy a built-in one; your templates follow your account.

To edit a finished measurement, click ✎ in its row (vertices can then be dragged with any tool) or drag its handles with the **Crosshair** tool. The vertex list allows exact coordinates, deleting points and inserting a point. **Finish editing vertices** (or `Esc`) stores the change as one undo step; **Revert** restores the shape. Select a measurement and press `Delete` to remove it.

Landmark pairs for registration QA are recorded in the **Registration** task (see [Adjusting a registration](#adjusting-a-registration)).

## Review, approval and export

### Structure status

| Status | Meaning |
|---|---|
| **AI generated** | Produced by a plugin (for example auto-contouring) and not edited yet. |
| **Under review** | Imported from an RTSTRUCT, newly created, copied or reopened. |
| **Edited** | Changed since. |
| **Approved** | Signed off. Read-only for everyone until an approver reopens it. |
| **Rejected** | Sent back; it can still be edited. |

### Approving, rejecting and reopening

Open **Review** in the task bar (Approver role required for the actions):

1. Optionally filter by **Structure set**.
2. Tick structures, or tick a status group to select all of its structures.
3. Optionally add a **Note** (recorded in the approval event).
4. Click **Approve n**, **Reject n** or **Reopen n**. Each button acts only on selected structures for which the action makes sense.

**Version** under a structure lists its version history (who, when, what kind of change); **Revert to this** creates a new version from an older one without deleting history (reopen an approved structure first). **Approval events** lists the latest status changes. Events record the user, time, old and new status, note, the rendering tier and whether the action was taken on a phone or tablet.

RT-Gaia does not prevent approvers from approving structures they drew themselves; follow your institution's policy. Unsaved plugin results cannot be approved; save them to your work set first.

### Exporting an RTSTRUCT

![The Export RTSTRUCT panel with the approved structure selected, purpose, anonymization, the Varian Eclipse profile and the finished job with its download link](assets/screenshots/export-panel.jpg)

Open **Export** in the task bar. The **Export RTSTRUCT** panel creates a DICOM RTSTRUCT from the structures you select; contours are extracted from the structures on the acquisition slices of the target image.

1. **Select structures.** The initial selection is your own work set if you have one, otherwise the approved structures, otherwise everything. Adjust it with **Approved only**, **Mine only**, **Select all**, **Clear**, **Only one set:** or the checkboxes. Structures with zero volume are marked **empty**; if exported, they become ROIs without contours.
2. **Target image (FoR)** (when the case has several image groups). An RTSTRUCT belongs to one image set; selected structures from other groups are skipped and listed.
3. **Purpose**: **Download file** (it can be sent to a node afterwards) or **Save to library** (it becomes a new, read-only imported structure set under the image; your work set is unchanged; always with the patient identity).
4. **Anonymize (replace patient identity with a pseudonym)**, for downloads, is ticked by default: patient name and ID are replaced by a pseudonym (PHANTOM^RTGAIA) and birth date and sex are left empty. The file still references the original study, series and image UIDs, so this is not full de-identification. Untick it when the file must attach to the right patient in a TPS; RT-Gaia then warns that the file contains patient identifiers.
5. **TPS profile**: **Varian Eclipse** (the default) adapts ROI names (printable ASCII, up to 16 characters, unique regardless of case; the original name is kept in the ROI description), ROI types (exactly one EXTERNAL) and the label and descriptions to that system's import restrictions. **Generic (UTF-8, names not truncated)** keeps names as they are. Every change is listed in the result. Verify the import in your own TPS.
6. Optionally fill in **DICOM tags (optional; empty uses the default)**: structure set label, name and description, series description and number, operator, referring physician, institution, station, study description, accession number and, when not anonymizing, patient identity fields.
7. Check the one-line summary and click **Generate and download** or **Generate and save to library**.

If unapproved structures are selected, RT-Gaia warns that you are exporting a draft, and the structure set label gets " DRAFT" appended when it fits (the description always notes it). The default label is a shortened plugin name and the date when all structures come from one plugin, the work-set name when they come from one work set, or "RTGAIA" with the date.

When the job is done: **⤓ Download**, the list of skipped structures and profile adjustments, and **Send to node** to send the file with C-STORE to a configured PACS or TPS.

### Export log

Every RTSTRUCT download, save to library and send to a node is logged, successful or not. The **Export** panel shows the log for the current case (**Export log (this case)**); **Export log** in the brand menu shows all of them, filtered by **Exported by**, **Kind** and **Status**. From the log you can download the file produced at the time again, or **Resend** it to a node.

### Trash and Archive

- **Trash** (brand menu) lists deleted structures (yours, or all for administrators) with the days remaining. **Restore** returns a structure to its original set; **Purge** deletes it permanently. Items are purged automatically after 14 days by default. Administrators also see DICOM data removed from the library here.
- **Archive** (administrators only) keeps approved structures that were deleted. They are never purged automatically; administrators can add a note, restore them to the original case as approved, or delete them permanently.

## Plugins

Plugins are separate services that an administrator registers, for example an nnU-Net auto-contouring service. They are available on computers and tablets.

### Running a plugin

1. Open a case and click **Plugins** in the task bar. The menu lists the plugins you may use; plugins you cannot use are disabled with the reason (for example the required role).
2. Choose a plugin. Its panel opens in the right sidebar (a plugin counts as a task, so it replaces the open task).
3. Fill in the parameters and click **Run**. The panel shows the progress (queued, running with percentage, done or failed). Unless the plugin's own panel lets you choose, it works on the primary image.

Some plugins use model weights that are licensed for non-commercial research use only; your administrator can tell you the terms of the plugins installed.

### Reviewing plugin results

Results go into **Plugin results (unsaved)** in the **Data** panel:

- they are visible only to you and can be edited like your own structures;
- **Save** moves them into your work set, where they are versioned, visible to everyone and can be approved;
- **Discard** deletes them;
- they are destroyed automatically 30 minutes after you leave the case, and RT-Gaia asks for confirmation if you leave the viewer with unsaved results.

When a plugin is updated while you work, the **Plugins** button shows a dot; reload the page to use the new version.

### DICOM node services

Under **DICOM nodes (send and wait for results)** the **Plugins** menu lists DICOM nodes configured for sending. Choosing one sends the case's images to that node with C-STORE and waits for RT objects of the same study to come back (for example from an external contouring system). You are notified when they arrive; they are stored in the library. To use them, open **Library…**, tick them together with the images and open the case again.

## Agents

An agent is a language model that works in the viewer through the same actions the interface offers. Press **Agent** in the toolbar, choose an agent (an administrator sets them up), paste a patient summary, and press **Start**: the agent lists the ROIs the plan needs, finds each one on the scan and contours it with the nnInteractive plugin, checks every structure with numbers (volume against the usual range, overlap with other structures), and hands over a review table. It waits for you to check its list first, and targets always stop for physician confirmation. Touching the image pauses it; **Take over** hands the viewer to you. What an agent did is always marked: structures it drew carry an **AI** badge in the structure list (**AI-edited** on a structure of yours that it changed), and they go through the usual review. To take a whole run back, open it under **Earlier runs** and press **Undo what the agent did in this run**.

You can also chat with an agent. To let an agent contour a case on its own (Autopilot), connect an external agent (Claude Code, Codex, Gemini CLI…) through MCP with a key from the account menu (**Agent keys**); its run shows up under **Earlier runs**, where you can follow, pause, stop and undo it. See [Agents](agent.md) for the whole workflow.

## Phones and tablets

### Which layout is used

Open the same address in Chrome on the phone or tablet. RT-Gaia picks a layout automatically:

| Device | Layout |
|---|---|
| Touch screen narrower than 768 px, or with a short side under 600 px (also a phone held sideways) | Phone |
| Other touch screens | Tablet: the desktop layout with larger controls and touch gestures |
| Mouse, window narrower than 600 px | Phone |
| Mouse, other windows | Desktop |

On touch devices, the brand menu has a **Layout** section: **Desktop layout** forces the desktop layout on this device; **Phone layout** or **Tablet layout** returns to the automatic choice. The setting is stored in this browser only.

### What is available

| Feature | Phone | Tablet |
|---|---|---|
| Images, structures, dose, isodose lines, readout, 4D playback | Yes | Yes |
| ROI editing (all tools, region growing, post-processing, create, rename, copy, merge, copy to phases) | Yes | Yes |
| Review (approve, reject, reopen) | Yes | Yes |
| DVH and plan display | Yes | Yes |
| 3D view | Yes, without the 3D settings panel | Yes |
| Library: search, browse, open | Yes | Yes |
| Measurement, registration, export, dose operations, Plugins, MPR, 3D settings, layouts | No | Yes |
| Import, administration pages | No | Yes |

### Phone library page

Search as usual; **Filters…** shows the other filters. Tap a patient, then **Open** on a study row. If the study already has a case, that case opens; otherwise RT-Gaia picks the primary image automatically (the image with the most RT objects; CT before MR before PET; a single image before a 4D group) and brings in its structures, doses, registrations and plans, following the same rules as ticking it on a computer. **To open (n series)** at the bottom shows the selection if you want to adjust it.

### Phone viewer

<img src="assets/screenshots/phone-viewer.jpg" alt="The phone layout: the view switch, an axial image with dose and structures, and the bottom tab bar" width="320" />

- The phone shows one image. **Ax**, **Cor**, **Sag** and **3D** above it switch the view; next to them are the touch buttons (**W/L**, and **Done** / **Cancel** while drawing a lasso).
- The tabs at the bottom open a drawer: **Data**, **ROI**, **Review**, **DVH** (with dose), **Plans** (with a plan) and **More**. **Hide ▾** closes the drawer but keeps the task open (for example to draw); **Close** ends the task.
- In the **ROI** drawer, choose the structure under **Editing**. While ROI editing is open, a tool row under the image holds the tools, a brush radius slider, **Undo** and **Redo**.
- **More** contains the case controls, view switches such as **Reference lines**, **User guide (including phone use)** and a list of features to use on a computer or tablet.
- The time bar on a phone shows only the playback buttons, the slider, the current frame and the speed; ranges, the time curve and the expand and side-by-side actions need a computer or tablet.
- Approvals made on a phone are recorded with "on a phone" in the approval events.

### Touch gestures

| Gesture | No drawing tool selected | Drawing tool selected | **W/L** on |
|---|---|---|---|
| One-finger drag | Change slice | Draw with the tool | Window (left–right) and level (up–down) |
| Tap | Readout at that point | Tool click (for example a lasso point) | Readout |
| Double-tap | – | Finish (closes a lasso) | – |
| Long-press | Readout and move the crosshair there | – (a still finger paints a dot) | Readout and move the crosshair |
| Two fingers | Pinch to zoom, drag to pan | Same; no need to switch tools | Same |

### Drawing with a finger or stylus

- With the **Brush**, **Eraser**, **Threshold brush** or **Lasso** selected, a one-finger drag draws. A magnifier in the corner of the cell shows what is under your finger.
- For the lasso, tap point by point and close it by tapping the first point, double-tapping or tapping **Done**; **Cancel** discards it. On tablets the same buttons finish area, curve, angle and Cobb measurements.
- Once you use a stylus, fingers stop drawing: the stylus draws, fingers move the image, and a palm resting on the screen is ignored. Tap **Finger draws** to draw with a finger again.
- Long-press any button to see its description.

### Adding RT-Gaia to the home screen

In Chrome, use "Add to Home screen" in the browser menu. The icon opens RT-Gaia at the library page. When RT-Gaia is served over HTTPS, Chrome can install it as an app that opens in its own window; over plain HTTP the icon is a shortcut that opens in the browser. RT-Gaia has no offline mode and sends no notifications.

## Settings, help and shortcuts

### Language

Choose **中文** (Traditional Chinese) or **English** under **Language** in the brand menu, or on the sign-in page. Until you choose, the interface follows your browser's language (Chinese or English; any other language gets English); you can also add `?lang=zh-TW` or `?lang=en` to the address. DICOM content such as patient data, structure names and descriptions is never translated.

### Preferences that follow you

When the installation has accounts, these preferences are saved with your account and apply on any computer: language, layout and cell contents, sidebar widths and collapsed state, panel arrangement, interface density, 3D transfer function, custom W/L presets, your isodose default, measurement templates, download compression and whether you have seen the feature tour. Without accounts they are stored in the browser only. The isodose legend's open or closed state and the **Desktop layout** override are always stored in the browser only.

### Keyboard shortcuts

Tool keys work anywhere in the viewer except in text fields.

| Key | Action |
|---|---|
| `C` | **Crosshair** tool |
| `B`, `E`, `T`, `S` | **Brush**, **Eraser**, **Threshold brush**, **Lasso** |
| `D`, `A`, `R`, `P` | **Distance**, **Area**, **Volume ROI**, **Marker** |
| `G`, `O`, `L` | **Angle**, **Cobb angle**, **Curve length** |
| `Ctrl+Z` | Undo |
| `Ctrl+Y` or `Ctrl+Shift+Z` | Redo |
| `?` or `F1` | Show or hide the keyboard and mouse help |
| `↑` / `↓` | Previous / next slice (in the focused cell) |
| `PageUp` / `PageDown` | Jump 10 slices |
| `Home` / `End` | First / last slice |
| `Enter` | Finish an area or curve; close a lasso |
| `Esc` | Cancel the drawing in progress, deselect a measurement, finish vertex editing, close dialogs and menus |
| `Delete` or `Backspace` | Delete the selected measurement |
| `←` / `→` on a sidebar edge | Resize the sidebar (`Shift` for bigger steps; `Enter` resets) |
| `↑` / `↓` / `Home` / `End` in menus | Move within the menu (`Esc` closes it) |
| `←` / `→`, `Space` in the BEV | Previous / next control point, play or pause |

### Mouse in 2D cells

| Gesture | Action |
|---|---|
| Left-drag | Active tool (with the **Crosshair** tool: drag handles) |
| `Shift` + left-click or drag | Active tool (with the **Crosshair** tool: move the crosshair) |
| `Ctrl` + left-drag | Pan |
| Middle-drag | Pan |
| Right-drag | Window / level of the **Active** image |
| Wheel | Change slice |
| `Ctrl` + wheel | Zoom around the pointer |
| Double-click | Finish an area or curve |
| Slice bar on the right edge | Drag or click to change slices quickly; the wheel works over it too |

For the 3D cell, see [3D view](#3d-view).

## Troubleshooting

**The viewer keeps showing "Loading the CPU reslice kernel (WASM)…" or reports that it could not be loaded.**
Use a current version of Chrome or Edge with WebAssembly enabled. If it still fails, ask your administrator to check that the server delivers the viewer's WebAssembly file correctly.

**A series cannot be ticked and shows Cannot decode.**
Its compression format has no decoder in this installation. In a standard installation, JPEG baseline, JPEG 2000 and RLE images open normally, while JPEG Lossless and JPEG-LS do not. The files remain in the library: you can download or send them, or ask the sender for uncompressed images.

**A secondary image is in the wrong place, or its group shows No registration.**
No usable registration connects it to the primary image, or a deformable REG was selected (only rigid registrations are applied). Tick the right REG in the library and open again, or adjust the registration with the **Registration** task. Check whether **Apply registration** is ticked.

**Structures or a dose are missing after opening.**
Read the warnings at the top of the viewer. Structure sets and doses are loaded only when an image in their Frame of Reference is part of the selection. In large structure sets only the first 8 structures are shown at first; use **Show all**.

**I cannot draw on a structure.**
The header shows the reason after **Read-only:**. Imported sets and other users' sets are read-only (use **Merge into mine**); approved structures must be reopened by an approver; on a 4D image the structure may not exist on the current frame. Drawing also requires the Contourer role.

**The save status shows "n not saved".**
Use **Send again** in the notice at the bottom. If it keeps failing, check your network connection; **Discard, use server version** throws away only the unsaved edits of that structure.

**The dose is labeled "(relative)" and there is no DVH.**
The RTDOSE's DoseUnits is not Gy. RT-Gaia shows it as relative values and does not compute Gy statistics.

**A DVH row is marked outside.**
Part of the structure lies outside the dose grid. The curve is a lower bound and the whole-structure statistics are not shown.

**The 3D view is slow the first time.**
3D images are rendered on the server, and the structure surfaces are built the first time they are shown (**Building 3D models n / m…**). Later views are faster. Hide structures you do not need.

**The browser becomes slow or runs out of memory.**
Hide what you do not need and click **Unload hidden (n)**, use **Close case** when you are done, and open fewer image series at once (**Estimated voxels ≈** on the library page shows the expected size). **Diagnostics ▾** shows technical information such as memory use; include it when you report a problem.

**The address starts with http:// and the browser says "Not secure".**
RT-Gaia works over plain HTTP, but passwords and patient data then travel unencrypted, and on phones "Add to Home screen" creates only a shortcut. Ask your administrator to serve RT-Gaia over HTTPS.

**My account is locked.**
After repeated failed sign-ins the account is locked for a while (15 minutes by default). Wait, or ask an administrator to unlock it or reset your password.

**A banner says storage is almost full.**
The server's storage is above the warning threshold. RT-Gaia never deletes data automatically; tell your administrator.

**My plugin results disappeared.**
Unsaved plugin results are destroyed 30 minutes after you leave the case. Click **Save** on the **Plugin results (unsaved)** set to keep them.

**Plugins shows a dot or "Plugin updated — reload the page".**
A plugin was updated on the server. Reload the page to use the new version.
