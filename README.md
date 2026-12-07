# Smart Objects for GIMP 3.2

A Photoshop-style **Smart Object** workflow plugin for **GIMP 3.2+**, built on top of GIMP's native `LinkLayer`, persistent XCF parasites, and an automatic background sync watcher.

Keep your moves, scales, and rotations non-destructive, edit nested layer structures in a separate tab, and carry portable embedded contents inside your `.xcf` files.

It also includes a **Filter Mask**: one Photoshop-style paintable mask shared by every non-destructive filter you add to a layer (white = filtered, black = original), with no patches to GIMP itself.

---

# Demo:


https://github.com/user-attachments/assets/0665278a-a7e9-4298-8ee5-a417611de2d5

---

## Requirements

- **GIMP 3.2 or newer** (requires `Gimp.LinkLayer`, which is not available in GIMP 3.0).
- Python 3 (included with standard GIMP 3.2 installations).
- **Only for Filter Mask:** the two GEGL operations `hexsian:smart-fx-begin` and `hexsian:smart-fx-end` (`smart-fx-begin.so`, `smart-fx-end.so`, built from `gegl-ops/`, see Installation). Smart Objects work without them.

---

## Features & Menu Commands

All user commands are available under **`Layer > Smart Object`** and in the **Layers dock right-click menu (`Smart Object`)**:

| Command | Description |
| :--- | :--- |
| **Convert to Smart Object** | Moves the selected layer(s) into a separate `.xcf` file and embeds it inside the parent `.xcf` as a persistent parasite (Embedded mode: the parasite is the single source of truth). |
| **Convert to Linked Smart Object** | Moves the selected layer(s) into an external `.xcf` file and links to it (Linked mode: the disk file is the live source, with a portable backup copy embedded in the `.xcf`). |
| **Edit Contents** | Opens the Smart Object's contents file in a new tab. Save (`Ctrl+S`) to update the parent image automatically. |
| **Replace Contents...** | Points the selected Smart Object to another `.xcf` or image file (`.png`, `.jpg`, `.svg`, etc.) and switches it to Linked mode. |
| **Relink to File...** | Points the selected Smart Object to another file on disk while **keeping its current mode** (Embedded stays Embedded, Linked stays Linked). |
| **Make Unique** | Detaches a shared Smart Object instance into its own independent contents file so edits no longer affect other layers sharing the original file. |
| **Export Contents...** | Exports the Smart Object's internal file to a chosen location on disk. |
| **Embed Linked Data** | Switches a Linked Smart Object to Embedded mode. |
| **Unembed (Convert to Linked)** | Extracts contents to disk if missing and switches an Embedded Smart Object back to Linked mode, while keeping the portable-copy parasite inside the `.xcf`. |
| **New Smart Object via Copy** | Creates an independent duplicate with its own contents file and parasite while preserving non-destructive transforms, masks, and layer effects (edits do not affect the original). |
| **Convert to Layers (Unpack)** | Unpacks the Smart Object's internal layers back into a `GroupLayer` in the current image without flattening them (restores from parasite first if needed). |
| **Save & Sync Smart Objects** | Immediately syncs all Smart Objects from disk into portable-copy parasites and saves the `.xcf`. |
| **Smart Object Info** | Displays a summary of all Smart Objects in the current image (`LINKED` / `EMBEDDED`, file status `OK` / `MISSING`). |
| **Cleanup Unused Files** | Prompts for confirmation and moves orphaned files in the smart objects folder (not referenced by any open image) to Trash. |

### Filter Mask commands

Under **`Layer > Smart Object > Filter Mask`** (and the same submenu in the Layers dock):

| Command | Description |
| :--- | :--- |
| **Add Filter Mask** | Adds *Smart Filter Begin* and *Smart Filter End* to the selected layer plus a **disabled** layer mask to paint on. Every filter you add afterwards between them is limited by that one mask. White = filtered, black = original. Works on normal layers and on Smart Objects (link layers). Not available on layer groups. |
| **Sync Filter Mask** | Re-exports the mask now and puts *End* back on top. Normally automatic; use it if the picture did not follow the mask. |
| **Remove Filter Mask** | Removes the mask and the Begin/End filters; the filters in between stay on the layer. |

Typical use: choose **Add Filter Mask**, add filters (Gaussian Blur, Curves, ...) from the normal **Filters** menu, then select the layer mask and paint with a brush. The result follows the brush in near real time.

