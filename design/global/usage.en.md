# Install, configure and integrate

[中文](使用.md) · [Back to overview](../../README.en.md)

## Install and check

You need Linux or Apple silicon macOS (Intel Macs are not supported) and Python 3.11 or later (Homebrew `python@3.12` on macOS; the system one is too old). Reading dsh logs or compressed Codex history requires the `zstd` command. Core storage and reading need no third-party Python packages; running the tests also needs external tools such as `zstd`. If you use the bundled AGY ACP script, check that the interpreter it picks is Python 3.11 or later. Clone the repository and run it in place, without installing a package: host hooks and resident services point at this checkout, so if you move it, preview with `mh hosts` and `mh rhythm --register`, then run each again with `--apply`. Whatever `MH_HOME`, `MH_INSTANCE` and `MH_DB` are set in the shell you register from are written into the service definitions as absolute paths: for a custom instance, run `mh rhythm --register --apply` from a shell with those variables set, and register again after moving them.

```sh
git clone <repository-url> ~/memory-harness
cd ~/memory-harness
```

Start with a separate temporary instance. These commands create an empty database and check its integrity:

```sh
demo_dir=$(mktemp -d)
MH_HOME="$demo_dir/data" MH_INSTANCE="$demo_dir/instance.toml" \
  python3 -m mh check --engram-db "$demo_dir/data/engram.db" --brief
```

In this guide `mh` means `python3 -m mh` inside the checkout. If you only want the command, install into a virtual environment (`python3 -m venv .venv && .venv/bin/pip install .`; pip downloads the build tool). Passing this check verifies storage.

## From nothing to recall

1. **Connect hosts**: `mh hosts` shows what is missing and `mh hosts --apply` installs it; restart the hosts, and trust new Codex hooks in `/hooks`. Claude Code, Codex, dsh and AGY are supported; the [integration manual](../synapse/接入.md) (Chinese) lists what gets written, and how to connect other harnesses.
2. **Models**: log in to the Codex CLI. Everything defaults to Codex: preview and formation use Sol, rough reading Luna and precise reading Terra. Luna is adequate for rough reading; Terra and Sol read better. With quota to spare you can follow the author's own setup: under `[observe]` in the instance configuration set `rough_model = "terra-codex-rough"` and `deep_model = "sol-codex-deep"`, and add `preview_pool = ["sol62", "sonnet"]` so the resident loop's preview rotates between Sol and Claude Sonnet by quota (requires the Claude CLI; windows given to Sonnet, including user input, go to Anthropic). Observation and formation send conversation content to the chosen model provider.
3. **Resident loops**: preview with `mh rhythm --register`, add `--apply` to install. On Linux also run `systemctl --user start memory-harness-observe memory-harness-form memory-harness-tidy`; macOS starts them on install. The service PATH is built from the host commands found at registration time, so register again after installing a new one.
4. **Check**: a conversation’s last turn is collected, and the conversation observed and formed, after it pauses (no new messages for 65 minutes in Claude Code, 125 elsewhere; change with `[observe.idle_minutes]` in the instance configuration). `mh observe` and `mh form` run one batch with logs; then try `mh evoke <word>` or ask your assistant to recall.

## Upgrading

Pull the new code into the same checkout, then switch hosts and services over to it. The instance configuration and database live outside the checkout and carry over.

```sh
cd ~/memory-harness
git pull
python3 -m mh check --brief      # integrity checks
python3 -m mh hosts              # show which integrations need replacing; writes nothing
python3 -m mh hosts --apply      # replace them (configs are backed up)
python3 -m mh rhythm --register  # add --apply if the service files changed
```

Then restart running hosts and resident services. New parsing rules apply to records collected afterwards; an upgrade does not rewrite turns already in the database. In Codex, trust the hooks whose command changed again in `/hooks`.

- Linux: `systemctl --user try-restart 'memory-harness-*'` restarts only the services that are running.
- macOS: `for s in $(launchctl list | awk '$1 != "-" && $3 ~ /^memory-harness-/ {print $3}'); do launchctl kickstart -k "gui/$(id -u)/$s"; done` restarts only the services that are running (kickstarting every plist would also start loaded services that were idle). A service whose file changed needs `launchctl bootout` followed by `launchctl bootstrap` to read the new file.

