"""Generate a standalone unsigned Harmony diagnostic project; never sign or build."""
import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path

FIXTURE = ("config.json", "llm_config.json", "llm.mnn", "llm.mnn.weight", "tokenizer.mtok")
BUNDLE = "org.personalassistant.mesh.offlinediagnostic"
ICON = """<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128"><rect width="128" height="128" rx="26" fill="#172e40"/><path d="M24 65h20l10-22 16 44 12-22h22" fill="none" stroke="#8de3c8" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/></svg>"""
ABILITY = """import { UIAbility } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';
export default class EntryAbility extends UIAbility {
  onWindowStageCreate(stage: window.WindowStage): void { stage.loadContent('pages/Index'); }
  onForeground(): void { AppStorage.setOrCreate<boolean>('diagForeground', true); }
  onBackground(): void { AppStorage.setOrCreate<boolean>('diagForeground', false); }
  onDestroy(): void { AppStorage.setOrCreate<boolean>('diagForeground', false); }
}
"""
PAGE = """import { common } from '@kit.AbilityKit';
import { runBundledFixture } from 'libamita_mnn_diag.so';
@Entry
@Component
struct Index {
  @State message: string = 'This diagnostic uses only a bundled public text model.';
  @State running: boolean = false;
  @State finished: boolean = false;
  @StorageLink('diagForeground') @Watch('foregroundChanged') foreground: boolean = false;
  private generation: number = 0;
  foregroundChanged(): void { if (!this.foreground) { this.generation++; } }
  aboutToDisappear(): void { this.generation++; }
  async run(): Promise<void> {
    if (this.running || this.finished || !this.foreground) { return; }
    this.running = true;
    this.finished = true;
    const generation = ++this.generation;
    this.message = 'Running the fixed offline check.';
    try {
      const context = getContext(this) as common.UIAbilityContext;
      const result = await runBundledFixture(context.filesDir, context.resourceManager);
      if (this.foreground && generation === this.generation) {
        this.message = result.ok ? 'Passed. ' + result.elapsedMs.toString() + ' ms; process peak ' +
          result.processPeakRssKiB.toString() + ' KiB.' : 'Not validated: ' + result.reason;
      }
    } catch (_) {
      if (this.foreground && generation === this.generation) { this.message = 'Diagnostic unavailable.'; }
    } finally {
      this.running = false;
      if (generation !== this.generation) { this.message = 'Result discarded after leaving foreground.'; }
    }
  }
  build() {
    Column({space: 16}) {
      Text('AMITA Offline Diagnostic').fontSize(24)
      Text(this.message).fontSize(16)
      Button('Run once').enabled(!this.running && !this.finished && this.foreground).onClick(() => {
        this.run();
      })
    }.width('100%').padding(28)
  }
}
"""


def pinned(path, digest, elf=False):
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or path.is_symlink() or not path.is_file():
        raise ValueError(f"invalid pinned input: {path.name}")
    with path.open("rb") as f:
        if elf:
            head = f.read(20)
            if head[:7] != b"\x7fELF\x02\x01\x01" or head[16:20] != b"\x03\x00\xb7\x00":
                raise ValueError(f"not an AArch64 shared library: {path.name}")
            f.seek(0)
        actual = hashlib.file_digest(f, "sha256").hexdigest()
    if actual != digest:
        raise ValueError(f"pin mismatch: {path.name}")


