# AETHER

[![Build and release](https://github.com/satvikp-coder/AETHER-Desktop-Assistant/actions/workflows/build-and-release.yml/badge.svg)](https://github.com/satvikp-coder/AETHER-Desktop-Assistant/actions/workflows/build-and-release.yml)
[![Windows 10/11](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D4?logo=windows)](https://github.com/satvikp-coder/AETHER-Desktop-Assistant)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

AETHER 1.1.5 is a local-first Windows 10/11 personal assistant. It combines a PySide6 command palette, local Qwen inference through llama.cpp, and 30 schema-validated Windows/browser tools. Destructive operations require one-time approval for the exact arguments shown in the UI.

**This source tree does not include a prebuilt installer or downloaded AI models.** The files under `build/` create them; do not treat `dist/` as available until a build has actually completed. GitHub Actions artifacts and Releases likewise exist only after their workflows succeed.

## Interface preview

| Floating command palette | Selective destructive-action review |
| --- | --- |
| ![AETHER command palette](docs/images/aether-palette.png) | ![AETHER cleanup review](docs/images/aether-cleanup-review.png) |

Recreate these verified Windows-font previews without downloading models or invoking tools with `python scripts/render_preview.py`. The interface uses Apple-inspired glass panels, native Windows 11 acrylic/rounded backdrops where supported, a Qt fallback, and animated tray transitions.

## Architecture

```mermaid
flowchart LR
    User["Keyboard, palette, tray, or microphone"] --> UI["PySide6 UI and approval dialogs"]
    UI --> Agent["Bounded agent and schema validation"]
    Agent <--> Model["Local Qwen GGUF through llama.cpp"]
    Model --> Models[("Local model cache")]
    Agent --> Registry["Tool registry and approval gate"]
    Registry --> Windows["Windows files, apps, screen, audio, and radios"]
    Registry --> Chrome["Installed Chrome through Playwright CDP"]
    Chrome --> Web["Gmail and YouTube"]
    UI --> Voice["Offline faster-whisper + Kokoro/Piper/SAPI voice"]
    Settings[("Roaming config.json")] --> UI
    Settings --> Agent
```

Model inference and tool orchestration stay on the current PC. Browser tools still contact the websites they automate, and first-use model/voice downloads contact their model hosts.

## What “local” means

- Language-model inference runs on the PC through `llama-cpp-python`; prompts are not sent to a hosted LLM by AETHER.
- The selected GGUF model is downloaded from Hugging Face on first use. Browser automation naturally contacts sites such as Gmail and YouTube. Windows/package installers also have their own network behavior.
- `launch_claude_session` opens a separately installed interactive Claude CLI; subsequent Claude authentication, network use, tools, and data handling are governed by that program, not by AETHER's local Qwen runtime.
- There is no AETHER telemetry component in this source.
- Screen captures, OCR, clipboard reads, Gmail metadata, files, and command output are processed with the current user's permissions and may be added to the local model conversation. AETHER is not a security sandbox.

## Measured Windows verification

A real 13th-gen Intel i7-1355U machine (15.69 GiB RAM, Intel Iris Xe, 12 logical threads) loaded the two-shard Qwen 2.5 7B Q4_K_M model through the pinned `llama-cpp-python==0.3.36` CPU backend. Five real schema-constrained prompts produced valid tool calls with **7.59 seconds average latency** per call (52.51 seconds for the complete run). The checks covered Claude/Desktop, cleanup analysis, YouTube, unread-email reading, and system health; no destructive call or email send was executed. Raw measurements are in `docs/live_benchmarks.json`. Latency varies with hardware, context, and background load.

## Executable verification

Run `AETHER.exe --version` for the package version or `AETHER.exe --self-test` for offline verification of hardware discovery, configuration, all 30 tool schemas, destructive denial, constrained tool-call parsing, and packaged imports. The self-test does not download/load models, open audio devices, or use the network. From source, use `python main.py --self-test`.

For opt-in real-system checks, set `AETHER_RUN_LIVE_TESTS=1` and run `python -m pytest -v tests/real_e2e_suite.py`. These checks launch only test-owned processes, use isolated cleanup files, never send email, and do not perform PC-wide deletion.

## Optional NVIDIA NIM fallback

Local Qwen inference remains the default. If local preparation or inference fails, AETHER can use **`nvidia/nemotron-3.5-super-vl-120b-a12b`** through NVIDIA NIM with reasoning disabled for lower latency. Lightning 30B and Ultra 550B are also selectable. Cloud use requires all three: NIM enabled, explicit cloud consent, and an API key in `NVIDIA_API_KEY`/`NVIDIA_NIM_API_KEY` or the Windows credential store. No cloud request occurs during settings or model discovery. When fallback is active, the UI clearly warns that prompts and relevant tool context leave the device.

## Requirements

### End users

| Configuration | CPU/RAM | GPU | Expected model |
| --- | --- | --- | --- |
| Minimum | 64-bit CPU, 8 GB RAM | Not required | 3B Q4_K_M, CPU inference |
| Recommended | 16 GB RAM | Optional 6 GB+ VRAM with a compatible llama.cpp backend | 7B Q4_K_M |
| Voice-enabled | 16 GB RAM recommended | Optional | LLM plus local STT/TTS models |

- 64-bit Windows 10 or Windows 11.
- Enough RAM for the selected model and other running applications; 16 GB is recommended for the 7B model.
- At least **15 GB free disk space** is a prudent starting allowance for the app, a 7B GGUF, Hugging Face cache/temporary files, and updates. Voice models and multiple LLMs require more.
- Internet access for the initial model download and for web tools. Subsequent local inference can work offline once the required model is cached.
- Google Chrome for Chrome/Gmail/YouTube tools. No Chrome browser is bundled.
- Native dependencies can require a current Microsoft Visual C++ Redistributable and functioning device drivers.

### Developers and builders

- 64-bit Python **3.11, 3.12, or 3.13**. CI uses Python 3.11; check native-wheel availability for whichever supported version you choose.
- A C/C++ build environment may be needed when a dependency has no matching wheel. For llama.cpp source builds, install Visual Studio Build Tools with the C++ workload and CMake.
- Inno Setup 6 is needed only to compile the installer. PyInstaller can build the onedir app without it.

## Model download and disk usage

AETHER selects a Q4_K_M Qwen 2.5 Instruct GGUF at startup:

| Machine detected by AETHER | Default repository/model | Approximate GGUF download |
| --- | --- | --- |
| Less than 12 GiB physical RAM **and** no detected GPU with at least **6 GiB VRAM** | `Qwen/Qwen2.5-3B-Instruct-GGUF`, 3B Q4_K_M | about 2 GB |
| At least 12 GiB RAM **or** a detected GPU with at least **6 GiB VRAM** | `Qwen/Qwen2.5-7B-Instruct-GGUF`, 7B Q4_K_M | about 4.7 GB total |

The 3B filename is `qwen2.5-3b-instruct-q4_k_m.gguf`. The default 7B model is split into **two required shards**, not one standalone file:

- `qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf`
- `qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf`

AETHER downloads both shards for the default 7B selection. Sizes vary with repository revisions. The model is **not** embedded in the installer. Preparation starts in a background thread on first launch, downloads the selected file set, and then loads it into memory. Keep AETHER open and watch the activity/progress area. Hugging Face caching, partial downloads, and a `local_dir` copy can temporarily require additional space. Custom repository and filename overrides are available in Settings; overriding the filename disables the default multipart file list and treats the override as one model file, so do not point it at only one shard of a multipart GGUF.

GPU offload requires a compatible llama.cpp backend and enough VRAM: the selection threshold for the default 7B model is **at least 6 GiB**, while the 3B model uses a 3 GiB offload threshold. A detected GPU name is not proof that the installed llama.cpp binary has a compatible acceleration backend. If the 7B model is selected because RAM is at least 12 GiB but the GPU is below 6 GiB, AETHER uses CPU inference. Backend mismatch, insufficient VRAM/RAM, or an excessive context size can still make model loading fail.

## Install a built release

**[Download AETHER-Setup-Windows-x64.exe](https://github.com/satvikp-coder/AETHER-Desktop-Assistant/releases/latest/download/AETHER-Setup-Windows-x64.exe)** after the tagged release workflow has published it.

1. Obtain a specifically built `AETHER-Setup-Windows-x64.exe` and verify its source/hash or signature if one was supplied.
2. Run it. The installer is **per-user** and normally installs under `%LOCALAPPDATA%\Programs\AETHER`; administrator rights are not requested.
3. Optionally select a desktop shortcut or “Launch AETHER when I sign in.” Both are unchecked by default. The startup task uses the same per-user `HKCU\...\Run\AETHER` value as the Settings dialog; avoid fighting the setting from two places.
4. Launch AETHER and allow the first-run model download to finish.

### First-run onboarding

1. On a new installation, review the **Welcome to AETHER** dialog's selected model/hardware and multi-gigabyte download warning. Choose the optional sign-in startup setting, then select **Continue** to begin preparation or **Quit** to exit before model workers start. Completion is recorded in `onboarding.json`; an interrupted first run can resume the prompt.
2. After continuing, keep AETHER running while it downloads the required GGUF files for the selected 3B or two-shard 7B model and loads the local runtime. The activity area reports preparation and errors; no model is bundled with the installer.
3. When the model is ready, press **Alt+Space** to show or hide the command palette. Start with a read-only request such as listing applications or analyzing disk usage before trying an action that changes state.
4. Read each approval dialog's exact tool and arguments. Denying or closing it cancels that invocation; destructive actions are not silently approved.
5. Open **Settings** to review model, project-folder, Chrome-profile, hotkey, startup, and confirmation options. Voice is optional and off by default; enable it only after installing its extra packages and allowing its separate model downloads.
6. If Chrome/Gmail/YouTube automation is needed, sign in to the intended Chrome profile first and review the browser-specific caveats below.

### Tray and window behavior

A fresh installation opens the palette visibly by default. Closing or hiding it returns AETHER to the system tray rather than quitting. Left-clicking or double-clicking the tray icon toggles the palette; launching another copy activates the existing instance through a local channel instead of only reporting the lock. The main window includes a real Chrome profile selector, push-to-talk control, taskbar-friendly minimize button, and animated show/hide transitions. The tray menu provides **Open AETHER**, **Select Chrome Profile**, **PC Health Scan**, **Settings…**, and **Quit AETHER**. Use **Quit AETHER** for an orderly shutdown of model workers, voice, hotkeys, and the tray icon; Alt+Space remains the default global toggle while AETHER is running. A per-user `aether.lock` allows only one instance: launching another copy directs you to the existing tray/hotkey instance and exits without starting duplicate workers.

No code-signing identity is configured in this repository. An unsigned installer can trigger Windows SmartScreen; that is not something the build script bypasses. A publisher must sign the onedir executable before installer compilation and then sign the installer if signed distribution is required.

The standard build includes core tools, CPU-oriented local inference, faster-whisper speech recognition, and Windows SAPI spoken replies. It **does not include PyTorch, DirectML, CUDA runtimes, Kokoro, or Piper**. Fresh installations enable voice and wake-word listening by default; existing configurations preserve their prior microphone choices. Natural Kokoro/Piper engines remain available as source-installed extras, subject to the installer size gate if added to a custom bundle.

## Development installation

Run from the repository root. These commands create a normal development environment; they do not build an installer.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e "."
.\.venv\Scripts\python.exe -m aether
```

Equivalent requirements-file workflow:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

For test/build/lint tools, use either `pip install -e ".[dev]"` or `pip install -r requirements-dev.txt`. `PySide6-Essentials` supplies the `PySide6.QtCore`, `QtGui`, `QtWidgets`, and `QtSvg` functionality AETHER uses without installing the much larger Qt Addons collection.

If the normal llama-cpp installation tries to compile and no compiler is available, the official project documents a basic CPU wheel index:

```powershell
.\.venv\Scripts\python.exe -m pip install llama-cpp-python `
  --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Use the [llama-cpp-python installation documentation](https://llama-cpp-python.readthedocs.io/en/stable/) to check current wheel/Python compatibility.

Run checks without launching the GUI:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m compileall -q main.py aether build
```

A source checkout with no `tests/` directory cannot claim a passing test suite; the build script reports that condition explicitly and still performs compile/import/tool-registration smoke checks.

## Optional voice

Install voice only after the base dependencies:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-voice.txt
```

Or install the project extra directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[voice]"
```

This adds `faster-whisper`, `sounddevice`, `kokoro-onnx`, and `piper-tts==1.3.0`. NumPy and Hugging Face Hub are already base dependencies. Speech synthesis tries Kokoro, then Piper, then the always-available Windows SAPI fallback through `pyttsx3`. Do not install Piper's `train` extra: it pulls PyTorch and is unrelated to playback. Piper is separately GPL-licensed; anyone redistributing a voice-enabled bundle must also satisfy its third-party license obligations.

Enable voice in Settings. The first recognition or synthesis operation downloads additional models on demand:

- Whisper files go to `%LOCALAPPDATA%\AETHER\models\whisper`.
- Piper voices go to `%LOCALAPPDATA%\AETHER\models\piper`.
- Kokoro models go to `%LOCALAPPDATA%\AETHER\models\kokoro`.
- Hugging Face uses `%LOCALAPPDATA%\AETHER\models\huggingface`.

Allow additional hundreds of megabytes per selected voice/recognition model, plus cache headroom. The voice runtime accepts **`tiny.en`, `base.en`, and `small.en`**; `base.en` is the default. Larger recognition models generally need more download space, memory, and processing time. Push-to-talk and spoken replies use the microphone and Windows audio. “Hey Aether” wake-word mode repeatedly transcribes a rolling microphone window locally and can consume substantial CPU even while no command is running. Microphone access remains subject to Windows privacy settings.

The standard `--voice` installer includes faster-whisper and SAPI; Kokoro/Piper are intentionally excluded to keep the binary lightweight. `python build/build.py --voice` uses the same strict installer-size limit. Whisper model weights are downloaded on first recognition use, not embedded in the installer.

## CUDA, DirectML, and other GPU backends

### CUDA llama.cpp

For a development/custom frozen build with NVIDIA CUDA, install a compatible CUDA Toolkit, NVIDIA driver, MSVC C++ tools, and CMake. Then replace llama-cpp-python **in the development/build environment**, for example:

```powershell
.\.venv\Scripts\python.exe -m pip uninstall -y llama-cpp-python
$env:CMAKE_ARGS = "-DGGML_CUDA=on"
$env:FORCE_CMAKE = "1"
.\.venv\Scripts\python.exe -m pip install --no-cache-dir --no-binary llama-cpp-python "llama-cpp-python==0.3.36"
Remove-Item Env:CMAKE_ARGS, Env:FORCE_CMAKE
```

Official prebuilt `cuXXX` wheels may avoid a source build; consult the documentation linked above for the currently supported CUDA/Python matrix. A CUDA-enabled binary must then be present **before running PyInstaller**. Installing a package into `.venv` cannot modify an already frozen app in `dist/` or an installed release. CUDA/cuBLAS DLL size can also make the 150 MiB installer target unattainable.

### DirectML: important limitation

There is no supported `GGML_DIRECTML` llama.cpp installation switch to document here. `torch-directml` is only an optional hardware-discovery probe in AETHER; it does **not** make llama.cpp inference DirectML-accelerated. PyTorch and torch-directml are intentionally excluded from requirements and frozen builds. Do not install them into `.venv-build`—the build checks for PyTorch and stops.

For a non-NVIDIA GPU, investigate llama.cpp's Vulkan backend and its current hardware support instead. A source build commonly uses `$env:CMAKE_ARGS = "-DGGML_VULKAN=on"` with a Vulkan SDK and suitable drivers. Test the resulting model load and inference separately; AETHER's GPU detection alone cannot validate a backend.

## Build the Windows app and installer

The repeatable entry point is:

```powershell
py -3.11 build/build.py --recreate-venv
```

By default it:

1. Creates isolated `.venv-build` (or reuses it unless `--recreate-venv` is supplied).
2. Installs base and development requirements, then installs AETHER editable without duplicate dependencies. This step downloads Python packages when run.
3. Verifies that PyTorch is absent.
4. Runs pytest when `tests/` exists, reports when no tests were collected, and runs compile/import/30-tool smoke checks.
5. Renders the real multi-resolution icons at `assets/icon.ico` and `build/assets/aether.ico`, runs `build/aether.spec` from the root `main.py` entry point as a **windowed onedir** application, and includes the SVG/icon assets, native lazy dependencies, OCR models, Playwright driver, and Windows version information.
6. Finds `ISCC.exe` on `PATH`, in standard Inno Setup 6 locations, or through the `ISCC` environment variable. If available, it compiles `build/installer.iss`.
7. Requires the newly produced installer to be **strictly below 150 MiB** (157,286,400 bytes). An oversize build exits nonzero and is not accepted, although the file is left for diagnosis.

Expected outputs only after the relevant steps succeed:

```text
dist/AETHER/AETHER.exe
dist/AETHER-Setup-Windows-x64.exe   # only when Inno Setup compiled it
```

If Inno Setup is absent, the script reports that only the onedir app was built. CI or release operators should use `--require-installer` to turn that condition into a failure.

Useful options:

```powershell
# Onedir only, even if Inno Setup is installed
py -3.11 build/build.py --skip-installer

# Include optional voice dependencies
py -3.11 build/build.py --voice

# Explicitly bypass checks (not a release recommendation)
py -3.11 build/build.py --skip-tests
```

The build does not download LLM/Whisper/Kokoro/Piper models, sign binaries, publish a release, or remove user data. LZMA2 ultra compression is configured in Inno Setup; UPX is disabled. The `<150 MiB` target is an enforced post-build check, not a claim about an unbuilt artifact.

### GitHub Actions

`.github/workflows/build-and-release.yml` runs on every push to `main` and every pushed `v*` tag, using `windows-latest` and Python 3.11:

1. **Test and lint** installs development dependencies, then runs `pytest -v` and `ruff check .`.
2. **Build Windows installer** runs only after tests pass. It installs Inno Setup, runs `python build/build.py --require-installer` (including the tests and strict size gate again), and uploads `dist/AETHER-Setup-Windows-x64.exe` as a temporary Actions artifact.
3. **Publish GitHub Release** runs only for `v*` tags after the build succeeds. It downloads that artifact and creates a GitHub Release with the installer attached and generated release notes. Only this job receives `contents: write`; the other jobs have read-only repository permissions.

To publish, first update the project/installer version metadata as appropriate, commit and test the changes, then tag and push a release ref:

```powershell
git tag v1.1.5
git push origin v1.1.5
```

Use a new, meaningful version tag rather than blindly reusing the example. A normal `main` push never creates a Release. The workflow does not sign the installer. Neither an Actions artifact nor a Release attachment should be described as available until the corresponding run has actually succeeded.

## Settings, models, startup, and uninstall

Default per-user data root:

```text
%LOCALAPPDATA%\AETHER
```

Set the `AETHER_DATA_DIR` environment variable to relocate the complete data root and override the configuration location. Preferences are stored separately at `%APPDATA%\AETHER\config.json` (or `config.json` below the override). Invalid preferences are preserved as `config.invalid.json`. Important runtime-data contents are:

| Path below the data root | Purpose |
| --- | --- |
| `onboarding.json` | First-run welcome/download-consent completion state |
| `aether.lock` | Per-user single-instance lock while AETHER is running |
| `models/llm/` | Selected local GGUF files |
| `models/huggingface/` | Hugging Face download cache |
| `models/whisper/` | Optional faster-whisper models |
| `models/piper/` | Optional Piper voices |
| `models/kokoro/` | Optional Kokoro ONNX model and voice data |
| `screenshots/` | Default timestamped screenshot output |
| `tmp/` | Temporary voice synthesis files |

Automatic startup is stored at `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, value `AETHER`. No Windows service is installed.

Uninstall removes application files, shortcuts, and an installer-created Run value. It **does not silently delete `%LOCALAPPDATA%\AETHER` or `%APPDATA%\AETHER`**. Downloaded models, screenshots, and settings therefore remain and consume disk space. Back up anything needed, then manually remove those directories only after uninstalling and closing AETHER. Do not delete them while the app is running.

## Built-in tool inventory

Every model-proposed call is checked against its JSON schema before dispatch. The agent is bounded by `max_agent_steps` (default 8).

### Workspace and applications

- `list_project_folders` — resolve Desktop, Documents, Downloads, and configured aliases.
- `open_folder` — open an existing folder in the system file manager.
- `workspace_setup` — open Explorer and optionally Windows Terminal/PowerShell, with an explicitly requested application, command, or literal Claude prompt.
- `launch_claude_session` — resolve a workspace and open an interactive Claude CLI session, with an optional literal first prompt; it does not claim Claude completed any work.
- `list_applications` — enumerate per-user/all-users Start Menu and Desktop shortcuts.
- `launch_application` — launch a resolved `.exe` or Start Menu/Desktop `.lnk` with separated arguments.

### Storage and cleanup

- `disk_usage` — fixed-drive capacity and bounded estimates for common disposable storage.
- `analyze_cleanup` — read-only scans for temporary files, Chrome caches, Recycle Bin contents, large Downloads files, old installers, and confirmed duplicates.
- `cleanup_files` — explicitly named regular files only, within approved cleanup roots; Recycle Bin by default, optional permanent deletion.
- `empty_recycle_bin` — permanently empty accessible fixed-drive Recycle Bins.
- `run_disk_cleanup` — launch Microsoft's interactive `cleanmgr.exe`; it does not choose cleanup options itself.

#### Selective cleanup checklist

- [ ] Start with `analyze_cleanup`; it is read-only. Review its reasons, original/duplicate paths, errors, and truncation flags rather than treating every finding as safe to delete.
- [ ] Close Chrome before touching its caches, close applications using candidate files, and back up anything in Downloads that you may need again. Large files and old installers are candidates, not automatic deletion approvals.
- [ ] Supply only the selected explicit file paths to `cleanup_files`. It rejects empty lists, directories, cleanup roots, traversal, links/junctions, and paths outside the approved temporary/Chrome-cache/Downloads roots.
- [ ] Leave `permanent` at its default `false` to use the Recycle Bin. Choose `permanent=true` only when irreversible deletion is intended.
- [ ] Check the approval dialog's complete path list and deletion mode, then inspect the returned `deleted` and `failed` lists. A partial result must not be reported as a complete cleanup.
- [ ] Treat `empty_recycle_bin` separately: it permanently empties every accessible fixed-drive Recycle Bin and is **not** a selective alternative. Microsoft's `cleanmgr.exe` remains interactive so you can review its options yourself.

### Windows, screen, and input

- `volume`, `brightness`, `media_control`.
- `wifi_toggle`, `bluetooth_toggle`.
- `snap_window` for the foreground window.
- `window_control` to focus, minimize, maximize, or restore the verified foreground window or a confidently and uniquely title-matched window; failed title matches and unconfirmed state changes are reported rather than falling back to another window.
- `take_screenshot` captures the virtual all-monitor rectangle with `mss` (with a Pillow `ImageGrab` fallback) and never overwrites an existing file.
- `clipboard` read/write.
- `gui_click_text` using local RapidOCR and a confidence threshold.
- `gui_type_text` and `gui_hotkey` through pyautogui.

### Chrome, YouTube, and Gmail

- `list_chrome_profiles`, `open_chrome`.
- `play_youtube` for direct URLs or first-result automation; if automation is unavailable, it explicitly reports a search-results fallback rather than claiming playback.
- `email_read` for visible Gmail conversation metadata/snippets, not full-message API access.
- `email_draft` to create and close a draft; it cannot send.
- `email_send_reply` to reply to a subject-matched visible conversation; this is the only tool capable of sending email.

## Security and approval model

- Tool calls are schema validated, and tool results are bounded before being returned to the model.
- **Every destructive call requires explicit approval each time**, including permanent deletion, Recycle Bin emptying, Wi-Fi/Bluetooth changes, workspace setup, and email replies. Closing/denying the dialog or cancelling the worker denies the request.
- State-changing calls can also be made confirmation-gated with `confirm_state_changes` in `config.json`. `auto_approve_state_changes` affects only state changes, never the destructive class. Review these settings carefully; automatic approval reduces protection.
- Approval applies to the exact displayed invocation, not to future calls. A denied action is not automatically retried by the runtime.
- The model can still choose an unsafe but technically valid target, OCR can click the wrong text, and external programs can behave unexpectedly. Read approval arguments and the activity log. AETHER does not provide OS sandboxing, rollback, transactional automation, or a guarantee against model error.
- Playwright connects over a loopback Chrome DevTools Protocol port using the real signed-in Chrome profile. Anyone/process already able to act as that Windows user may have comparable access; protect the account and profile.
- Shell-style command strings are not concatenated into `shell=True` launches by the tool implementations. `workspace_setup` can nevertheless run the exact PowerShell command approved by the user, with all of that command's normal risks.

## Permissions and administrator limits

AETHER normally runs without elevation and cannot bypass Windows security:

- Wi-Fi adapter enable/disable commonly requires an elevated administrator session. The tool reports access denial; the per-user installer does not grant it.
- Bluetooth changes can be denied by Windows radio/privacy policy or unsupported hardware/drivers.
- Brightness support varies, especially for external monitors. Absolute volume uses the active Windows audio endpoint.
- GUI input works only in the interactive desktop and can be blocked by secure desktops, elevated windows/UIPI, remote-session state, focus changes, or conflicting shortcuts. AETHER does not elevate itself to solve those cases.
- Microphone, screen, clipboard, files, Chrome profiles, and launched applications remain subject to the current user's Windows permissions and privacy controls.
- The global hotkey defaults to Alt+Space and can conflict with another application. Change it in settings if registration fails.

## Gmail and browser automation caveats

Gmail support is **UI automation, not the Gmail API**. It uses selectors against the currently rendered Gmail interface and a real signed-in Chrome profile:

- Sign in to Gmail in that profile first. Chrome profile aliases can map friendly names to directories such as `Default` or `Profile 1`.
- Chrome 136+ blocks CDP on its everyday default data directory. AETHER therefore launches an isolated automation profile under `%LOCALAPPDATA%\AETHER\ChromeAutomation`. It validates `DevToolsActivePort` and the loopback browser identity instead of using an arbitrary port. Gmail sign-in is separate in this automation profile; cookies and accounts are never cloned from everyday Chrome.
- Gmail/YouTube layout, language, account type, A/B tests, consent pages, network state, and browser updates can break selectors. English UI labels are the primary selectors in this version.
- Reads cover visible conversation rows and snippets. Search and subject matching can select nothing or the wrong conversation; narrow the query and review the browser.
- Draft creation does not send. A failed/ambiguous close can require checking Gmail Drafts before retrying.
- Sending is restricted to replies and requires the destructive approval dialog after a clear user request. Gmail may not expose exact recipient addresses to the automation.
- After Send is clicked, AETHER looks for Gmail confirmation or a closed compose UI. If confirmation is ambiguous it reports failure/unconfirmed status. **Check the conversation and Sent before retrying** to avoid duplicate replies.
- Playwright's Python/driver package is included, but its duplicate 95+ MiB Node executable is not. AETHER uses installed Node.js or downloads a pinned, SHA-256-verified Node runtime on first browser automation. It launches installed Chrome over CDP and never downloads a separate Playwright Chromium for these tools.

## Troubleshooting

### Model preparation never finishes or fails

- Confirm internet access to Hugging Face, available disk space, proxy/firewall rules, and write access to the data root.
- Check the activity log for the exact repository/file and download/runtime error. Do not delete a valid GGUF merely because inference failed.
- Verify enough free RAM/VRAM and reduce `model_context` in settings if necessary. Restart after model configuration changes.
- For `llama_cpp` import/DLL errors, install a wheel/backend matching the Python version and hardware, or use the basic CPU wheel. A frozen installation must be rebuilt after changing its native backend.
- An interrupted download can be investigated under `models/llm` and `models/huggingface`. Remove only known partial/cache artifacts while AETHER is closed.

### Settings cannot be loaded

AETHER preserves malformed settings as `config.invalid.json` and reports the parse/validation problem. Inspect that file, restore a valid `config.json` from a backup, or explicitly repair the JSON. Do not assume the previous file was destroyed or silently reset.

### Chrome/Gmail/YouTube fails

Verify Chrome is installed, the profile exists, Gmail is signed in, and no other instance is locking that profile. Retry with the site already open and visible. UI automation failure is not proof that no external action occurred—inspect the browser before repeating drafts, clicks, or sends.

### Voice is unavailable

Install the voice extra for source use or build with `--voice`; the standard installer does not contain it. Check Windows microphone privacy/input settings and select `tiny.en`, `base.en`, or `small.en`. First use needs another model download. Disable wake-word mode to avoid continuous transcription load.

### OCR, hotkeys, brightness, Wi-Fi, or Bluetooth fail

These are hardware/desktop/policy dependent. Use the interactive non-secure desktop, make target text visible, avoid elevated target windows, check driver support, and run source from an appropriate console for detailed errors. Administrator rights may be necessary for Wi-Fi, but running the whole assistant elevated expands every tool's privileges and is not recommended merely to work around one failure.

### Installer is rejected for size

Inspect which optional/native runtimes entered `.venv-build` and PyInstaller's `build/work/aether/Analysis-00.toc` / warn files. The default spec excludes PyTorch and unused Qt modules; custom CUDA/voice runtimes can be too large. Do not publish the leftover oversize file as a passing release.

### Need a console for diagnosis

The frozen `AETHER.exe` intentionally has no console. Run `python -m aether` from a configured source environment to see startup and dependency errors directly. No hidden “debug build” or artifact is generated by the normal release script.

## License

AETHER's source is licensed under the [MIT License](LICENSE). Third-party packages, Qt, models, voices, and browser components retain their own licenses; optional Piper has separate GPL obligations as noted above.
