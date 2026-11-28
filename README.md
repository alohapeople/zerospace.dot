# ZeroSpace for macOS

ZeroSpace connects Codex on your Mac to local tools and messaging. This repository distributes the macOS installer and updates for Apple Silicon.

## Install

You need an Apple Silicon Mac running macOS 14 or later and the Codex desktop app. Sign in to the Codex profile you want to use. For a new installation the installer checks the active account. A confirmed Free or Go plan is currently unsupported.

Open the [downloads index](downloads/README.md) for the current installer and installation instructions. If you are using Codex, you can ask:

> Read the ZeroSpace downloads index in this repository. Check that this Mac meets the requirements, download the published installer, verify its checksum and open the installation window for me.

Choose **Install** in the window and follow the prompts. Run as your own macOS user. macOS may ask you to grant permissions for the services you choose. During initial onboarding you can choose to import a memory file you have generated and reviewed in ChatGPT.

## Updates

Use the same downloads index for a newer release. Keep the installed app and workspace in place. The installer recognizes the existing product and offers an update. On a managed installation, Codex can use the installed Doctor with the extracted release directory and the published manifest digest.

## Source

The installer source is in [packaging/macos](packaging/macos), with shared bootstrap modules in [src](src). The full product build also uses the ZeroSpace application source and the approved signed macOS permissions host. Release binaries and models are distributed separately from Git.