def text(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def obj(root, name, value):
    text(root, name, json.dumps(value, indent=2) + "\n")


def stage(a):
    pinned(a.manifest, a.manifest_sha256)
    manifest = json.loads(a.manifest.read_text())
    if (manifest["profile"] != "harmony-arm64-mnn-cpu-text" or manifest["schema"] != 1 or
            set(manifest["sha256"]) != {*FIXTURE, "runtime"}):
        raise ValueError("unexpected diagnostic fixture schema/contents")
    pins = manifest["sha256"]
    for name in FIXTURE:
        pinned(a.model / name, pins[name])
    if sum((a.model / n).stat().st_size for n in FIXTURE) > 300_000_000:
        raise ValueError("fixture exceeds diagnostic budget")
    pinned(a.mnn, pins["runtime"], True)
    pinned(a.addon, a.addon_sha256, True)
    pinned(a.cpp, a.cpp_sha256, True)
    pinned(a.model_license, a.model_license_sha256)
    a.output.mkdir(mode=0o700)
    try:
        entry = a.output / "entry"
        for name, src in zip(("libamita_mnn_diag.so", "libMNN.so", "libc++_shared.so"),
                             (a.addon, a.mnn, a.cpp)):
            dest = entry / "libs/arm64-v8a" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        raw = entry / "src/main/resources/rawfile/mnn-fixture"
        raw.mkdir(parents=True)
        shutil.copyfile(a.model_license, raw.parent / 'Qwen-LICENSE')
        pinned(raw.parent / 'Qwen-LICENSE', a.model_license_sha256)
        for name in FIXTURE:
            shutil.copyfile(a.model / name, raw / name)
            pinned(raw / name, pins[name])
        obj(a.output, "AppScope/app.json5", {"app": {
            "bundleName": BUNDLE, "vendor": "AMITA Diagnostic", "versionCode": 1,
            "versionName": "0.0.1", "icon": "$media:app_icon", "label": "$string:app_name"}})
        obj(a.output, "AppScope/resources/base/element/string.json",
            {"string": [{"name": "app_name", "value": "AMITA Offline Diagnostic"}]})
        text(a.output, "AppScope/resources/base/media/app_icon.svg", ICON)
        obj(a.output, "build-profile.json5", {"app": {"signingConfigs": [], "products": [
            {"name": "default", "compileSdkVersion": "26.0.0", "compatibleSdkVersion": "26.0.0",
             "targetSdkVersion": "26.0.0", "runtimeOS": "HarmonyOS"}], "buildModeSet": [{"name": "debug"}]},
            "modules": [{"name": "entry", "srcPath": "./entry", "targets": [
                {"name": "default", "applyToProducts": ["default"]}]}]})
        obj(a.output, "oh-package.json5", {"name":"amita-offline-diagnostic", "version":"0.0.1",
                                          "modelVersion":"26.0.0", "dependencies":{}})
        obj(a.output,"hvigor/hvigor-config.json5", {"modelVersion":"26.0.0","dependencies":{}})
        for root, task in ((a.output, "appTasks"), (entry, "hapTasks")):
            text(root, "hvigorfile.ts", "import { " + task + " } from '@ohos/hvigor-ohos-plugin';\n" +
                "export default { system: " + task + ", plugins: [] };\n")
        obj(entry,"build-profile.json5", {"apiType":"stageMode","buildOption":{},"targets":[{"name":"default"}]})
        obj(entry,"oh-package.json5", {"name":"entry","version":"0.0.1","main":"",
            "dependencies":{"libamita_mnn_diag.so":"file:./src/main/cpp/types/libamita_mnn_diag"}})
        obj(entry,"src/main/cpp/types/libamita_mnn_diag/oh-package.json5",
            {"name":"libamita_mnn_diag.so","version":"0.0.1","types":"./index.d.ts"})
        text(entry,"src/main/cpp/types/libamita_mnn_diag/index.d.ts",
             (Path(__file__).parent/"types/libamita_mnn_diag/index.d.ts").read_text())
        obj(entry,"src/main/module.json5", {"module": {"name":"entry", "type":"entry", "deviceTypes":["phone"],
            "deliveryWithInstall":True,"installationFree":False,"mainElement":"EntryAbility",
            "pages":"$profile:main_pages","abilities":[{"name":"EntryAbility",
                "srcEntry":"./ets/entryability/EntryAbility.ets","label":"$string:app_name",
                "icon":"$media:app_icon","exported":True,"launchType":"singleton",
                "startWindowIcon":"$media:app_icon","startWindowBackground":"$color:start_window_background",
                "skills":[{"entities":["entity.system.home"],"actions":["action.system.home"]}]}]}})
        obj(entry,"src/main/resources/base/profile/main_pages.json",{"src":["pages/Index"]})
        obj(entry,"src/main/resources/base/element/color.json",
            {"color":[{"name":"start_window_background","value":"#FFFFFF"}]})
        text(entry,"src/main/ets/entryability/EntryAbility.ets",ABILITY)
        text(entry,"src/main/ets/pages/Index.ets",PAGE)
        print("Staged separate unsigned project, phone only, no requested OS permissions.")
    except BaseException:
        shutil.rmtree(a.output)
        raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("manifest", "model", "addon", "mnn", "cpp", "model-license", "output"):
        p.add_argument("--"+key, required=True, type=Path)
    for key in ("manifest", "addon", "cpp", "model-license"):
        p.add_argument("--"+key+"-sha256", required=True)
    stage(p.parse_args())


if __name__ == "__main__":
    main()
