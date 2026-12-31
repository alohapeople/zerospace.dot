# Downloads

### R292 for Apple Silicon · preproduction

Use the [guided installation](../README.md#install) or download the [release archive](https://github.com/alohapeople/zerospace.dot/releases/download/r292/ZeroSpace-R292-macos-arm64.tar.gz). The archive is about 354 MiB. Its SHA-256 digest is:

```text
9eee439dff23490319af4aab7bf814d05479c6c1956eb9e0d70cba665eb3fd42
```

For updates, follow the [R292 update procedure](../README.md#update). For a first installation only, verify the archive, extract it and run this command from the extracted `R292` directory:

```sh
/bin/sh ./zerospace-bootstrap-1.1.0.sh --source "$PWD" --expected-manifest-sha256 57217dc1b6883ffea982154cdc216a25c8b27a060d24f5798655f6dd6fb81114 --gui
```

### Component downloads

| Component | Version | Distribution |
| --- | --- | --- |
| EmbeddingGemma 2 | MLX INT8, 512-dimensional search | [ZeroSpace model releases](https://github.com/alohapeople/zerospace.dot/releases/tag/gemma2-int8-512-v1) |
| FFmpeg | 8.1.2-1, macOS arm64 | [Upstream binary](https://github.com/shaka-project/static-ffmpeg-binaries/releases/download/n8.1.2-1/ffmpeg-osx-arm64) |
| Whisper large-v3-turbo | MLX revision a4aaeec | [Pinned upstream files](https://huggingface.co/mlx-community/whisper-large-v3-turbo/tree/a4aaeec0636e6fef84abdcbe3544cb2bf7e9f6fb) |

The installer verifies the size and SHA-256 digest before using each download. It selects audio assets according to the Mac's capabilities. Check the [installer notices](../packaging/macos/release/THIRD_PARTY_NOTICES.md) for distribution details.

[Current release metadata](version.json) exposes the release ID and manifest SHA-256 for agent-assisted updates. The model archive's published digest is also recorded in the [embedding model lock](../packaging/macos/release/memory-embedding-lock.json).
