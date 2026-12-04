# Cut Path & Rich Black Prepress Tool (Stage 1)

A standalone, cross-platform (Windows & macOS) batch PDF prepress desktop application built with Python, `pikepdf`, and `PySide6`. Designed to automate repetitive print-production prepress tasks losslessly so customer PDFs are ready for automated RIP/workflow engines such as **Esko Automation Engine**.

---

## Requirements

- **Python 3.10+** (standard Python installation on Windows or macOS)
- Dependencies (automatically installed into a local `.venv`):
  - `pikepdf`
  - `PySide6-Essentials`

---

## Quick Start

### Windows
- Double-click **`Run Cut Path Tool.bat`** to launch the GUI.
- Or drag and drop a folder of PDFs directly onto `Run Cut Path Tool.bat` (or onto the open application window).

### macOS
- Double-click **`Run Cut Path Tool.command`** to launch the GUI.
  *(If macOS asks for execute permission on first launch, run once in Terminal:)*
  ```bash
  chmod +x "Run Cut Path Tool.command"
  ```
- Drag and drop a folder onto the open window, or browse to select your Input Folder.

### Self-Healing Local `.venv`
On startup, the launcher checks `.venv` inside the project folder. If `.venv` is missing, incomplete, or was copied from another machine/OS, it rebuilds `.venv` cleanly and installs `requirements.txt` automatically. Nothing is installed system-wide.

---

## Stage 1 Features

### 1. Folder & Subfolder Batch Processing
- **Input & Output Folders:** Select any Output Folder, or leave it blank to save automatically into `<Input Folder>\Edited`.
- **Apply to Subfolders:** Recursively processes nested folders, mirrors the exact folder hierarchy in the Output Folder, excludes the `Edited` output directory from re-scanning, and writes one combined `batch_report.txt` and `needs_review.txt`.
- **Dry-Run Pre-Flight Scanner:** Use **Scan Files for Issues** to inspect multi-page files, dielines, trim sources, and accidental registration ink without modifying any files.
- **Multi-Core Execution:** Processes batches across available CPU cores cleanly in the background.

### 2. Output Naming & Multi-Row Wildcard Replace
- **Standardized Filename Formula:**
  `[Prefix][ModifiedStem][Front/Back][Suffix][_PageNum].pdf`
- **Multi-Row Text Replace (`+` / `-`):** Add as many sequential `Replace This` / `With This` rules as needed for a job. Supports `*` wildcards (case-sensitive) and always starts fresh on launch.
- **Live Filename Preview:** Displays a real-file preview (`Original.pdf → NewName.pdf`) updated in real time as you type.
- **Safety Guards:** Prevents empty filename stems, duplicate output filename collisions, and accidental overwrites (skips & flags to `needs_review.txt`).

### 3. Multi-Page Pre-Flight & Clean Page Splitting
Detects multi-page PDFs before processing and lets you choose handling per file:
- **Separate Prints** (`_1`, `_2`, ...)
- **Front / Back** (`_FRONT`, `_BACK`)
- **Alternating F/B Pairs** (`_FRONT_1`, `_BACK_1`, `_FRONT_2`, `_BACK_2`, ...)
- **Skip & Flag**

Each split single-page PDF strips Illustrator `/PieceInfo` (eliminating ghost secondary artboards) and prunes unreferenced `/XObject` resources from other pages.

### 4. Automatic Trim Detection (3-Tier + Tier 2.5)
Resolves the finished trim rectangle automatically in priority order:
1. **Tier 1 — Crop Marks:** Detects separate-stroke or compound multi-subpath crop marks (black or `/All`), plus stacked white knockout strokes and outer `/All` registration targets, and strips them cleanly.
2. **Tier 2 — Valid `TrimBox`:** Uses the existing PDF `TrimBox` when strictly smaller than `MediaBox`.
3. **Tier 2.5 — Isolated Spot Rectangle:** Detects a single unfilled stroked rectangle using an arbitrary non-black/non-`/All` spot color at `>= 60%` of page width and height, removes the original path/swatch, standardizes it to your cut path specification, and flags the file for verification.
4. **Tier 3 — Fallback Cut Path (when enabled):**
   - **Inset by Bleed:** Insets `MediaBox` by the configured bleed on all four sides (ideal for artboard-only raster files sized with bleed).
   - **Fixed Size (`W x H`):** Places a fallback trim rectangle using a 9-point anchor grid and optional **Auto-Match Orientation**, with **smaller-artboard** and **oversized-artboard** skip-and-flag guardrails.

### 5. Dieline Safety Net
- Skips and flags custom, curved, or multi-path dielines matching configurable keywords (`die`, `dieline`, `cut`, `cutcontour`, `kisscut`, `thru-cut`, `crease`, `fold`, `score`, `perf`, `knife`, `router`) to `needs_review.txt` so complex custom shapes are never altered accidentally.
- When a single spot-color stroked rectangle matches the resolved trim or fallback size, it is standardized to your cut path spec and flagged for verification.

### 6. PDF Boxes, OCG Layers & Standardized Trim Marks
- Outputs PDF 1.5 with clean geometry boxes (`TrimBox` = `ArtBox` = dieline, `BleedBox` = dieline ± bleed, `MediaBox` = `CropBox` = `BleedBox`, or expanded around added Trim Marks).
- Organizes top-level PDF OCG layers in strict order: **`Cut`** → **`Marks`** → **`Artwork`**.
- **Add Trim Marks (optional):** Draws standardized `/All` registration trim marks on the **`Marks`** layer with configurable **Offset (in)**, **Length (in)**, and **Weight (pt)**.

### 7. Lossless Rich Black Conversion & Artwork Registration Protection
- Converts vector and text blacks and near-blacks across page streams and Form XObjects to Spot **`Rich Black`** (default `60 / 40 / 40 / 100`), while accurately preserving tint percentages on K-only, grayscale, and black-spot tones.
- **Accidental Registration Ink Protection:** After stripping outer crop/registration marks, detects any accidental `/All` (Registration) inside the artwork itself (page stream or Form XObjects), converts it to Rich Black (or white if `0%`) when Rich Black conversion is enabled, and flags the file in `needs_review.txt`.

---

## Configuration (`config.json` vs `config.example.json`)

- **`config.example.json`** is tracked in Git with clean generic defaults.
- On launch, the tool loads **`config.json`** if present, or falls back automatically to `config.example.json`.
- Clicking **Save Defaults** in the GUI writes your local shop settings to **`config.json`**, which is listed in `.gitignore` so personal shop defaults are never pushed to GitHub.
- Temporary job-specific `Replace This` / `With This` rules are never saved to `config.json`.

---

## License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see the [LICENSE](LICENSE) file for full terms.
