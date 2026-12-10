# Decisions taken by the orchestrator (2026-12-10, overnight build)

These resolve the open decisions of PLAN.md section 4. They are facts about how the build was run, not rules for future agents.

1. Reference for behaviour is `origin/main` (commit 6321b2c, Mac app with LAN whisper.cpp, Azure fallback, local whisper-cli, `fn + left Control` trigger, optional wake word). The local `main` and `linux-port` were 59 commits behind and were fast-forwarded to 6321b2c on 2026-12-10 before any Linux code was written.
2. Default trigger key on Linux is `rightctrl`. A PC keyboard has no `fn` key; the owner's VocaLinux used a lone left Alt. The trigger is a setting stored in a file under `~/.local-whisper`, so another supported key or combo is chosen by editing that file and restarting the daemon; the menu has no trigger item.
3. Default transcription URL is `http://127.0.0.1:8002/inference` (the archive proxy), the same endpoint VocaLinux used. Tests and the WAV-feed harness talk to `http://127.0.0.1:8003` directly so the archive is not filled with test audio.
4. Optional tasks T19 to T22 are scheduled after milestone M4 and only when budget remains. Upstream removed meeting mode and LLM refine on purpose and never wired auto-stop on silence.
5. The systemd user unit is built and documented but not enabled on the live session during the night, because the daemon reads `/dev/input` and pastes into whichever window has focus while the owner is away.
6. The local checkout had uncommitted `.specstory/statistics.json` edits. They are kept in `git stash` under the name `specstory-local-before-linux-port-ff`; the working tree uses the upstream version of that file.
7. The `bd` issue tracker named in AGENTS.md is not installed on this machine, so no bd issues were created; progress is tracked in git commits on the `linux-port` branch.
