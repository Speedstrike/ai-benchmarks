import json
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import psutil
import requests

MODELS = ["gemma2:2b", "llama3.2:3b", "mistral:7b"]
TRIAL_COUNTS = {"easy": 250, "medium": 500, "hard": 250}
OLLAMA_URL = "http://localhost:11434/api/generate"
PROMPT_DIR = Path(__file__).parent.parent / "prompts"
RESULTS_DIR = Path(__file__).parent.parent / "results"
MAX_TOKENS = 1 << 0xB
MACHINE_NAME = socket.gethostname()

SAMPLE_INTERVAL_MS = 100
NOMINAL_TDP_W = 125.0
RAPL_ENERGY_PATH = "/sys/class/powercap/intel-rapl:0/energy_uj"

SAMPLE_HEADER_RE = re.compile(r"\*\*\* Sampled system activity")
CPU_POWER_RE = re.compile(r"^CPU Power:\s*([\d.]+)\s*mW", re.MULTILINE)
GPU_POWER_RE = re.compile(r"^GPU Power:\s*([\d.]+)\s*mW", re.MULTILINE)
ANE_POWER_RE = re.compile(r"^ANE Power:\s*([\d.]+)\s*mW", re.MULTILINE)


def load_prompts(tier):
    path = PROMPT_DIR / f"{tier}.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)["prompts"]


def power_command():
    match platform.system():
        case "Darwin":
            return [
                "powermetrics",
                "--samplers", "cpu_power,gpu_power,ane_power",
                "-i", str(SAMPLE_INTERVAL_MS),
            ]
        case "Windows":
            return [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                f"while($true) {{ "
                f"$u = (Get-Counter '\\Processor Information(_Total)\\% Processor Utility')"
                f".CounterSamples.CookedValue; "
                f"[math]::Round($u * {NOMINAL_TDP_W} / 100, 3); "
                f"Start-Sleep -Milliseconds {SAMPLE_INTERVAL_MS} }}"
            ]
        case "Linux":
            interval_s = SAMPLE_INTERVAL_MS / 1000
            return [
                "bash", "-c",
                f"last=$(cat {RAPL_ENERGY_PATH}); "
                f"while true; do "
                f"sleep {interval_s}; "
                f"now=$(cat {RAPL_ENERGY_PATH}); "
                f"echo \"scale=3; ($now - $last) / 1000000 / {interval_s}\" | bc; "
                f"last=$now; "
                f"done"
            ]
        case _:
            raise RuntimeError(f"Unsupported platform: {platform.system()}")