> **Tip:** To flatten a Smart Object into a regular pixel layer, use GIMP's built-in **`Layer > Rasterize`**.

---

## Architecture & How It Works

### 1. Layer & Parasite Data Model
Each Smart Object is a native `Gimp.LinkLayer` (preserving non-destructive transforms, blend mode, opacity, visibility, layer masks, and NDE filters) augmented with two `PERSISTENT` XCF parasites:

- **`gimp-smart-obj-src` (Payload):** Stores the contents file compressed and encoded as **Base64-wrapped zlib** (`base64-zlib`).
  - *Why Base64?* GIMP's PyGI parasite binding cannot pass raw bytes `>= 0x80` (`"N not in range -128 to 127"`), so the compressed stream is Base64-encoded into pure ASCII.
  - *Backward compatibility:* Extraction automatically falls back to raw zlib if reading a parasite written by an earlier raw build.
- **`gimp-smart-obj-meta` (Metadata):** Stores compact UTF-8 JSON containing `name`, `created`, `bounds`, `mode` (`"embedded"` or `"linked"`), `sha256`, `src_encoding`, `disk_mtime_ns`, and `updated` timestamp (with legacy Base64-JSON read fallback).

### 2. Compression, Encoding & Atomic I/O
- **Single-Pass Streaming Encode (`_encode_disk_file`):** Reads the contents file in **1 MB chunks**, simultaneously computing its **SHA-256** digest and compressing with **zlib (compression level 6)** before Base64-encoding and recording `st_mtime_ns`.
- **Atomic Extraction (`_decompress_to_file`):** Decompresses the zlib stream into a temporary file (`.smart-object-tmp-*`) inside the target directory, verifies stream integrity (`eof` reached with no `unused_data`), and atomically swaps it into place via `os.replace()`. Truncated payloads or I/O failures never leave partial files on disk.
- **Shared-Instance Optimization:** When multiple `LinkLayer` instances point to the same contents file, the payload is read, hashed, and compressed once and attached to all out-of-sync layers.

### 3. Storage & Cross-Machine Portability
- **Storage Locations:**
  - Saved images store contents in `<image name> smart objects/` alongside the `.xcf`.
  - Unsaved images fall back to `<Gimp config directory>/gimp-smart-objects/`.
  - Single-layer conversions preserve the original layer's **Blend Mode**, **Opacity**, and **Visibility** on the outer `LinkLayer`.
