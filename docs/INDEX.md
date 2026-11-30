# ka9q-python documentation index

> **Audience:** all
> **Status:** current
> **Verified against:** ka9q-python e71b9ba on 2026-11-29 — docs
> **Canonical for:** the map of this repo's docs

ka9q-python is a library (also on PyPI) in the HamSCI sigmond suite. ★ = canonical; when two docs disagree the ★ one wins.
Suite-wide front door: [HamSCI/sigmond docs](https://github.com/HamSCI/sigmond/blob/main/docs/README.md); every component: [the suite's components](https://github.com/HamSCI/sigmond/blob/main/docs/COMPONENTS.md).

| Doc | Audience | What it gives you |
|-----|----------|-------------------|
| [../README.md](../README.md) | all | what the library is, quick start |
| [GETTING_STARTED.md](GETTING_STARTED.md) ★ | all | first steps with the library |
| [INSTALLATION.md](INSTALLATION.md) ★ | all | ways to install and use the package |
| [RECIPES.md](RECIPES.md) ★ | contributor | task-oriented cookbook |
| [API_REFERENCE.md](API_REFERENCE.md) ★ | contributor | every public symbol |
| [ARCHITECTURE.md](ARCHITECTURE.md) ★ | contributor | module layout and abstraction layers |
| [CLI_GUIDE.md](CLI_GUIDE.md) ★ | operator/contributor | the `ka9q` command |
| [TUI_GUIDE.md](TUI_GUIDE.md) ★ | operator/contributor | the terminal UI for a live radiod |
| [MULTI_STREAM.md](MULTI_STREAM.md) ★ | contributor | MultiStream, the shared-socket receiver |
| [STREAM_CONTRACT.md](STREAM_CONTRACT.md) ★ | contributor | the stream-break contract: epochs, fills, restores, and how a client tests against them |
| [RTP_TIMING_SUPPORT.md](RTP_TIMING_SUPPORT.md) ★ | contributor | GPS_TIME and RTP_TIMESNAP: RTP timestamps to UTC |
| [SECURITY.md](SECURITY.md) ★ | all | the security model to assume with radiod's control protocol |
| [TESTING_GUIDE.md](TESTING_GUIDE.md) ★ | contributor | running the test suite |
| [REQUIREMENTS.md](REQUIREMENTS.md) ★ | contributor | formal requirements, retroactive baseline v0.1 |
| [POLL-SUPPRESSION-DESIGN.md](POLL-SUPPRESSION-DESIGN.md) | contributor | design, not built: keeping channels alive on a shared control plane |
| [superpowers/](superpowers/) | — | design records |
| [audit/](audit/) | — | audit records (2026-08-12 alignment) |
