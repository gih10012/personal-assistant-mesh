# HarmonyOS offline CPU fixture preflight

This check reads explicit local artifacts. It does not install, load a library,
download, run a model, or announce an AMITA capability.

Use an independently trusted manifest with schema 1, profile
`harmony-arm64-mnn-cpu-text`, and a `sha256` object. The keys are `runtime`,
`config.json`, `llm_config.json`, `llm.mnn`, `llm.mnn.weight` and
`tokenizer.mtok`; include `embeddings_bf16.bin` if the pinned export uses it.
Each value is the lowercase SHA-256 from the reviewed build/export, not a hash
accepted from an untrusted download alongside those files.

```sh
python3 scripts/check_harmony_cpu_fixture.py \
  --trusted-manifest approved-fixture.json --model-dir ./model --runtime ./libMNN.so
```

Use the [MNN exporter guide](https://github.com/alibaba/MNN/blob/master/docs/transformers/llm.md)
and [HarmonyOS build guide](https://github.com/alibaba/MNN/blob/master/docs/compile/engine.md).
A text-only candidate is the official
[Qwen2-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2-0.5B-Instruct) checkpoint
with a CPU-only OpenHarmony ARM64 MNN build. Pin the engine, exporter, model and
SDK revisions; check license and NOTICE terms for each separately. Keep all
required non-system shared libraries with the isolated product. The ELF check
cannot distinguish Android from OpenHarmony or validate transitive libraries,
compute backend, model compatibility or integrity of files outside the manifest.

Actual acceptance is one separately approved phone run using a fixed nonprivate
text prompt without a network connection. Record model/revision, observed backend,
elapsed time and memory. Do not count this preflight as that observation or claim
Pad or NPU support. Do not put the model or runtime in the shipping package.