class PowerMonitor:
    def __init__(self):
        self._proc = None
        self._reader_thread = None
        self._running = False
        self._samples = []
        self._buffer_lines = []
        self._lock = threading.Lock()
        self._saw_gpu_field = False
        self._saw_ane_field = False

    def start_stream(self):
        self._running = True

        try:
            self._proc = subprocess.Popen(
                power_command(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except (FileNotFoundError, PermissionError) as e:
            self._proc = None
            raise RuntimeError(
                f"Failed to launch power backend: {e}. "
                f"Are you running this script with sudo/admin?"
            ) from e

        if self._proc.poll() is not None:
            self._proc = None
            raise RuntimeError(
                "power backend exited immediately. Run this script with sudo "
                "(sudo python3 main.py) -- powermetrics/RAPL need root to sample."
            )

        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self._lock:
                if self._samples:
                    return
            time.sleep(0.1)
        raise RuntimeError("power backend produced no samples within 5s of starting.")

    def stop_stream(self):
        self._running = False
        if self._proc:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        if self._reader_thread:
            self._reader_thread.join(timeout=2)
        self._flush_buffer()

    def watts_for_window(self, t_start, t_end):
        with self._lock:
            in_window = [
                (cpu, gpu, ane)
                for ts, cpu, gpu, ane in self._samples
                if t_start <= ts <= t_end
            ]
        if not in_window:
            return 0.0, 0
        totals = [cpu + gpu + ane for cpu, gpu, ane in in_window]
        return sum(totals) / len(totals), len(in_window)

    @property
    def saw_gpu_field(self):
        return self._saw_gpu_field

    @property
    def saw_ane_field(self):
        return self._saw_ane_field

    def _read_loop(self):
        if self._proc is None or self._proc.stdout is None:
            print("[PowerMonitor] _read_loop started with no live process -- aborting.")
            return
        for line in self._proc.stdout:
            if not self._running:
                break
            match platform.system():
                case "Darwin":
                    if SAMPLE_HEADER_RE.search(line):
                        self._flush_buffer()
                        self._buffer_lines = [line]
                    else:
                        self._buffer_lines.append(line)
                case _:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        watts = float(line)
                    except ValueError:
                        continue
                    with self._lock:
                        self._samples.append((time.monotonic(), watts, 0.0, 0.0))
        self._flush_buffer()

    def _flush_buffer(self):
        if not self._buffer_lines:
            return
        block = "".join(self._buffer_lines)
        self._buffer_lines = []

        cpu_m = CPU_POWER_RE.search(block)
        gpu_m = GPU_POWER_RE.search(block)
        ane_m = ANE_POWER_RE.search(block)

        if not cpu_m:
            return

        cpu_w = float(cpu_m.group(1)) / 1000.0
        gpu_w = float(gpu_m.group(1)) / 1000.0 if gpu_m else 0.0
        ane_w = float(ane_m.group(1)) / 1000.0 if ane_m else 0.0

        if gpu_m:
            self._saw_gpu_field = True
        if ane_m:
            self._saw_ane_field = True

        with self._lock:
            self._samples.append((time.monotonic(), cpu_w, gpu_w, ane_w))


def run_inference(model, prompt):
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {"num_predict": MAX_TOKENS},
    }
    start = time.perf_counter()
    response = requests.post(OLLAMA_URL, json=payload, timeout=300)
    end = time.perf_counter()
    response.raise_for_status()
    data = response.json()
    return {
        "tokens_out": data.get("eval_count", 0),
        "ollama_duration_s": data.get("eval_duration", 0) / 1e9,
        "wall_duration_s": end - start,
    }


def warmup(model):
    requests.post(
        OLLAMA_URL,
        json={"model": model, "prompt": "hi", "stream": False, "options": {"num_predict": 1}},
        timeout=60,
    )


def check_power_backend(monitor):
    time.sleep(2)
    avg_w, n = monitor.watts_for_window(0.0, time.monotonic())

    if n == 0:
        print("[FATAL] power backend produced zero usable samples.")
        print("Make sure you launched this script with sudo/admin.")
        sys.exit(1)

    match platform.system():
        case "Darwin":
            if not monitor.saw_gpu_field:
                print("[FATAL] 'GPU Power:' field never appeared in powermetrics output.")
                print("This means power totals would silently be CPU-only again.")
                print("Run manually to inspect the real field names for this macOS version:")
                print("  sudo powermetrics --samplers cpu_power,gpu_power,ane_power -n 3 -i 500")
                sys.exit(1)
            if not monitor.saw_ane_field:
                print("[WARN] 'ANE Power:' field never appeared -- proceeding with CPU+GPU only.")

    print(f"[startup check] power backend OK: {avg_w:.3f} W avg over {n} samples")


def run_benchmark():
    RESULTS_DIR.mkdir(exist_ok=True)

    ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
    cpu_count = psutil.cpu_count(logical=False)
    os_label = f"{platform.system()} {platform.release()}"

    monitor = PowerMonitor()
    monitor.start_stream()
    check_power_backend(monitor)

    try:
        for model in MODELS:
            model_slug = model.replace(":", "-").replace(".", "-")
            machine_slug = re.sub(r"[^a-zA-Z0-9]", "", MACHINE_NAME)
            output = RESULTS_DIR / f"{machine_slug}_{model_slug}.json"

            if output.exists():
                with open(output, encoding="utf-8") as f:
                    results = json.load(f)
            else:
                results = {
                    "machine": MACHINE_NAME,
                    "os": os_label,
                    "cpu_count": cpu_count,
                    "ram_gb": ram_gb,
                    "model": model,
                    "easy": [],
                    "medium": [],
                    "hard": [],
                }

            warmup(model)

            for tier, count in TRIAL_COUNTS.items():
                already_done = len(results.get(tier, []))
                if already_done >= count:
                    print(f"  {tier}: already have {already_done}/{count} trials, skipping")
                    continue

                pool = load_prompts(tier)
                remaining = pool[already_done:count]

                print(f"  {tier} ({already_done}/{count} done, {len(remaining)} remaining)")

                for offset, prompt in enumerate(remaining, 1):
                    trial = already_done + offset
                    try:
                        print(f"    trial {trial}/{count}")

                        t0 = time.monotonic()
                        result = run_inference(model, prompt)
                        t1 = time.monotonic()

                        power, n_samples = monitor.watts_for_window(t0, t1)

                        if power <= 0 or n_samples == 0:
                            raise RuntimeError("No power samples collected")

                        duration = result["wall_duration_s"]
                        tokens = result["tokens_out"]
                        joules = power * duration
                        joules_per_token = joules / tokens if tokens > 0 else 0

                        results[tier].append({
                            "trial_id": trial,
                            "prompt_preview": prompt[:80],
                            "tokens_out": tokens,
                            "wall_duration_s": round(duration, 3),
                            "ollama_duration_s": round(result["ollama_duration_s"], 3),
                            "avg_power_w": round(power, 3),
                            "power_sample_count": n_samples,
                            "joules_total": round(joules, 4),
                            "joules_per_token": round(joules_per_token, 6),
                            "timestamp": datetime.now().isoformat(),
                        })

                        with open(output, "w", encoding="utf-8") as f:
                            json.dump(results, f, indent=2)

                    except Exception as e:
                        print(f"[ERROR] {tier} trial {trial}: {e}")
    finally:
        monitor.stop_stream()


if __name__ == "__main__":
    if platform.system() not in {"Darwin", "Linux", "Windows"}:
        print("This benchmark only supports macOS, Linux, and Windows.")
        sys.exit(1)

    try:
        response = requests.get("http://localhost:11434/api/tags", timeout=5)
        installed = [m["name"] for m in response.json().get("models", [])]
        missing = [m for m in MODELS if not any(m in im for im in installed)]
        if missing:
            for m in missing:
                print(f"model not found: {m} -- run: ollama pull {m}")
            sys.exit(1)
    except Exception:
        print("ollama is not running -- start it with: ollama serve")
        sys.exit(1)

    run_benchmark()