# LLM Energy Efficiency Research Benchmark

A cross-platform benchmarking suite for measuring the energy cost of local LLM inference. This project runs the same set of 1000 prompts against several small language models via Ollama, capturing power draw, execution time, and energy-per-token across macOS, Linux, and Windows systems.

## Overview

**Project:** LLM Energy Efficiency Research Benchmark

This benchmark tests three lightweight language models:
- **Gemma 2:2B**
- **Llama 3.2:3B**
- **Mistral:7B**

Each model is evaluated on **1,000 trials** distributed across three difficulty tiers:
- **Easy:** 250 trials (simple factual Q&A, basic math)
- **Medium:** 500 trials (everyday queries, upper-level math, paragraph-length responses)
- **Hard:** 250 trials (essay writing, complex analysis)

## Project Structure

```
.
├── .gitignore
├── LICENSE
├── README.md
├── src/
│   └── main.py         # Benchmark runner + per-OS power monitoring
├── prompts/
│   ├── easy.json
│   ├── medium.json
│   └── hard.json
└── results/
    ├── Linux/
    │   ├── Linux_gemma2-2b.json
    │   ├── Linux_llama3-2-3b.json
    │   └── Linux_mistral-7b.json
    ├── macOS/
    │   ├── macOS_gemma2-2b.json
    │   ├── macOS_llama3-2-3b.json
    │   └── macOS_mistral-7b.json
    ├── Windows/
    │   ├── Windows_gemma2-2b.json
    │   ├── Windows_llama3-2-3b.json
    │   └── Windows_mistral-7b.json
    └── sample_output.json
```

## Requirements

### System Requirements

Power monitoring is handled automatically per OS — no manual backend selection needed:

- **macOS:** `powermetrics` (kernel-level, real measured watts). Requires `sudo`.
- **Linux:** Intel RAPL via `/sys/class/powercap/intel-rapl:0/energy_uj` (kernel-level, real measured watts). May require root or `sudo chmod -R a+r /sys/class/powercap/intel-rapl:0`.
- **Windows:** `% Processor Utility` sampled via PowerShell, scaled against a nominal TDP constant.

### Python Dependencies

```bash
pip install psutil requests
```

### Ollama Setup

1. Install [Ollama](https://ollama.ai/)
2. Pull the required models:

```bash
ollama pull gemma2:2b
ollama pull llama3.2:3b
ollama pull mistral:7b
```

3. Start the Ollama service:

```bash
ollama serve
```

The service runs at `http://localhost:11434` by default.

## Getting Started

### Configuration

Windows power estimates scale against a nominal TDP constant in `main.py`:

```python
NOMINAL_TDP_W = 125.0  # adjust to your CPU's rated TDP in watts
```

macOS and Linux measure power directly and don't need this value.

### Running a Benchmark

`main.py` detects your OS automatically and runs all three models back-to-back:

```bash
cd src/
python main.py
```

On **macOS**, run with `sudo` for `powermetrics` to work:

```bash
sudo python main.py
```

On **Linux**, you may need `sudo` (or adjusted permissions) to read the RAPL sysfs counter.

If a results file for a given machine/model already exists, the script resumes from wherever it left off rather than starting over.

### Output

Results are written to `results/<hostname>_<model>.json`, one file per machine/model combination, each containing:
- Machine info: hostname, OS, CPU count, RAM
- Per-trial records for all 1,000 prompts (easy/medium/hard), including:
  - `tokens_out` — tokens generated
  - `wall_duration_s` — total request latency
  - `ollama_duration_s` — Ollama-reported generation time
  - `avg_power_w` — average power draw during the trial
  - `joules_total` / `joules_per_token` — energy cost, overall and normalized

## Benchmark Design

### Prompt Structure

Prompts are organized by difficulty tier in JSON format:

```json
{
  "tier": "easy",
  "prompts": [
    "What is the capital of France?",
    ...
  ]
}
```

### Key Metrics

- **Wall Duration:** End-to-end latency per trial
- **Power Draw:** Real-time average watts during generation (measured on macOS/Linux, estimated on Windows)
- **Energy per Token (J/t):** Total joules divided by tokens generated — the primary efficiency metric
- **Tokens per Second:** Throughput, used alongside J/t to characterize the throughput–efficiency tradeoff

## License

This project is licensed under the Apache 2.0 License. See [LICENSE](LICENSE) for details.

Copyright (c) 2026 Aaryan Karlapalem