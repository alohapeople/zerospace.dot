# ZeroSpace third-party notices source

The release builder replaces this source inventory with a generated, versioned
`THIRD_PARTY_NOTICES-<version>.txt`. It must include every Python wheel, the
Python and Node distributions, every npm lock entry, FFmpeg and the Whisper
model source. An unclassified package blocks release generation.

Known distribution blockers remain explicit:

- `libsignal@6.0.0`: GPL-3.0 obligations require review before public distribution.
- bundled libvips: LGPL/bundled obligations require review before public distribution.
- `mlx-community/whisper-large-v3-turbo`: upstream metadata does not declare a license.
- the selected FFmpeg binary is vendor-direct and must not be re-hosted by ZeroSpace.

