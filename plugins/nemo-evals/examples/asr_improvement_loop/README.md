<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# ASR improvement loop

Improve a speech-recognition model with one command. The loop scores the current model (the champion), finds the
conditions where it is weakest, generates text aimed at them, voices it with a TTS model, fine-tunes on the audio,
re-scores, and keeps the new model only if it is better. Every step is real: nothing in this example is a stub or a hook
you must fill in, apart from how you serve a speech LLM (see [Speech LLMs](#speech-llms-nemotron-transcribe)).

```text
        +-------------------------------------------------------------------+
        v                                                                   |
  score champion       weakest conditions      generate text                |
  (ASR error rate) --> (highest rate, enough --> (Data Designer)            |
  on the test set      reference words)              |                      |
                                                     v                      |
                                              overlap gate                  |
                                      (drop text that repeats a             |
                                       test or dev sentence)                |
                                                     |                      |
                                                     v                      |
  keep or reject  <-- score challenger <-- fine-tune <-- TTS voices the text|
  vs the champion     on the same set      (NeMo, on a    (several speakers,|
        |                                  GPU or Slurm)   16 kHz mono)     |
        +-- kept: the challenger is the new champion ------------------------+
```

By default the Customizer freezes the audio tower and does not document training on audio rows, so training runs outside Helix, with NeMo, and the result is registered
back in Helix as a new model. Scoring, generation and synthesis all go through Helix, so the champion and the challenger
are compared by the same evaluation job.

## What you need

- **A NeMo Helix platform** with the `models`, `files`, `inference-gateway`, `jobs`, `secrets`, `evals` and
  `data-designer` services, from a build that includes the `asr-error-rate` metric and `fileset://` audio support in the
  gateway. The evaluation job runs in the platform's Python environment, which needs `whisper-normalizer`. Without it
  the metric stops with an error that names the package; it never falls back to a weaker normalizer.
- **A GPU machine with NeMo** (3.0 or newer) for the speech service and for training. Beyond NeMo:
  `soundfile` and `soxr`; for the multilingual Magpie TTS tokenizer `jieba`, `pypinyin`, `pypinyin-dict` and
  `pyopenjtalk`; for training TDT models (Parakeet-TDT) `numba-cuda[cu12]`, because the TDT loss needs it.
- **A text model** served by a Helix provider, for Data Designer. Any provider that serves a chat model works.
- **A test set**: a JSONL file in a fileset with one row per clip, and the clips in the same fileset.

```json
{"audio": "clips/0001.wav", "text": "the reference transcript", "condition": "noisy"}
```

`condition` names the slice a row belongs to (noise level, accent, domain, speaker age). The loop works on the
conditions you label. Use a **separate dev set** to choose settings and keep the test set for a final check (see
[Choosing settings honestly](#choosing-settings-honestly)).

## Run it

1. **Start the speech service** on the GPU machine. It serves the model to improve and the TTS model behind
   OpenAI-style routes, on `127.0.0.1` only:

   ```bash
   python speech_service.py --port 8092 \
       --asr parakeet-tdt=nvidia/parakeet-tdt-0.6b-v2 \
       --tts magpie=nvidia/magpie_tts_multilingual_357m
   ```

   If the GPU reports a sticky error (an illegal memory access), the service exits at once, so a supervisor can
   restart it instead of leaving a service that fails every request.

2. **Register it as a Helix provider.** Helix then creates a model entity for each model it serves:

   ```bash
   nemo inference providers create speech --host-url http://127.0.0.1:8092/v1
   nemo wait inference provider speech
   ```

3. **Upload the test set** (a fileset with the clips and `manifest.jsonl`):

   ```python
   from nemo_helix_plugin.client.client import NemoClient
   from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose

   client = NemoClient.from_config()
   client.files.create_fileset(
       workspace="default",
       exist_ok=True,
       body=CreateFilesetRequest(name="speech-test", description="test clips", purpose=FilesetPurpose.DATASET),
   )
   for path in ("clips/0001.wav", "manifest.jsonl"):
       client.files.upload_file(workspace="default", name="speech-test", path=path, content=open(path, "rb").read())
   ```

4. **Run the loop:**

   ```bash
   python run.py \
       --base-model default/parakeet-tdt --base-checkpoint nvidia/parakeet-tdt-0.6b-v2 \
       --test-dataset default/speech-test#manifest.jsonl --audio-fileset default/speech-test \
       --generator-provider default/text-provider --generator-model your/text-model \
       --describe "noisy=a conversation in a noisy cafe" --describe "formal=a formal speech in a parliament" \
       --python /path/to/nemo-env/bin/python --scratch ./asr-loop --gpus 0 \
       --steps 100 --lr 1e-4 --per-condition 200 --weak-k 1 --max-iterations 2
   ```

   It prints one line per iteration, the rate of every condition before and after, and writes `asr-loop/report.json`.
   If a step fails, run the **same command again**: generated text, voiced clips and finished training are reused, and an
   interrupted training job continues from its checkpoint. The exit code is 0 when the loop finished (kept or
   rejected) and 1 when it stopped on an error.

`--describe CONDITION=TEXT` tells the text model what a condition means in plain words. Without it the model sees only
the condition's name, which is rarely enough to write targeted text.

## What each step decides

- **Score.** `ASRErrorRateMetric` reports `errors` and `units` per row. The rate of a set is `100 * sum(errors) / sum(units)`,
  so long utterances weigh more than short ones, and the same rule applies to each condition.
- **Weak conditions.** The `--weak-k` conditions with the highest rate, ignoring any with fewer than `--min-units`
  reference words: a rate over a few words is noise.
- **Overlap gate.** A generated text is dropped if it shares a run of `--overlap-n` (default 5) words with a protected
  transcript, ignoring case and punctuation. The gate protects the evaluation set and every `--also-protect` file, so
  give it the transcripts of **every** set you judge models on. It runs before synthesis, so no audio is made for text
  that leaks. It is deliberately simple: it stops the loop training on its test set, and does not measure similarity.
- **Synthesis.** Each text is voiced by one of several speakers in turn (`--speakers`), as 16 kHz mono 16-bit WAV. A text
  that fails is reported and skipped; the loop trains on the rest. If nothing can be voiced the loop stops with an error.
- **Training.** `train_asr.py` fine-tunes the model with the encoder frozen (`--train-encoder` also trains it). It saves a
  checkpoint every 25 steps, and every attempt passes `--resume`, so a timed-out or failed job continues from its last
  checkpoint, in this run or the next.
- **Keep or reject.** The challenger is kept only if the overall rate improves by at least `--min-improvement` points and
  no condition with at least `--min-units` reference words gets worse by more than `--max-condition-regression` points.
  A rejected challenger ends the loop; a kept one becomes the champion and the next iteration starts from it.

The thresholds are defaults chosen for this example, not values taken from a benchmark. Set them for your data.

## Choosing settings honestly

A fixed threshold on the difference of two error rates measures noise when the test set is small. The standard error of
a word error rate near 7% over 2,000 words is about 0.5 points, larger than the 0.1-point default threshold and larger
than most gains a small fine-tune produces. Two habits keep the result honest:

- **Use a dev set to choose settings** (learning rate, steps, amount of data) and look at the test set once, at the end.
  Tuning against the test clips until a run passes fits the test set, and the gain will not reproduce.
- **Turn on the bootstrap guard** with `--bootstrap-confidence 0.95`. It resamples the evaluation rows, the same rows for
  both models, and keeps the challenger only if the interval of the change excludes zero. It is off by default; the plain
  threshold stays the default so you can choose. At a few hundred clips it will rarely keep a challenger, which is the
  correct answer when the evidence is that thin.

## Where training runs

**Local (default).** `--launcher local --gpus 0` runs `train_asr.py` as a subprocess on this machine.

**Slurm.** `--launcher slurm` copies the job directory to a login node with rsync over an ssh command you choose
(`--ssh`), submits an `sbatch` script, polls it, cancels it past its time limit, and copies the results back.
Nothing about a cluster is built in:

```bash
python run.py ... --launcher slurm --ssh "ssh -J jump" --slurm-host login.example.com --slurm-dir /shared/asr-loop \
    --sbatch-option account=myteam --sbatch-option qos=short --sbatch-option partition=batch --sbatch-option gres=gpu:1 \
    --slurm-prefix "srun --container-image=/shared/nemo.sqsh --container-workdir={remote}" \
    --python python3 --timeout-minutes 110 --max-queue-minutes 60
```

`--slurm-prefix` goes before the command, for clusters that run jobs in containers; `{remote}` is the job directory.
`--no-fetch` leaves a large result on the cluster. Training checkpoints are removed after a successful run.

## Speech LLMs (Nemotron Transcribe)

`--model-family salm` trains a speech LLM such as Nemotron-3.5-Transcribe with the public
[NeMo Speech fine-tuning toolkit](https://github.com/NVIDIA-NeMo/Speech/tree/main/examples/speechlm2/finetuning), through
`train_salm.py`: `make_ft_config.py` derives the training YAML from the checkpoint's own `config.json`, `run_training.py`
trains LoRA adapters (the LLM and the speech encoder stay frozen unless `--train-encoder`) after a checkpoint coverage
preflight and a smoke test, and `export_checkpoint.py` merges the adapters into a directory vLLM can serve. For
Nemotron-3.5-Transcribe-30B-A4B the derived configuration is LoRA with dim 32 and alpha 64 on the attention, MLP and
projection layers, AdamW at 1e-4, `bf16-true`, prompt `Transcribe the following audio.`.

Two things differ from the Parakeet path, and you provide both:

- **Hardware.** The model has about 34B parameters (about 68 GB in bf16). A single device cannot train it; use a node with
  several large GPUs and the multi-GPU settings of the toolkit.
- **Serving.** The speech service serves NeMo ASR models only. A trained speech LLM is served by vLLM with the NeMo SpeechLM
  plugin, as its model card describes. `--register-command "..."` is run with `{name}` and `{path}` filled in after
  training; it must make that directory servable and register it as a Helix provider, and the loop then waits until
  Helix lists the model linked to a provider.

```bash
python run.py --model-family salm --salm-toolkit /path/to/NeMo-Speech \
    --base-model default/nemotron-transcribe --base-checkpoint /path/to/exported-checkpoint \
    --register-command "/path/to/serve_and_register.sh {name} {path}" ...
```

## Files

- `run.py`: the one-command runner and its options. `run_loop.py`: the control flow and `HelixPlatform`.
- `loop_steps.py`: the pure steps: scoring by condition, weak conditions, the overlap gate, the decision, the bootstrap.
- `speech_service.py`: the speech service (ASR, TTS, loading a trained checkpoint at runtime).
- `synthesize.py`: voices text through the gateway and stores clips and a manifest in a fileset.
- `train_asr.py`, `train_salm.py`: the training scripts. `asr_trainer.py`: the trainer step, resumes and registers.
- `launchers.py`: the local and Slurm launchers.

## Limits and known issues

- **Small sets decide little.** See above. Results below are real and mostly within noise.
- **The speech service decodes without CUDA graphs.** With NeMo's CUDA-graph decoding on, using one model after a second
  had been loaded into the same process ended in an illegal memory access. The service turns graphs off for every model.
- **Serving a speech LLM is yours to wire** (`--register-command`), and the toolkit's checkpoints are large (tens of GB).
- **Audio over 50 MiB** is not inlined by the gateway from a fileset (see the Run Speech Recognition Models tutorial).

## Tests

```bash
uv run pytest plugins/nemo-evals/tests/test_asr_improvement_loop_*.py
```

The tests run the real control flow against fakes, the launchers against real subprocesses (Slurm against shell
stand-ins for `ssh`, `rsync` and Slurm), the speech service over real HTTP with fake models, and the Nemotron path against
a fake toolkit that really runs as subprocesses. The speech-service route tests need `soundfile` and `soxr`.

## Verified runs

Every run below used a real NeMo Helix platform, a real speech service or model server on GPU, a hosted text model for
Data Designer, Magpie TTS, real training, and real Helix evaluation jobs with the `asr-error-rate` metric. The data are
public corpora (AMI, LibriSpeech dev-other, VoxPopuli): a 300-clip test set with three conditions, and a 200-clip dev set
with two, disjoint from it. Settings were chosen on the dev set; the test set was looked at twice (see below).

| Model | Training ran on | Evaluated on | Champion | Challenger | Decision |
|---|---|---|---|---|---|
| Parakeet-TDT-0.6B-v2 | local GPU | test, 60 sentences, lr 1e-4, 100 steps | 6.37% | 6.64% | rejected |
| Parakeet-TDT-0.6B-v2 | local GPU | dev, 300 sentences, lr 1e-5 / 3e-5 / 1e-4 | 7.62% | 7.65% / 7.59% / 7.44% | rejected / rejected / kept |
| the lr 1e-4 candidate, looked at once | | test | 6.37% | 6.58% | worse: the dev gain did not generalise |
| Parakeet-TDT-0.6B-v2 | Slurm, 1 A100, 3 min 47 s | dev, 150 sentences | 7.62% | 7.53% | rejected (gain 0.09 < 0.1) |
| Parakeet-CTC-0.6B (a CTC decoder) | local GPU | dev, 150 sentences | 9.56% | 9.62% | rejected |
| Nemotron-3.5-Transcribe-30B-A4B | a cluster, 8 H100, 20 min for 30 steps | dev, 100 sentences | 8.03% | 8.36% | rejected |
| a deliberately weakened Parakeet (keep-path test), iteration 1 | local GPU | dev, 300 sentences | 9.03% | 8.21% | **kept** |
| the same, iteration 2, from the new champion | local GPU | dev, 300 sentences | 8.21% | 9.03% | rejected: ami_dev 8.06% to 9.50% |

How to read this:

- **Nothing here is a claimed improvement of a good model.** Every difference on a good model is within the noise of the
  sets (a standard error of about 0.5 points), and the one dev gain that was kept did not hold on the test set. The
  Parakeet-v2 and Nemotron checkpoints are strong; a small fine-tune on synthetic speech does not beat them reliably.
- **The weakened-champion row is a mechanics test.** It shows keep, promote and a second iteration from the new champion on a
  model that really is weaker (it was fine-tuned on clips with shuffled transcripts, on purpose). It says nothing about
  Parakeet-v2.
- **The decision rule did its job in both directions:** it rejected challengers that were not clearly better, and it
  rejected one whose overall rate looked fine but that regressed a condition by more than the allowed amount.

Edge cases, each a real run: no weak condition (the iteration ends, nothing trained, exit 0); every generated text removed
by the overlap gate (nothing voiced, nothing trained, exit 0); TTS failing for half the rows (20 of 40 skipped and
reported, training on the rest); a training timeout (exit 1, checkpoint kept) followed by the same command, which resumed
from the checkpoint and finished; a rerun of a finished iteration (text, clips and checkpoint reused, nothing retrained).

The Nemotron run used a team's cluster pipeline, passed in with `--train-script` and `--register-command`, because the
public toolkit path (`--model-family salm` with `train_salm.py`) needs hardware and a vLLM serving setup of your own. That
path was exercised with the real config derivation for the model and with a fake toolkit that runs as real subprocesses, and
was not trained end to end.

### Models with their own request format

`--asr-prompt`, `--audio-first` and `--inference-param KEY=JSON` set the instruction, the order of the clip and the
instruction, and extra inference parameters. vLLM-specific request fields go in `extra_body` (the evaluator's OpenAI client
does not accept them as top-level arguments). Nemotron-3.5-Transcribe was evaluated with the clip first, its documented
verbatim-transcript instruction, `max_tokens=256`, and
`--inference-param 'extra_body={"chat_template_kwargs": {"enable_thinking": false}}'`.
