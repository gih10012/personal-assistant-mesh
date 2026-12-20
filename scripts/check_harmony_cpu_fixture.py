#!/usr/bin/env python3
"""Read-only preflight for an explicitly pinned HarmonyOS ARM64 MNN text fixture."""
import argparse
import hashlib
import hmac
import json
import re
import sys
from pathlib import Path

REQUIRED = {"config.json", "llm_config.json", "llm.mnn", "llm.mnn.weight",
            "tokenizer.mtok"}
OPTIONAL = {"embeddings_bf16.bin"}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest key")
        result[key] = value
    return result


def check(manifest_path, model_dir, runtime):
    with manifest_path.open("rb") as f:
        manifest_bytes = f.read(16385)
    if len(manifest_bytes) > 16384:
        raise ValueError("manifest too large")
    manifest = json.loads(manifest_bytes, object_pairs_hook=unique_object)
    if (not isinstance(manifest, dict) or set(manifest) != {"schema", "profile", "sha256"}
            or type(manifest["schema"]) is not int or manifest["schema"] != 1
            or manifest["profile"] != "harmony-arm64-mnn-cpu-text"):
        raise ValueError("unexpected manifest schema or profile")
    hashes = manifest["sha256"]
    if (not isinstance(hashes, dict) or not (REQUIRED | {"runtime"}) <= hashes.keys()
            or not hashes.keys() <= (REQUIRED | OPTIONAL | {"runtime"})):
        raise ValueError("unexpected fixture signature")
    for name, digest in hashes.items():
        if not isinstance(digest, str) or re.fullmatch("[0-9a-f]{64}", digest) is None:
            raise ValueError("invalid SHA-256 pin")
        path = runtime if name == "runtime" else model_dir / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing or non-regular component: {name}")
        hasher = hashlib.sha256()
        with path.open("rb") as f:
            head = f.read(20)
            if not head:
                raise ValueError(f"empty component: {name}")
            # ELF64 little-endian ET_DYN and EM_AARCH64; not an OS ABI proof.
            if name == "runtime" and (len(head) != 20 or head[:7] != b"\x7fELF\x02\x01\x01"
                                      or head[16:20] != b"\x03\x00\xb7\x00"):
                raise ValueError("runtime is not an AArch64 ELF64 shared object")
            hasher.update(head)
            for block in iter(lambda: f.read(1024 * 1024), b""):
                hasher.update(block)
        if not hmac.compare_digest(hasher.hexdigest(), digest):
            raise ValueError(f"SHA-256 mismatch: {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-manifest", required=True, type=Path)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--runtime", required=True, type=Path)
    args = parser.parse_args()
    try:
        check(args.trusted_manifest, args.model_dir, args.runtime)
    except ValueError as exc:
        print(f"Preflight failed: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("Preflight failed: unable to read required input", file=sys.stderr)
        return 1
    print("Pinned fixture file integrity and ELF architecture passed; inference untested.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
