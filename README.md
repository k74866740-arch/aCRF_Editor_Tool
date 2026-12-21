# aCRF_Editor_Tool 🛠️

A dedicated XFDF annotation editing and copy-paste utility designed for Clinical Trial aCRF (Annotated Case Report Form) development.

## 📝 Overview
Developing an aCRF often involves tedious manual copying and adjustments of PDF annotations. This tool seamlessly integrates a Python backend with a web-based frontend interface, resolving the cumbersome workflows of managing rectangular coordinates (`Rect`) and updating unique XFDF identifiers. It significantly enhances the productivity of Statistical Programmers.

## ✨ Key Features
* **Visual Web Interface & Fast PDF Streaming**: Streams PDF bytes directly via `/pdf` instead of Base64 embedding, with English UI prompts, drag-safe selection styling, bookmark navigation, and built-in QC summaries (including duplicate object, font mismatch, and standard domain color mismatch detection).
* **Smart & Cross-Session Copy & Paste (`Ctrl+C` / `Ctrl+V`)**: Generates standardized uppercase UUIDs conforming to PDF specifications with incremental placement offsets on repeated pastes. Supports copying and pasting annotations across separate browser sessions and different XFDF files via the system clipboard (`ACRF_CLIP_V1`), carrying the original `<freetext>` XML template alongside annotation properties and falling back smoothly to in-tab copy when clipboard access is unavailable.
* **Batch Text & Font Updates with Dirty-Field Tracking**: Supports matching-text batch replacements and bulk font unification while tracking modified (`dirty`) fields so untouched XML attributes and styles remain intact across repeated saves. Global apply (`Apply to All Pages`) previews changed fields and affected counts before applying.
* **Acrobat & Power PDF XFDF Compatibility**: Safely updates text nodes inside `<contents>` and rich-text elements with proper XML escaping, normalizes trailing empty paragraphs and line breaks exported by Power PDF, and parses style inheritance across `<span>`, `<p>`, `<body style>`, and `<defaultappearance>` (including decimal font sizes such as `10.0pt` and unquoted font families).
* **Resilient Saving & Session Safeguards**: Preserves unparseable nodes instead of dropping them, reports explicit HTTP error responses on save failures, extends the server heartbeat timeout to 30 seconds, and warns before closing a tab with unsaved changes.

## 👤 Author
* **Created by**: Chris Peng
* **Development Year**: 2026
* **Contact**: [GitHub Profile](https://github.com/k74866740-arch) | [Project Repository](https://github.com/k74866740-arch/aCRF_Editor_Tool)
* **Email**: k74866740@gmail.com

> 💡 **Copyright Notice**: This project is independently developed by Chris Peng. Community discussions, contributions, and usage are highly welcomed. Please ensure this attribution remains intact in any derived developments.

## 🚀 Quick Start

This project supports two environment setup methods depending on your company's IT security policy.

### Option A: Standard Modern Setup (Recommended)
If your machine allows running modern package managers, use **uv**:
1. Run `uv sync` in the terminal to set up the environment and dependencies automatically.
2. Run the tool using:
   ```bash
   uv run aCRF_Editor_Tool.py
   ```

### Option B: Built-in Python Setup (For Restricted IT Environments)
If your corporate machine restricts external installers (e.g., IT blocked `.msi` or `.exe`), use Python's built-in `venv` and `pip`:
1. Create a local virtual environment:
   ```powershell
   python -m venv .venv
   ```

2. Activate the virtual environment:
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```
   > 💡 **Windows Troubleshooting Tip:** If you see a red error saying *Execution of scripts is disabled on this system*, run the command below first, then try activating again:
   > ```powershell
   > Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process
   > ```

3. Automatically install all dependencies defined in `pyproject.toml`:
   ```powershell
   pip install .
   ```

4. Run the tool using:
   ```powershell
   python aCRF_Editor_Tool.py
   ```

## 📦 File Delivery & Deployment
Since **pdf.js** and **pdf.worker.js** are already bundled within this repository, you only need to ensure the following core components remain in the same directory:
* `aCRF_Editor_Tool.py` (Backend Engine)
* `pyproject.toml` (Dependency Specification)
* `pdf.js` & `pdf.worker.js` (Web Rendering Layer)

The system defaults to port **8080** (and supports running multiple sessions simultaneously on distinct ports such as `8080` and `8081` for cross-session copy and paste). Once running, open `http://127.0.0.1:8080` in your web browser, load your files, and enjoy a seamless annotation editing experience!