- **Cross-OS Path Resolution:** Path basenames are parsed across both POSIX (`/`) and Windows (`\`) separators. Foreign drive paths (e.g., `C:\...` on Linux/macOS) or unwritable paths automatically fall back to the local `smart objects` folder.
- **Restore Behavior on Open (`restore`):**
  - **Embedded mode:** The persistent parasite is the single source of truth. If the original file is missing or moved to another machine, it is extracted atomically and relinked. If a local file on disk has a newer `st_mtime_ns` than `disk_mtime_ns` and differs from the stored `sha256`, disk edits are preserved and re-embedded into the parasite.
  - **Linked mode:** The file on disk is the live source, while the parasite keeps a portable backup copy. If missing at the original path, the plugin checks the local `smart objects` folder for a relocated file of the same name before falling back to extracting from the embedded copy. Duplicate path collisions across layers in the same restore pass are prevented via `used_paths` tracking.
  - If contents cannot be located in either location, GIMP prompts you to use **`Relink to File...`**.

### 4. Background Sync Watcher (`smart-object-watcher`)
- Registered as a `Gimp.PDBProcType.PERSISTENT` extension (`smart-object-watcher`) that starts automatically with GIMP.
- **Auto-Restore:** Tracks open image IDs (`seen_images`) and triggers `restore()` automatically whenever a new image is opened.
- **Debounced File Watching:** Groups Smart Objects by normalized file path and monitors `(st_mtime_ns, st_size)` signatures. When a file changes on disk, the watcher waits one polling tick (`pending_sigs` debounce) for the write to stabilize before re-encoding and updating in-memory parasites.
- **Adaptive Polling:** Polls every **1 second** while active or debouncing, and backs off to **3 seconds** after 5 consecutive idle ticks.

### 5. Filter Mask (how it works)

GIMP has no filter mask for non-destructive filters, and GIMP's own code is not touched. The plugin does it with two small GEGL operations and a Python watcher:

```text
layer  ->  Smart FX Begin  ->  (your filters)  ->  Smart FX End (+ mask file)  ->  result
```

- **Begin** keeps a copy of the unfiltered pixels in memory (keyed by a per-layer tag).
- **End** receives the filtered pixels and outputs `original + (filtered - original) * mask`. Because it sits after all filters, one mask controls all of them, and each filter stays editable.
- **The mask** is the layer's own layer mask, kept **disabled** so GIMP does not apply it; it is only a paint surface. Painting on it works with every normal tool.
- **Mask file:** End cannot read a GIMP layer mask directly, so the watcher exports it to a small raw file in the cache folder (`gimp-smart-filter-mask/<tag>.hxm`, same on Linux, Windows and macOS): a 40-byte header (size, layer size, generation counter, changed rectangle) followed by 8-bit grey pixels. End watches the file and re-renders **only the changed rectangle**.
- **Watcher:** the same persistent `smart-object-watcher` that syncs Smart Objects also follows masked layers. It ticks every 25 ms while a mask is being painted and every 400 ms otherwise.
  - It finds the changed area by comparing small windows or bands of the mask against its copy in RAM, so a stroke costs a few milliseconds even on large images. The window size adapts to measured read speed (about 40 ms budget per tick), and a whole-mask check runs now and then as a safety net.
  - At rest it only polls one band at a time, to leave GIMP's main thread free.
  - Layers resized or transformed re-export the whole mask with the new geometry.
- **Filter order:** GIMP offers no way to reorder filters from a plugin, so *End* is re-created and appended when it is no longer last. This only happens when you select the mask, run **Sync**, or when a layer is first seen, never in the background, so open filter dialogs are not closed.
- **Undo / redo:** the mask reads are guarded (GIMP kills a plugin that reads a drawable removed by Ctrl+Z or an Undo History jump). A leftover *End* after undoing to the base state is removed automatically. The optional **guard plugin** restarts the watcher if GIMP kills it.
- **Save / reopen:** the mask lives in the `.xcf` as the layer mask and the Begin/End filters are saved with the layer; the `.hxm` file is rebuilt on open. Unused mask files older than 30 days are pruned.

---

## Installation

**Quick install (offline, from this repository):**

```bash
./install.sh              # Linux / macOS: install or update
./install.sh --uninstall  # remove plug-ins and GEGL modules
```

```powershell
install.bat               # Windows: double-click, or run in a terminal (calls install.ps1 and bypasses the script policy)
install.bat -Uninstall
.\install.ps1             # same, directly in PowerShell
.\install.ps1 -Uninstall
```

The installers find the GIMP 3.x plug-in folders (native, Flatpak, Snap, macOS, Windows), copy `smart-objects/` and `smart-filter-mask-guard/` there, make the scripts executable, and install the GEGL modules from `gegl-ops/` (prebuilt `.so` / `.dll` if present; on Linux/macOS they are built with `meson` when it is available). Restart GIMP afterwards. The manual steps below do the same by hand.

**Manual install:**

GIMP 3.x requires each plugin to live inside a folder with the **same name** as the `.py` file.

1. Locate your GIMP 3 user `plug-ins` folder:
   - **Linux:** `~/.config/GIMP/3.2/plug-ins/` (or `~/.var/app/org.gimp.GIMP/config/GIMP/3.2/plug-ins/` for Flatpak)
   - **macOS:** `~/Library/Application Support/GIMP/3.2/plug-ins/`
   - **Windows:** `%APPDATA%\GIMP\3.2\plug-ins\`
2. Create a folder named `smart-objects` and place `smart-objects.py` inside it:
   ```text
   plug-ins/
   └── smart-objects/
       └── smart-objects.py
   ```
3. *(Linux / macOS only)* Make the script executable:
   ```bash
   chmod +x ~/.config/GIMP/3.2/plug-ins/smart-objects/smart-objects.py
   ```
4. *(Optional, for Filter Mask)* Build and install the GEGL operations from `gegl-ops/` (`meson.build` included) and copy `smart-fx-begin.so` and `smart-fx-end.so` into GIMP's GEGL plug-in folder (for example `~/.local/share/gegl-0.4/plug-ins/`, macOS: `~/Library/Application Support/gegl-0.4/plug-ins/`, Windows: `%LOCALAPPDATA%\gegl-0.4\plug-ins\`; or just run the installer). Rebuild them when you update; End and Begin must come from the same build.
5. *(Optional)* Install the **guard plugin**: put `smart-filter-mask-guard/smart-filter-mask-guard.py` in its own folder under `plug-ins/` (same name rule, executable on Linux/macOS). It restarts the watcher if GIMP kills it after an Undo History jump; GIMP then shows a harmless "returned no return values" message.
6. Remove any old standalone `smart-filter-mask/` plugin folder, or both would register the same commands.
7. **Restart GIMP** so the plugin and its background watcher (`smart-object-watcher`) are registered and started.

Translations (Vietnamese, German) are loaded from the `locale/` folder next to `smart-objects.py`.

---

## Notes & Known Limitations (Stock GIMP 3.2)

- **Wait a moment after editing contents:** Because the background watcher polls every 1–3 seconds (with a 1-tick debounce for file writes to finish), wait ~2–3 seconds after saving (`Ctrl+S`) in the contents tab before pressing `Ctrl+S` on the parent image—or use **`Layer > Smart Object > Save & Sync Smart Objects`** to sync and save immediately.
- **Unpacking transformed Smart Objects:** Non-destructive transforms (scale/rotation) applied to a `LinkLayer` are not transferred to the unpacked layers when running **`Convert to Layers (Unpack)`**; layers are unpacked at their original internal size (a notice is shown so you can `Ctrl+Z` if needed).
- **Cleanup on unsaved images:** Unsaved images share `<Gimp config directory>/gimp-smart-objects/`. Running **`Cleanup Unused Files`** on an unsaved image displays a warning because files belonging to closed or other unsaved projects may be listed.
- **Non-XCF contents (`.png`, `.jpg`, `.svg`):** When editing a non-XCF file via `Edit Contents`, use **`File > Overwrite`** (not `Save`) in GIMP so the link layer updates.
- **Layer bounds & effects:** Converting layers with non-destructive GEGL effects that extend beyond the layer boundary (such as Drop Shadow or Blur) may clip at the original layer's bounding box.
- **Filter Mask needs the two GEGL `.so` files.** Without them *Add Filter Mask* shows an error explaining which files are missing.
- **Filter Mask and Undo History:** Ctrl+Z back to the base state removes the mask cleanly and a new mask can be added. Jumping to *Base* in the Undo History and back to a later step does not keep an old mask working; use **Sync Filter Mask** or add the mask again.
- **Large images:** painting is near real time on small and medium images. On very large images the speed is limited by how fast GIMP itself re-renders the filters; the plugin only re-renders the area you painted.
- **Filter order:** a filter added after *End* is outside the mask until the mask is selected or **Sync Filter Mask** is run.
- **Stock GIMP 3.2 UI:** Commands are available via **`Layer > Smart Object`** and the Layers dock right-click menu.

---

## Troubleshooting

If a command fails or the watcher does not seem to update:
- Open **`Windows > Dockable Dialogs > Error Console`** in GIMP (or launch GIMP from a terminal to inspect `[smart-objects]` stderr logs).
- Verify that `smart-object-watcher` appears under **`Help > Plug-in Browser`**.

Filter Mask debugging (set before starting GIMP from a terminal):

| Variable | Effect |
| :--- | :--- |
| `SMART_FILTER_MASK_DEBUG=1` | Logs mask reads, writes and timings to stderr. |
| `HEXSIAN_FX_DEBUG=1` | Logs the GEGL End operation (stale tiles, invalidation). |
| `SMART_FILTER_MASK_WINDOW=0` | Disables window reads (whole-mask reads only). |
| `SMART_FILTER_MASK_LIVE=0` | Updates the filter only when the stroke ends. |
| `SMART_FILTER_MASK_AUTO_ORDER=0` or `always` | Never / every 2 s moves *End* back on top. |

If *Add Filter Mask* reports missing operations, check that both `.so` files are in the GEGL plug-in folder and restart GIMP.

---

## Credits & Acknowledgments

- **Core concept & inspiration:** [GIMPCapsule](https://github.com/mahefanante/GIMPCapsule) by [@mahefanante](https://github.com/mahefanante)
- **Plugin framework & base architecture:** [GIMPhoto](https://github.com/diegochagas/gimphoto) by [@diegochagas](https://github.com/diegochagas) and contributors

---

## License

GPL-3.0 license
