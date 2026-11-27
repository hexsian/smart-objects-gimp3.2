# Smart Objects for GIMP 3.2

A Photoshop-style **Smart Object** workflow plugin for **GIMP 3.2+**, built on top of GIMP's native `LinkLayer`, persistent XCF parasites, and an automatic background sync watcher.

Keep your moves, scales, and rotations non-destructive, edit nested layer structures in a separate tab, and carry portable embedded contents inside your `.xcf` files.

---

## Requirements

- **GIMP 3.2 or newer** (requires `Gimp.LinkLayer`, which is not available in GIMP 3.0).
- Python 3 (included with standard GIMP 3.2 installations).

---

## Features & Menu Commands

All commands are available under **`Layer > Smart Object`** and in the **Layers dock right-click menu (`Smart Object`)**:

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

> **Tip:** To flatten a Smart Object into a regular pixel layer, use GIMP's built-in **`Layer > Rasterize`**.

---

## How It Works

1. **Storage:**
   - For saved images, contents files are stored in `<image name> smart objects/` next to your `.xcf`.
   - For unsaved images, contents files are stored temporarily in `<Gimp config directory>/gimp-smart-objects/`.
   - Single-layer conversions preserve the original layer's **Blend Mode**, **Opacity**, and **Visibility** on the outer `LinkLayer`.
2. **Embedded vs. Linked & Cross-Machine Portability:**
   - **Embedded mode:** The persistent parasite inside your `.xcf` is the source of truth. If you share or move the `.xcf` to another machine/OS without its `smart objects` folder, the contents are automatically restored atomically to your local `smart objects` folder and relinked on open. If the local disk file is newer than the embedded parasite, the disk changes are preserved and synced back.
   - **Linked mode:** The file on disk is the live source. A portable backup copy is still kept inside the `.xcf` and refreshed by the watcher; if the disk file is missing or moved to another machine, it checks the local `smart objects` folder first and falls back to restoring from the embedded copy. If contents cannot be located, GIMP notifies you to use **`Relink to File...`**.
3. **Background Sync (`smart-object-watcher`):**
   - A lightweight persistent extension starts automatically with GIMP.
   - It auto-restores missing/embedded Smart Object files when an image is opened and watches disk files with adaptive polling (every 1s when active, backing off to 3s when idle) plus write-stabilization debouncing to refresh in-memory parasites cleanly.

---

## Installation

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
4. **Restart GIMP** so the plugin and its background watcher (`smart-object-watcher`) are registered and started.

---

## Notes & Known Limitations (Stock GIMP 3.2)

- **Wait a moment after editing contents:** Because the background watcher polls every 1–3 seconds (with a brief debounce for file writes to finish), wait ~2–3 seconds after saving (`Ctrl+S`) in the contents tab before pressing `Ctrl+S` on the parent image—or use **`Layer > Smart Object > Save & Sync Smart Objects`** to sync and save immediately.
- **Unpacking transformed Smart Objects:** Non-destructive transforms (scale/rotation) applied to a `LinkLayer` are not transferred to the unpacked layers when running **`Convert to Layers (Unpack)`**; layers are unpacked at their original internal size (a notice is shown so you can `Ctrl+Z` if needed).
- **Cleanup on unsaved images:** Unsaved images share `<Gimp config directory>/gimp-smart-objects/`. Running **`Cleanup Unused Files`** on an unsaved image displays a warning because files belonging to closed or other unsaved projects may be listed.
- **Non-XCF contents (`.png`, `.jpg`, `.svg`):** When editing a non-XCF file via `Edit Contents`, use **`File > Overwrite`** (not `Save`) in GIMP so the link layer updates.
- **Layer bounds & effects:** Converting layers with non-destructive GEGL effects that extend beyond the layer boundary (such as Drop Shadow or Blur) may clip at the original layer's bounding box.
- **Stock GIMP 3.2 UI:** Commands are available via **`Layer > Smart Object`** and the Layers dock right-click menu; double-clicking a Smart Object layer in the Layers dock to edit contents requires a custom GIMP build such as GIMPhoto.

---

## Troubleshooting

If a command fails or the watcher does not seem to update:
- Open **`Windows > Dockable Dialogs > Error Console`** in GIMP (or launch GIMP from a terminal to inspect `[smart-objects]` stderr logs).
- Verify that `smart-object-watcher` appears under **`Help > Plug-in Browser`**.

---

## Credits & Acknowledgments

- **Core concept & inspiration:** [GIMPCapsule](https://github.com/mahefanante/GIMPCapsule) by [@mahefanante](https://github.com/mahefanante)
- **Plugin framework & base architecture:** [GIMPhoto](https://github.com/diegochagas/gimphoto) by [@diegochagas](https://github.com/diegochagas) and contributors

---

## License

This program is free software: you can redistribute it and/or modify it under the terms of the **GNU General Public License** as published by the Free Software Foundation; either version 3 of the License, or (at your option) any later version.
