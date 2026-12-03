# ZeroSpace for macOS

ZeroSpace connects Codex on your Mac to local tools and messaging. R230 is the current installer for Apple Silicon. Its minimum target is macOS 14. This candidate has been tested on an M1 running macOS 26.6.2.

## Install

Open the Codex desktop app and sign in to the profile you want to use. A confirmed ChatGPT Free or Go plan is currently unsupported for new installations. Run the installer as your own macOS user.

**With Codex**, paste this request:

> Install ZeroSpace on this Mac. Read https://github.com/alohapeople/zerospace.dot, follow the Install section and open the installation window for me.

**In Terminal**, run the following commands. They save the launcher in Downloads, verify the release and open the installation window.

```sh
mkdir -p "$HOME/Downloads" &&
curl -fL --proto '=https' --proto-redir '=https' https://raw.githubusercontent.com/alohapeople/zerospace.dot/main/install.sh -o "$HOME/Downloads/zerospace-install.sh" &&
/bin/sh "$HOME/Downloads/zerospace-install.sh"
```

Choose **Install** and follow the prompts. macOS may ask you to grant permissions for the services you choose. When you choose to continue onboarding, Zero starts setting up your shared Space and importing your ChatGPT memory report.

## Update

If you previously connected Dot, pair it again with Zero after updating. The new setup uses the cloud conversation **Zerospace Relay** for replies.

Run the same commands to update an existing installation directly to R230. The launcher submits the verified release to the installed Doctor and prints its receipt. Check progress with:

```sh
"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" doctor update --json
```

Keep the extracted release folder in Downloads until installation or recovery finishes. [Downloads, component versions and checksums](downloads/README.md).
