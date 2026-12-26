# personal-site

Source for **[shawnmittal.com](https://shawnmittal.com)** — an interactive terminal-themed personal website served by Flask on Azure App Service, with an opt-in language model running entirely in the visitor's browser over WebGPU.

## Overview

- **Zero-dependency frontend & self-hosted assets:** ~11 KB of standalone CSS (`static/css/styles.css`), self-hosted `JetBrains Mono` WOFF2 fonts (`static/fonts/`), and vanilla JS (`static/js/scripts.js`), styled after the Antigravity CLI (`agy`) TUI with dark/light themes, responsive desktop/mobile ASCII banners, `/` prompt focus, `Tab` autocomplete, and `↑`/`↓` command history.
- **Immediate readability + live commands:** Renders `/about`, `/projects`, and `/experience` on initial page load so visitors don't need to type anything, while supporting interactive slash commands (`/ask`, `/model`, `/about`, `/projects`, `/experience`, `/education`, `/offline`, `/contact`, `/theme`, `/clear`, `/reset`).
- **Client-side WebGPU inference:** Natural-language questions run inside a Web Worker (`static/js/llm-worker.js`) using `@huggingface/transformers` (`onnxruntime-web` WebGPU backend). No API keys or server-side inference are used, and nothing downloads until a visitor explicitly loads a model.

## In-Browser WebGPU Models

Visitors can pick or switch tiers via `/model`:

| Tier | Model | Quantization & Download | Notes |
| --- | --- | --- | --- |
| `fast` *(default)* | `onnx-community/LFM2.5-350M-ONNX` | `q4f16` (~255 MB) | Universal default across desktop and mobile WebGPU browsers; cached in browser Cache Storage after first load. |
| `accurate` *(desktop)* | `onnx-community/gemma-3-1b-it-ONNX-GQA` | `q4f16` (~763 MB) | Higher multi-hop synthesis capacity; restricted to desktop browsers to stay within mobile WebKit's ~1.4 GB per-tab Jetsam memory ceiling during ONNX initialization. |

Key worker details in [`static/js/llm-worker.js`](static/js/llm-worker.js):

- **Immutable revisions & runtime integrity:** Weight fetches are pinned to 40-character Hugging Face commit SHAs, executable JS runtimes (`static/vendor/`) are self-hosted under a strict `script-src 'self' 'wasm-unsafe-eval'` Content Security Policy, and the ONNX Runtime `.wasm` binary is verified via WebCrypto SHA-256 before execution.
- **Hardware-aware precision:** Selects `q4f16` when the WebGPU adapter supports `shader-f16`, falling back to `q4` otherwise.
- **Topic-recency grounding & closed-world guardrails:** Reorders matching biography fact cards closest to the active query to reduce small-model attention drop, and short-circuits unlisted private/confidential probes and prompt-injection patterns to `/contact`.

### WebGPU Model Benchmarks

All candidate models were benchmarked locally in headless Chromium (`@huggingface/transformers` v4.3.2, Vulkan WebGPU) on a 2017 dual-core Intel i7-7567U laptop using its integrated Intel Iris Plus Graphics 650 (no discrete GPU) against a 20-question closed-context suite (14 biography and refusal-trap questions, plus 6 unseen generalization questions). On Apple Silicon or discrete desktop GPUs, generation latencies typically run 3 to 5x faster than this integrated-GPU baseline.

| Model | Quant | Download | Cached Init | Avg Gen | Strict Score | Notes on Iris Plus 650 |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `Gemma-3-1B-IT-GQA` *(live `/model accurate`)* | `q4f16` | 763 MB | 10.23s | 12.38s | **95% (19/20)** | 100% semantic (paraphrased "backpacking" as "hiking") |
| `LFM2.5-350M` *(live `/model fast`, + recency/guards)* | `q4f16` | 255 MB | 3.52s | 2.76s | **80% (16/20)** | 6/6 on unseen generalization questions |
| `SmolLM2-360M-Instruct` | `q4f16` | 273 MB | 5.56s | 6.40s | 54% (14-Q) | 80% abstention, but refused valid facts (39% recall) |
| `Granite-4.0-350M` | `q4f16` | 350 MB | 6.67s | 5.49s | 50% (14-Q) | 67% facts, 20% abstention |
| `LFM2.5-350M` *(prompt only)* | `q4f16` | 255 MB | 4.45s | 3.47s | 50% (14-Q) | 78% facts, 0% abstention |
| `Qwen2.5-0.5B-Instruct` | `q4f16` | 483 MB | 9.05s | 15.03s | 45% (9/20) | FP16 activation overflow on WebGPU; token repetition loops |
| `LFM2-700M` | `q4f16` | 496 MB | 7.31s | 7.93s | 39% (14-Q) | Slower and lower factual recall than 350M |
| `LFM2.5-350M` *(initial baseline)* | `q4` | 294 MB | 4.48s | 3.42s | 36% (14-Q) | Guessed "burgers" when asked for unlisted favorite food |
| `Qwen3-0.6B` | `q4f16` | 570 MB | 12.96s | N/A | Crashed | `OrtRun` WebGPU `BufferManager::Download` buffer loss |
| `Gemma-3-270M-IT` | `q4` | ~200 MB | N/A | N/A | Failed | Ignored the system prompt |

Hardware and grounding takeaways from the benchmark runs:

- **`q4` vs. `q4f16` precision limits:** Switching `LFM2.5-350M` from `q4` (FP32 activations) to `q4f16` (FP16 activations when `shader-f16` is available) cut 39 MB off the download and reduced generation latency by ~19%, while exposing WebGPU FP16 activation overflow in `Qwen2.5-0.5B` and mid-generation buffer loss in `Qwen3-0.6B` on the Intel iGPU.
- **Mobile tab memory ceiling:** Unpacking `Gemma 3 1B` (763 MB) across `fetch`, `arrayBuffer()`, Cache Storage, and ONNX WebGPU session startup pushes transient memory to roughly 1.8 to 2.2 GB, exceeding iOS Safari's ~1.4 GB per-tab Jetsam limit right as download hits 100%. `LFM2.5-350M` (255 MB) peaks under ~700 MB RAM and runs on both mobile and desktop, while `/model accurate` is restricted to desktop browsers (`maxBufferSize >= 512 MB` and `deviceMemory >= 6` GB).
- **Attention recency (`36%` to `80%` on 350M):** Splitting the biography into small topic-tagged cards and sorting whichever card matches the query to the bottom of `SYSTEM_PROMPT` (immediately above the user turn) stopped the 350M model from dropping middle career stops, and lightweight closed-world regex checks handle obvious out-of-scope or prompt-injection probes.

## Fine-Tuning & WebGPU ONNX Export (`finetune/`)

[`finetune/`](finetune/README.md) contains a self-contained dataset generator, LoRA SFT + DPO training script, automated evaluator, and 4-bit `q4f16` ONNX exporter targeting `@huggingface/transformers`:

- `finetune/facts.json` & `finetune/build_dataset.py` — Deterministic (`seed=42`), stdlib-only generator producing `535` SFT examples (including ~18% counterfactual system-prompt perturbations for context faithfulness and ~30% abstention traps), `160` DPO preference pairs, and `64` held-out eval items.
- `finetune/train_and_export.py` — Runs baseline evaluation, LoRA SFT, optional LoRA DPO, adapter merge, post-training evaluation, ONNX `MatMulNBits` (`block_size=32`) + FP16 quantization (`onnx/model_q4f16.onnx*`), and optional Hugging Face Hub upload.
- `finetune/colab_finetune.ipynb` — Turnkey notebook for running training and export on a Colab T4/L4 GPU: [Open in Colab](https://colab.research.google.com/github/shawnmittal/personal-site/blob/main/finetune/colab_finetune.ipynb).

See [`finetune/README.md`](finetune/README.md) for full details.

## Repository Layout

```text
.
├── app.py                        # Flask entrypoint (/, /api/stats, /api/event)
├── metrics.py                    # First-party cookie-free SQLite visit & WebGPU metrics
├── requirements.txt              # Web runtime dependencies (Flask)
├── templates/
│   └── index.html                # Terminal UI markup
├── static/
│   ├── css/styles.css            # Dark/light TUI stylesheet
│   ├── img/favicon.ico
│   └── js/
│       ├── scripts.js            # Slash commands, autocomplete, history, worker UI
│       └── llm-worker.js         # WebGPU Transformers.js worker & grounding logic
├── finetune/                     # Dataset builder, LoRA SFT/DPO trainer, q4f16 ONNX exporter
└── .github/workflows/
    └── development_shawn-personal-website.yml
```

## First-Party Visit & WebGPU Metrics

[`metrics.py`](metrics.py) records cookie-free aggregate daily visits and WebGPU model events into SQLite (`/home/data/metrics.db` on Azure App Service Linux so data persists across deployments, or `instance/metrics.db` locally):

- **Privacy & bot filtering:** Deduplicates daily visitors using a 256-bit HMAC salt rotated every UTC day (deleting prior-day hashes and salts automatically so raw IP addresses are never stored), filters crawler/health-check User-Agents (`AlwaysOn`, search/LLM bots, `curl`), and records zero prompt text.
- **Viewing metrics:** Run `/stats` directly in the terminal UI (or `GET /api/stats`) to see daily/7-day/all-time unique visitors, desktop vs. mobile pageviews, `LFM2.5-350M` vs. `Gemma 3 1B` WebGPU loads, local AI question counts, and allowlisted entry sources (e.g., `reddit.com/r/lowendlocalai`, `github.com`, `linkedin.com`). Setting an optional `METRICS_TOKEN` environment variable unlocks raw unbucketed referrer domains via `Authorization: Bearer <token>`.

## Local Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
flask --app app run --debug
```

Open `http://127.0.0.1:5000` in a WebGPU-capable browser (Chrome, Edge, or Safari).

## Deployment

Pushes and merged PRs to `main` trigger [`.github/workflows/development_shawn-personal-website.yml`](.github/workflows/development_shawn-personal-website.yml), which verifies dependency installation and `GET /` via Flask's test client, packages the runtime files (excluding `finetune/`), and deploys to Azure App Service.
