# ZeroSpace for macOS

ZeroSpace connects Codex on your Mac to local tools and messaging. R221 is the current installer for Apple Silicon. Its minimum target is macOS 14. This candidate has been tested on an M1 running macOS 26.6.2.

R221 improves iMessage and WhatsApp reply handling for large conversation items and updates the instructions for pairing Dot with Zero.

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

Choose **Install** and follow the prompts. macOS may ask you to grant permissions for the services you choose. During onboarding you can import a memory file you have generated and reviewed in ChatGPT.

## Update

Run the same commands to update directly from R219 or R220 to R221. If ZeroSpace is installed, the launcher submits the verified release to the installed Doctor and prints its receipt. Check progress with:

```sh
"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" doctor update --json
```

Keep the extracted release folder in Downloads until installation or recovery finishes. [Downloads, component versions and checksums](downloads/README.md).

## Installer source

The [macOS installer](packaging/macos) uses [shared bootstrap modules](src). To rebuild the standalone installer from this checkout with Python 3.13:

```sh
python3.13 -B -c 'from pathlib import Path; import sys; sys.path.insert(0, "packaging/macos"); from build_release import make_zipapp; make_zipapp(Path.cwd(), Path("zerospace-installer.pyz"))'
```

The full product build also uses the application source and the approved signed macOS permissions host.
