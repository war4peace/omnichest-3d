# OmniChest 3D

OmniChest 3D is a complex tool for managing your 3D models libraries. It runs on your own server, turns the
archives you download into tidy libraries, and displays every model in your web browser.

![The pack list, with a picture for each pack](docs/manual/pictures/finding-packs.webp)

## What it does

- **Imports downloads.** It unpacks ZIP, RAR and 7z archives, tidies their names
  and puts each pack in the category you choose. It recognizes downloads you
  already have.
- **Shows many model formats.** It recognizes 78 kinds of model file and opens 26 of
  them in a 3D viewer in the browser, among them STL, 3MF, OBJ, FBX, STEP, Blender and
  CHITUBOX. Slicer projects (e.g. `.3mf` files) are displayed using their embedded colors.
  See [Model formats](docs/manual/model-formats.md).
- **Finds what you are looking for**, by name, category, tag, model filename, and more.
- **Cleans up a library.** It finds duplicates, junk and damaged files, generates reports, and
  changes nothing until you say so.
- **Opens models in your local slicer** directly from the browser, using a small helper. Supports Windows,
  Linux and Mac operating systems.
- **Monitors your printers** that run Klipper with Moonraker, and links each print
  to its model.
- **Matches filaments.** It compares the colors of a project with the filaments you
  keep in [Spoolman](https://github.com/Donkie/Spoolman).

Your models remain organized by files and folders. You can also open them without the tool.

## Install

OmniChest 3D is a Docker image for Unraid and for any other Linux computer with a
64-bit Intel or AMD processor. [Installing](docs/manual/installing.md) shows each
step.

OmniChest 3D is made for a private network. Do not open the tool to the internet: see
[Accounts](docs/manual/accounts.md).

After the installation, the core functionality needs no internet access, and the tool
sends no data outside your network: see
[Internet access](docs/manual/installing.md#internet-access).

## Learn more

- [The manual](docs/manual/README.md) covers all aspects and functionalities of the tool.
- [architecture.md](architecture.md) explains how the tool works, for whoever
  wants to change it.
- [Developer notes](docs/developer-notes.md) explain how to run the tool from its
  source, and how to change it.
- [Third-party software](docs/third-party.md) lists the software the tool uses, with
  its licenses.
- [The change list](CHANGELOG.md) says what is new in each version, and
  [the roadmap](docs/roadmap.md) lists the planned features.
- [Reporting problems and contributing](CONTRIBUTING.md) explains how to report a
  problem, suggest a feature or offer a code change.

## About this project

OmniChest 3D was built with the help of [Claude Code](https://claude.com/claude-code), an AI
assistant for programming.

Note: I have been working in the IT industry since the mid-1990s, and have dabbled in programming using a wide variety of programming languages, from BASIC to the most recent frameworks. With that being said, I have never become proficient in any of them, choosing to know just enough of the basics. I have, instead, specialized on other IT branches, which ultimately enabled me to efficiently manage teams of developers and beyond. As such, while Claude Code wrote all the code in this tool, the ideas, software architecture and management of the aspects and functionalities of the tool belong to me. This project took around 6 months of development and iterations to reach this phase, where it's stable and ready for a public release. During this time, I have used the tool on my own 3D model libraries, trusting it to manage all my 3D models, without a hitch. 

While certain small bugs are unavoidable, I have worked hard to find and fix every "dangerous" bug I could (bugs which might cause data loss). Supporting Macs, for example, required me to buy Apple hardware using my own money, which is a sign of my dedication to further developing this tool.

The tool is actively developed, with many future features and a clear roadmap ahead.

If you are against AI-developed software just for the sake of it, please don't use this tool. It's a project I care about, and I offer it to everyone absolutely for free, and nobody is forcing you to use it. If you find it helpful, then I'm happy. If you don't, please tell me why, and I'd be happy to read your feedback.

## License

[MIT](LICENSE)