If you installed the `mh` command into a virtual environment, run `.venv/bin/pip install .` again. In a [multi-host deployment](设计.md#多主机部署) (Chinese), upgrade the server and every client.

Coming from `0.1.2a10` or earlier: `mh hosts` is new in `0.1.2a11`. It replaces in place what the older installers wrote and keeps commands you wrapped yourself (see the [integration manual](../synapse/接入.md#内置宿主), Chinese). Precise and rough reading now default to Codex (Terra and Luna); previously they used the DeepSeek API and Terra. To keep those, set `deep_model = "deepseek-api-deep"` and `rough_model = "terra-codex-rough"` under `[observe]` in the instance configuration. Switching models affects only turns not yet read; nothing already read is read again.

## Instance configuration

Configuration defaults to `~/.config/memory-harness/instance.toml`. Copy and edit `mh/engram/store/instance.example.toml`, or set `MH_INSTANCE` to another file.

```toml
projects = "~/projects"

[user]
name = "用户"
aliases = []

[resources]
core = "~/.config/memory-harness/core.md"
glossary = "~/.config/memory-harness/glossary.md"
workspace_status = "~/.config/memory-harness/workspace-status"
```

These optional texts are maintained by each user: the core text (`core.md`) opens every session; glossary aliases use headings such as `**Full name / alias**`; workspace status uses `<workspace>.md` files. The source distribution includes the reviewed public design documents and excludes personal profiles, real conversations and private design archives. In a source checkout, the shared glossary defaults to `design/global/词典.md` unless explicitly configured. The core and workspace status remain private resources.

Project design, interfaces, contributor rules and public introductions use “user” for the role. Replies, reports and documents addressed directly to a person use “you” and their preferred name when a name is needed. The model refers to itself as “I”. Choose wording for the audience, purpose and narrative viewpoint; preserve a document’s viewpoint when presenting it to a model. Runtime records and prompts use `[user].name` (default: “用户”); `[user].aliases` supplies other recognized names. Keep personal names and naming preferences in instance configuration or a profile outside the repository. Original conversations and existing memories retain their recorded names.

Writing prompts and memory delivery share the expression rules in `mh.express`. Source bodies remain intact, with viewpoints understood by author, addressee and reader. Input and delivery records retain the naming context and rule version. Private aliases supply retrieval candidates and separate naming hints; context distinguishes namesakes. Memory sent to a model is wrapped in `<memory-harness>`; verbatim source text also carries `source="原话"`. The delivery ID stays in the database and is not part of the tag. Wording feedback is recorded as a feedback use against that delivery (`track.presentation_feedback`); the former MCP entry `feedback(scope="presentation", ...)` has been withdrawn. Default record feedback handles errors in the underlying record. Presentation feedback preserves source records and does not count as a new memory exposure. Private instances continue using configured names; this feature does not guarantee anonymous model inputs.

| Environment variable | Purpose |
|---|---|
| `MH_HOME` | Runtime data, default `~/.local/share/memory-harness` |
| `MH_INSTANCE` | Instance configuration file |
| `MH_DB` | Synapse database for reading and access traces; Engram commands use `--engram-db` |
| `MH_LTP_PYTHON`, `MH_LTP_MODEL` | Python with LTP installed, and a local model directory |
| `MH_LEXICON` | Optional lexicons under `rime-ice/cn_dicts/` and `thuocl/data/` |
| `MH_TYPESAFE_PYTHON` | Python with the TypeSafe SDK for citation backfill |

Optional tools default to paths under `/usr/local/mh-tools/` (`~/local/mh-tools/` on macOS; override with `[tools].root`): `ltp/venv/bin/python`, `ltp/model`, `lexicon/` and `typesafe/venv/bin/python`. Install tools, model weights and lexicons separately; they are excluded from the distribution. LTP and TypeSafe helper Python processes execute scripts bundled with the package.

## Core and session-start context

`[resources].core` selects the core file. Without an explicit setting, it reads `core.md` next to the instance configuration, with fallback support for the old `standing` setting and `standing.md`. Session-start context contains the core, tool instructions, workspace status and environment, in that order. Environment fields include time, host, model and startup mode; unavailable host fields are omitted. The tidy loop updates workspace status with recently paused sessions; a resumed session excludes itself.

`mh hosts` installs the core-editing command and hooks together with the rest of each host integration.

It adds a command or skill and hooks for Claude Code, Codex and AGY. Trust new Codex hooks in `/hooks`. Enter `/mhcore <request>` in Claude Code or `$mhcore <request>` in Codex to allow core edits for that turn. The window closes at turn end, on the next input, or after 30 minutes. Changes are logged in `$MH_HOME/kernel-log.jsonl`. Granting and blocking have been tested in Claude Code; Codex host enforcement still needs live verification, and dsh support is pending. Hooks check edit-tool target paths; shell writes are recorded by later comparison. Hook errors allow the operation and write an error log.

## Use and integration

```sh
mh collect
mh check --brief
mh evoke keyword
mh roam
mh relive L3:T5 --said
```

`collect` reads local host conversations and saves their original text to the instance. Confirm the data directory first. Originals may contain credentials and other sensitive content; keep databases and generated reading pages private. mh does not delete host session files by default. Optional empty-session cleanup is enabled with `clean_empty_sessions = true` under `[observe]` in the instance configuration; the tidy loop then removes, hourly, main-session files from which mh cannot extract anything: no turn has a final reply from the assistant. A user message alone does not protect the session file from cleanup (an interrupted or failed first request counts as empty); for Claude Code the same-named companion directory goes too. Sessions touched in the last six hours, and sessions under `[connect].unplugged`, are kept. To keep such a session, copy it out of the host's session directory before then; removed files are logged to `cleaned.jsonl` in the data directory. `evoke` searches by words, `relive` expands handles and traces original statements, and `roam` browses workspaces, lines and topics.

`mh boot` previews session-start context for the current workspace; `mh standing` remains an alias. Topic lines can contain child lines; reading shows child-line counts, total topics and the latest date. Emptied lines are excluded from search and maps, while old handles still open and show replacement lines. MCP calls with unknown argument names or missing required arguments return specific errors and the supported arguments.

`mh hosts` configures the MCP server and hooks for the built-in hosts. For anything else the server command is `python3 -m mh.synapse.pull.mcp` over standard input and output, and the session-start and per-turn entry points are `python3 -m mh inject` and `python3 -m mh.synapse.push.associate`; their input and output are described in the [integration manual](../synapse/接入.md) (Chinese). For Antigravity over ACP see the [AGY adapter](../synapse/设计.md#antigravity-cliagy).

After models are set up you can run `mh observe` and `mh form` by hand, or the loops `mh rhythm`, `mh rhythm --form` and `mh rhythm --tidy`. Resident services are generated by `mh rhythm --register` (systemd user services on Linux, LaunchAgents on macOS); by default only the observation, formation and tidy loops are generated — the dashboard, listener and reply services are named explicitly. Nothing is installed automatically. `mh listen` and `mh reply` connect to a OneBot 11 QQ client for group-chat recording and replies; see the [reply design](../reply/设计.md) (Chinese). Citation backfill (`mh backfill`) additionally requires the TypeSafe SDK and `TYPESAFE_API_KEY` in `~/.config/memory-harness/typesafe.env`; `TYPESAFE_MODEL` is optional.

## Module documentation

Command groups `engram` and `synapse` are optional: `mh check` equals `mh engram check`, and `mh evoke` equals `mh synapse evoke`.

The Chinese module documents combine design and operation: [collection](../engram/observe/采集.md), [observation and model setup](../engram/observe/设计.md), [formation](../engram/form/设计.md), [Synapse and host integration](../synapse/设计.md), [scheduling](../rhythm/设计.md), [group-chat replies](../reply/设计.md) and [expression](../express/设计.md). Start from the [design index](../INDEX.md).
