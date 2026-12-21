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

## Verified upstream runtime option

The [Alibaba MNN 3.6.0 Harmony ARM64 CPU asset](https://github.com/alibaba/MNN/releases/expanded_assets/3.6.0)
is a small alternative to building MNN for the first isolated diagnostic.
The release archive is `mnn_3.6.0_harmony_arm64_cpu.zip`, with GitHub's
published SHA-256
`6c0a30b21eb05e250e2f2a896e14b6102220735bce9d1b7b1a67d12ed62836f2`.
The downloaded archive matched this digest. Static ELF inspection of
`libMNN.so` confirmed AArch64 ELF64 and exported `Llm::createLLM` and
`Llm::response`; no library code was executed.
Its direct dependencies are `libhilog_ndk.z.so`, `libc++_shared.so`
(which was not in the archive), and `libc.so`. Use the matching
OpenHarmony C++ runtime supplied by the appropriate SDK/packaging flow;
do not copy Android's runtime into a HarmonyOS HAP.

The archive does not provide a matching text model, an AMITA bridge,
or an installable diagnostic HAP. It does not establish runtime/device
compatibility. Keep the upstream release and licenses outside the
shipping app until the packaging and release scope are reviewed.

## Standalone diagnostic source

`apps/harmonyos/diagnostics/mnn-cpu` is not imported by the app or its build
profiles. Configure that directory with the official Harmony ARM64 CMake
toolchain, `OHOS_ARCH=arm64-v8a`, the exact 3.6.0 source headers, and the verified
runtime path via `MNN_SOURCE` and `MNN_LIBRARY`. Preserve the matching SDK
C++ runtime. The executable is for a separately authorized developer diagnostic,
not a distributable app. Build/link and run it only in the approved environment.
The sole argument is the local model config in the preflight-verified fixture.
The fixed public prompt runs once; requested backend, elapsed wall time and peak
RSS are reported without including generated text. A requested CPU setting is
not board telemetry. Acceptance also checks externally that the device was
offline, that runtime provenance matches, and that the output marker passed.
Do not use shell or debugger access that was not already authorized.

### Verified target link

The standalone executable was cross-linked with the official OpenHarmony
5.0.0.71 Linux native SDK and inspected MNN 3.6.0 monolithic library. The
official SDK archive matched its published SHA-256. Use
`-DOHOS_ARCH=arm64-v8a -DOHOS_STL=c++_shared`. If using a separately
qualified split MNN build, pass its matching LLM library explicitly as
`MNN_LLM_LIBRARY`; the official monolithic package doesn't need it.
Static inspection verified AArch64 ELF64, musl target loader, MNN/shared
C++ linkage, and no embedded build-host library path. The build output
SHA-256 was
`e487d6b6239003888067286af532127ed088f8b6adac462a87821234e8b64f5c`.
That hash records the inspected artifact, not universal reproducibility.

Remaining acceptance inputs are a compatible local text-model export,
a separately approved device diagnostic launch route, and one actual
offline execution. Target linking alone does not prove installation,
CPU execution, correct output, or supported real-device policy.

### Verified same-version model export

Qwen2-0.5B-Instruct revision `c540970f9e29518b1d8f06ab8b24cba66ad77b6d`
was verified against the publisher's safetensors SHA-256 and exported offline
with MNN 3.6.0 at `cc20f672af9e177e2fa338c332dc097de2fc9264`. The target
was MNN, HQQ 4-bit, block 64. The same-tag standalone converter was built
from source using `-DMNN_BUILD_CONVERTER=ON -DCMAKE_CXX_EXTENSIONS=OFF`;
its Linux executable reported version 3.6.0 and a non-executable GNU stack.
No executable-stack settings were changed. The independently pinned
PyTorch CPU / ONNX / Transformers conversion ran in a scratch Python 3.12
environment, not the system interpreter.

The actual five deployment files total 282,846,651 bytes. Their manifest and
the inspected ARM64 runtime passed the preflight command above. The manifest
SHA-256 for this export is
`ba39c9e859e99d7041bdfd827f7c6d3ad93a8ee37dea071ae049bacc282b7eed`.
Provenance logs and generated model files were not committed. No device
loaded the model; offline output and resource measurements remain unverified.

### App-native alternative after retail shell denial

The single approved retail phone shell launch was denied (126); no model
ran. Do not repeat it or change device policy. The standalone diagnostic
directory now has an opt-in CMake target: `-DAMITA_DIAG_APP_ADDON=ON`
builds `libamita_mnn_diag.so`, not an executable. It was linked with the
official ARM64 OpenHarmony NDK against N-API, MNN 3.6.0 and matching shared
C++; static inspection verified no host RUNPATH. This does not prove app
loading, installability, phone inference, or device entitlement.

Use this only in a separately built, signed, unprivileged diagnostic app
with its own identity/profile. No shipping AMITA target imports it.
`stage_debug_app.py --help` lists the inputs for generating the standalone
project. Supply the already reviewed five-file model manifest, exact model
license, addon and matching C++ runtime by independently trusted SHA-256.
The tool verifies pins and AArch64 headers before staging; it requires an
unused output path and never opens a real app or device.

The only app entry reads the packaged fixed model files as raw resources.
It streams the exact allowed filenames with a cumulative 300 MB bound
into a fresh app-private directory for the duration of the single fixed
prompt. A signed HAP protects the packaged model bytes. The input
`context.filesDir` and `context.resourceManager` come from the diagnostic
app, never a task or an external URI. There is no shell, network permission,
device-control or generic text inference API. The native work queue is
single-flight and normally removes only its uniquely created fixture
directory on return. On abrupt app termination, that cleanup is not proven.
`processPeakRssKiB` is the app process high-water mark, not a model-only sample.
Leaving the view discards the result; it does not cancel running inference.

Staging was exercised with the actual 282,846,651-byte model and the
ARM64 addon was linked against the public raw-resource API. The resulting
standalone staging tree had phone-only target, empty signing and no
requested runtime permissions. Commercial API 26 ArkTS/Hvigor build,
independent signing eligibility and authorized phone execution are still
unverified. No HAP, libraries or model files are committed here.

### Commercial API 26 unsigned package

The isolated diagnostic project was built using the official commercial
Linux CLT 26.0.0.851 (archive SHA-256
`ab604bd92721d5cbcafd154e6461d46b9f1b105e7b89eab04a9d046681198082`),
bundled Node/Hvigor, and JDK 21. The build used an empty HOME, a separate
network namespace, local dependencies, and `enableSignTask=false`.
All 34 work items executed with no cached up-to-date tasks; compiled ArkTS,
packaging and the packaging check passed. The compiler warned about the
deprecated context accessor and potentially throwing window launch call.

The unsigned package was 288,507,403 bytes, SHA-256
`6aad2c5aeca1d7aeaf4ddc05a0af7af1f7799b8d512405b2ec52c9d9845590f2`.
ZIP integrity, the compiled ArkTS module, the exact three ARM64 libraries,
and all five model hashes were checked in the actual package.
The packaged module has the independent bundle identity
`org.personalassistant.mesh.offlinediagnostic`, phone only, no requested
OS permissions. No certificate, provisioning profile, signing operation,
distribution, installation or device execution was performed. The artifact
stays private; only this record and source belong in the repository.
