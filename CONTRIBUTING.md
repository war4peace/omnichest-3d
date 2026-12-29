# Reporting problems and contributing

Problem reports, ideas and code changes are welcome. OmniChest 3D is a hobby project.
Answering a report may take some time.

## Report a problem

First look for the problem in [Troubleshooting](docs/manual/troubleshooting.md) and in
the [reports on GitHub](https://github.com/war4peace/omnichest-3d/issues). If the
problem is new, open a report. Use a separate report for each problem, and include:

| Include | Example |
|---|---|
| What you did | "I pressed **Run** with three downloads in the list" |
| What you expected, and what happened instead | "The third download stayed in the download folder" |
| The version of the tool | The number beside the title at the top of each page, such as `0.2.0` |
| The system that runs the tool | Unraid 7.2, or Debian 13 with Docker |
| The lines of the log from that time | Copy the lines from **Admin / Logs** |
| A screenshot, if a page looks wrong | |
| The file, if the tool cannot read a model or an archive | The name, the format and the size. Attach the file only if its license allows you to share the file |

**Remove private details before you post.** The log can hold the names of your packs,
folders and accounts, and addresses on your network. Everybody can read a report on
GitHub.

## Report a security problem

**Do not open a normal report for a security problem**, such as a way to get past the
login, because everybody can read a normal report. On GitHub, open the **Security** tab
and press **Report a vulnerability**. Only the maintainer can read such a report.

## Suggest a feature

Look at the [roadmap](docs/roadmap.md) first, because the feature may already be
planned. If the feature is not on the roadmap, open a report on GitHub. Say what you
want to achieve, and how you do the same work today.

## Offer a code change

1. **Describe a larger change in a report before you write the code.** A report shows
   early whether the change fits the plans for the tool.
2. **Read the [developer notes](docs/developer-notes.md).** The developer notes explain
   how to run the tool from its source, how to run the checks and how texts are written.
   [architecture.md](architecture.md) explains how the tool works, and why.
3. **Add a test** that fails without your change.
4. **Run `scripts/check.sh`.** If you changed a page, a script or the 3D view, run the
   browser tests too.
5. **Open a pull request.** Say what you changed, why, and how you tested the change.

The tool is developed in a private repository, and each release is copied to GitHub. An
accepted change is added to the private repository and appears on GitHub with the next
release. The pull request is then closed, and GitHub does not show the pull request as
merged. The [change list](CHANGELOG.md) names you by your GitHub name beside your
change. If you do not want to be named, say so in the pull request.

The tool has the [MIT license](LICENSE), and your change is published under the same
license.
