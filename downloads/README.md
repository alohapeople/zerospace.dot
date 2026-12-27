# Downloads

### R286 for Apple Silicon · preproduction

Use the [guided installation](../README.md#install) or download the [release archive](https://github.com/alohapeople/zerospace.dot/releases/download/r286/ZeroSpace-R286-macos-arm64.tar.gz). The archive is about 353 MiB. Its SHA-256 digest is:

```text
fe2e32f4a353b102cef13283ae99e98e3f3eb0251ffdb2db6c61c337a66bb176
```

For updates, follow the [public Doctor procedure](../README.md#update). For a first installation only, verify the archive, extract it and run this command from the extracted `R286` directory:

```sh
/bin/sh ./zerospace-bootstrap-1.1.0.sh --source "$PWD" --expected-manifest-sha256 d28ee6c8793e315580c88c81f51790cde199ac70b2f0cb07d9be9ec4d47f243a --gui
```

### Component downloads

| Component | Version | Distribution |
| --- | --- | --- |
| EmbeddingGemma 2 | MLX INT8, 512-dimensional search | [ZeroSpace model releases](https://github.com/alohapeople/zerospace.dot/releases/tag/gemma2-int8-512-v1) |
| FFmpeg | 8.1.2-1, macOS arm64 | [Upstream binary](https://github.com/shaka-project/static-ffmpeg-binaries/releases/download/n8.1.2-1/ffmpeg-osx-arm64) |
| Whisper large-v3-turbo | MLX revision a4aaeec | [Pinned upstream files](https://huggingface.co/mlx-community/whisper-large-v3-turbo/tree/a4aaeec0636e6fef84abdcbe3544cb2bf7e9f6fb) |

The installer verifies the size and SHA-256 digest before using each download. It selects audio assets according to the Mac's capabilities. Check the [installer notices](../packaging/macos/release/THIRD_PARTY_NOTICES.md) for distribution details.

[Current release metadata](version.json) exposes the release ID and manifest SHA-256 for agent-assisted updates. The model archive's published digest is also recorded in the [embedding model lock](../packaging/macos/release/memory-embedding-lock.json).
